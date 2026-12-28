"""Grounded weekly-digest executors."""

from __future__ import annotations

import json
import os
from typing import Any, Protocol

from pydantic import BaseModel, Field, ValidationError


class DigestStageError(RuntimeError):
    def __init__(
        self,
        stage: str,
        code: str,
        public_message: str,
        *,
        retryable: bool = False,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(public_message)
        self.stage = stage
        self.code = code
        self.public_message = public_message
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


class DigestNarrative(BaseModel):
    title: str
    executive_summary: str
    observations: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)


class DigestExecutor(Protocol):
    name: str

    def analyze(self, evidence: dict[str, Any]) -> DigestNarrative: ...


SAFE_TITLES = {
    "Weekly FinOps digest",
    "Weekly cost review",
}
SAFE_SUMMARIES = {
    "Review the authoritative weekly cost evidence and highest-cost services.",
    "Focus review on the highest-cost services in the authoritative evidence.",
}
SAFE_OBSERVATIONS = {
    "Review the highest-cost service in the deterministic evidence.",
    "Review cost distribution across the deterministic service breakdown.",
}


BASE_REQUIRED_REFS = frozenset({"period", "days", "total_cost", "currency", "row_count"})
OBSERVATION_REQUIRED_REF = "top_services"


def _validate_grounding(narrative: DigestNarrative, evidence: dict[str, Any]) -> DigestNarrative:
    if narrative.title not in SAFE_TITLES:
        raise DigestStageError("model", "invalid_title", "Foundry returned an invalid title.")
    if narrative.executive_summary not in SAFE_SUMMARIES:
        raise DigestStageError(
            "model",
            "invalid_summary",
            "Foundry returned an invalid executive summary.",
        )
    if (
        len(narrative.observations) > 2
        or not set(narrative.observations).issubset(SAFE_OBSERVATIONS)
        or not narrative.evidence_refs
    ):
        raise DigestStageError(
            "model",
            "invalid_structured_output",
            "Foundry returned an invalid grounded digest.",
        )
    refs = set(evidence)
    if not set(narrative.evidence_refs).issubset(refs):
        raise DigestStageError(
            "model",
            "invalid_provenance",
            "Foundry returned evidence references that were not supplied.",
        )
    required_refs = set(BASE_REQUIRED_REFS)
    if narrative.observations:
        required_refs.add(OBSERVATION_REQUIRED_REF)
    if not required_refs.issubset(set(narrative.evidence_refs)):
        raise DigestStageError(
            "model",
            "invalid_provenance",
            "Foundry omitted evidence references required by its selected digest template.",
        )
    return narrative


class OfflineDemoDigestExecutor:
    """Explicit offline executor; never selected as a fallback from live Foundry."""

    name = "demo"

    def analyze(self, evidence: dict[str, Any]) -> DigestNarrative:
        services = evidence.get("top_services") or []
        narrative = DigestNarrative(
            title="Weekly FinOps digest",
            executive_summary=(
                "Review the authoritative weekly cost evidence and highest-cost services."
            ),
            observations=(
                ["Review the highest-cost service in the deterministic evidence."]
                if services
                else []
            ),
            evidence_refs=[
                "period",
                "days",
                "total_cost",
                "currency",
                "row_count",
                "top_services",
            ],
        )
        return _validate_grounding(narrative, evidence)


