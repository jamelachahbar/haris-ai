"""Notification channel adapters for proactive insights."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from typing import Any, Protocol

import httpx

logger = logging.getLogger(__name__)


class NotificationChannel(Protocol):
    name: str

    async def send(self, insight: dict[str, Any]) -> dict[str, str]: ...


class ConsoleChannel:
    name = "console"

    async def send(self, insight: dict[str, Any]) -> dict[str, str]:
        logger.info("FinOps insight: %s — %s", insight.get("title"), insight.get("summary"))
        return {"channel": self.name, "status": "sent"}


class DisabledChannel:
    def __init__(self, name: str) -> None:
        self.name = name

    async def send(self, insight: dict[str, Any]) -> dict[str, str]:
        return {"channel": self.name, "status": "skipped", "reason": "not configured"}


def build_teams_card(insight: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": [
                        {"type": "TextBlock", "text": str(insight.get("title", "FinOps insight")),
                         "weight": "Bolder", "size": "Medium", "wrap": True},
                        {"type": "TextBlock", "text": str(insight.get("summary", "")), "wrap": True},
                        {"type": "FactSet", "facts": [
                            {"title": "Job", "value": str(insight.get("job_name", "proposal"))},
                            {"title": "Created", "value": str(insight.get("created_at", ""))},
                        ]},
                    ],
                },
            }
        ],
    }


class TeamsWebhookChannel:
    name = "teams"

    def __init__(self, webhook_url: str) -> None:
        self._webhook_url = webhook_url

    async def send(self, insight: dict[str, Any]) -> dict[str, str]:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(self._webhook_url, json=build_teams_card(insight))
            response.raise_for_status()
        return {"channel": self.name, "status": "sent"}


class GraphEmailChannel:
    name = "email"

    def __init__(self, sender: str, recipients: list[str]) -> None:
        self._sender = sender
        self._recipients = recipients

    async def send(self, insight: dict[str, Any]) -> dict[str, str]:
        from utils.cached_clients import get_azure_credential

        credential = get_azure_credential()
        token = await asyncio.to_thread(
            lambda: credential.get_token("https://graph.microsoft.com/.default").token
        )
        body = {
            "message": {
                "subject": str(insight.get("title", "FinOps insight"))[:255],
                "body": {
                    "contentType": "Text",
                    "content": str(insight.get("summary", "")),
                },
                "toRecipients": [
                    {"emailAddress": {"address": address}} for address in self._recipients
                ],
            },
            "saveToSentItems": "false",
        }
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"https://graph.microsoft.com/v1.0/users/{self._sender}/sendMail",
                headers={"Authorization": f"Bearer {token}"},
                json=body,
            )
            response.raise_for_status()
        return {"channel": self.name, "status": "sent"}


class GitHubIssueChannel:
    name = "github"

    def __init__(self, token: str, repository: str) -> None:
        self._token = token
        self._repository = repository

    async def send(self, insight: dict[str, Any]) -> dict[str, str]:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"https://api.github.com/repos/{self._repository}/issues",
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {self._token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                json={
                    "title": str(insight.get("title", "FinOps insight"))[:256],
                    "body": str(insight.get("summary", "")),
                },
            )
            response.raise_for_status()
        return {"channel": self.name, "status": "sent"}


class AzureDevOpsIssueChannel:
    name = "azure-devops"

    def __init__(self, organization: str, project: str, token: str) -> None:
        self._organization = organization
        self._project = project
        self._token = token

    async def send(self, insight: dict[str, Any]) -> dict[str, str]:
        auth = base64.b64encode(f":{self._token}".encode()).decode()
        url = (
            f"https://dev.azure.com/{self._organization}/{self._project}"
            "/_apis/wit/workitems/$Issue?api-version=7.1"
        )
        patch = [
            {"op": "add", "path": "/fields/System.Title",
             "value": str(insight.get("title", "FinOps insight"))[:255]},
            {"op": "add", "path": "/fields/System.Description",
             "value": str(insight.get("summary", ""))},
        ]
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Basic {auth}",
                    "Content-Type": "application/json-patch+json",
                },
                json=patch,
            )
            response.raise_for_status()
        return {"channel": self.name, "status": "sent"}


def _enabled(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def configured_channels() -> list[NotificationChannel]:
    channels: list[NotificationChannel] = [ConsoleChannel()]
    webhook = os.getenv("HARIS_TEAMS_WEBHOOK_URL", "").strip()
    channels.append(TeamsWebhookChannel(webhook) if webhook else DisabledChannel("teams"))

    sender = os.getenv("HARIS_GRAPH_MAIL_SENDER", "").strip()
    recipients = [
        address.strip()
        for address in os.getenv("HARIS_NOTIFY_TO", "").split(",")
        if address.strip()
    ]
    channels.append(
        GraphEmailChannel(sender, recipients)
        if sender and recipients
        else DisabledChannel("email")
    )

    github_token = os.getenv("GITHUB_TOKEN", "").strip()
    github_repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    channels.append(
        GitHubIssueChannel(github_token, github_repo)
        if _enabled(os.getenv("HARIS_GITHUB_ISSUES_ENABLED"))
        and github_token and github_repo
        else DisabledChannel("github")
    )

    ado_org = os.getenv("HARIS_ADO_ORGANIZATION", "").strip()
    ado_project = os.getenv("HARIS_ADO_PROJECT", "").strip()
    ado_token = os.getenv("HARIS_ADO_TOKEN", "").strip()
    channels.append(
        AzureDevOpsIssueChannel(ado_org, ado_project, ado_token)
        if _enabled(os.getenv("HARIS_ADO_ISSUES_ENABLED"))
        and ado_org and ado_project and ado_token
        else DisabledChannel("azure-devops")
    )
    return channels
