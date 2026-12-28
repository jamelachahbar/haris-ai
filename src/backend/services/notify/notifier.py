"""Insight fan-out to configured notification channels."""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any

from services.notify.channels import NotificationChannel, configured_channels

logger = logging.getLogger(__name__)


class Notifier:
    def __init__(self, channels: list[NotificationChannel] | None = None) -> None:
        self.channels = channels if channels is not None else configured_channels()

    async def notify(self, insights: list[dict[str, Any]]) -> list[dict[str, str]]:
        return await self.notify_channels(insights, None)

    async def notify_channels(
        self,
        insights: list[dict[str, Any]],
        channel_names: list[str] | None,
    ) -> list[dict[str, str]]:
        outcomes: list[dict[str, str]] = []
        selected = set(channel_names) if channel_names else None
        for insight in insights:
            for channel in self.channels:
                if selected is not None and channel.name not in selected:
                    continue
                try:
                    outcomes.append(await channel.send(insight))
                except Exception as exc:
                    logger.exception("Insight notification failed via %s", channel.name)
                    outcomes.append({
                        "channel": channel.name,
                        "status": "failed",
                        "error": type(exc).__name__,
                    })
        return outcomes


@lru_cache(maxsize=1)
def get_notifier() -> Notifier:
    return Notifier()