class FoundryDigestExecutor:
    """Legacy narrative shape; production requests reuse the live Haris harness.

    client_factory remains an explicit compatibility test seam, never the default
    execution path. Independent digests use scheduler.synthesis's strict artifact
    contract on this same harness rather than this legacy four-field narrative.
    """
    name = "foundry"

    def __init__(self, client_factory=None) -> None:
        self._client_factory = client_factory

    def analyze(self, evidence: dict[str, Any]) -> DigestNarrative:
        endpoint = (
            os.getenv("AZURE_AI_PROJECT_ENDPOINT")
            or os.getenv("PROJECT_ENDPOINT")
            or ""
        ).strip()
        deployment = os.getenv("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", "").strip()
        if not endpoint or not deployment:
            raise DigestStageError(
                "model",
                "foundry_not_configured",
                "Foundry digest analysis is not configured.",
            )
        try:
            prompt = (
                "Select one allowed title, summary, and zero to two allowed observations for "
                "this FinOps digest. Do not write free-form text. evidence_refs must contain "
                f"every one of {json.dumps(sorted(BASE_REQUIRED_REFS))}, plus "
                f"{json.dumps(OBSERVATION_REQUIRED_REF)} whenever observations is non-empty, "
                "and only top-level keys present in EVIDENCE. Financial facts are rendered "
                "deterministically after this response.\n\n"
                f"EVIDENCE:\n{json.dumps(evidence, sort_keys=True)}"
            )
            if self._client_factory:
                response = self._request(self._client_factory(), deployment, prompt)
            else:
                import asyncio
                import uuid
                from services.prompt_execution import execute_read_only_prompt
                from services.owner_context import current_owner_id, current_tenant_id

                prompt += (
                    "\nSelect only these supported values: "
                    + json.dumps({"title": sorted(SAFE_TITLES), "executive_summary": sorted(SAFE_SUMMARIES),
                                  "observations": sorted(SAFE_OBSERVATIONS)})
                    + "\nReturn only JSON with title, executive_summary, observations and evidence_refs."
                )
                capture = asyncio.run(execute_read_only_prompt(
                    prompt, session_id=f"legacy-digest-{uuid.uuid4()}",
                    owner_id=current_owner_id(), tenant_id=current_tenant_id(),
                ))
                response = None
            raw = getattr(response, "output_text", None) if self._client_factory else capture.response_text
            if not raw:
                raise ValueError("Foundry response did not contain output_text")
            if hasattr(DigestNarrative, "model_validate_json"):
                narrative = DigestNarrative.model_validate_json(raw)
            else:  # Pydantic v1 compatibility for local tooling.
                narrative = DigestNarrative.parse_raw(raw)
            return _validate_grounding(narrative, evidence)
        except DigestStageError:
            raise
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            raise DigestStageError(
                "model",
                "invalid_structured_output",
                "Foundry returned an invalid grounded digest.",
            ) from exc
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            retryable = status in {408, 409, 429, 500, 502, 503, 504}
            raise DigestStageError(
                "model",
                "foundry_request_failed",
                "Foundry could not analyze the cost evidence.",
                retryable=retryable,
            ) from exc

    @staticmethod
    def _request(client, deployment: str, prompt: str):
        return client.responses.create(
            model=deployment,
            # Foundry project Responses rejects untyped multi-item input
            # (400 invalid_value on input[1]); declare message items explicitly.
            input=[
                {
                    "type": "message",
                    "role": "system",
                    "content": (
                        "You are a read-only FinOps analyst. Deterministic evidence is the "
                        "only source of truth. Never recommend autonomous remediation."
                    ),
                },
                {"type": "message", "role": "user", "content": prompt},
            ],
            max_output_tokens=900,
            text={
                "format": {
                    "type": "json_schema",
                    "name": "weekly_finops_digest",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "title": {
                                "type": "string",
                                "enum": sorted(SAFE_TITLES),
                            },
                            "executive_summary": {
                                "type": "string",
                                "enum": sorted(SAFE_SUMMARIES),
                            },
                            "observations": {
                                "type": "array",
                                "items": {
                                    "type": "string",
                                    "enum": sorted(SAFE_OBSERVATIONS),
                                },
                                "maxItems": 2,
                            },
                            "evidence_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        "required": [
                            "title",
                            "executive_summary",
                            "observations",
                            "evidence_refs",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
        )


def get_digest_executor(mode: str | None = None) -> DigestExecutor:
    mode = (mode or os.getenv("HARIS_DIGEST_EXECUTOR", "foundry")).strip().lower()
    if mode == "foundry":
        return FoundryDigestExecutor()
    if mode == "demo":
        return OfflineDemoDigestExecutor()
    raise ValueError("HARIS_DIGEST_EXECUTOR must be 'foundry' or 'demo'")
