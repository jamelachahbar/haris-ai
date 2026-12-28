"""Pluggable insight notification channels."""

from services.notify.notifier import Notifier, get_notifier

__all__ = ["Notifier", "get_notifier"]
