"""Manual skill proposal and proposed-skill lifecycle storage."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_MAX_TRACKER_EVENTS = 2000
_MAX_FACTORIES = 256
_FACTORY_TTL_SECONDS = 3600
_HOUSEKEEPING = {"load_skill", "read_skill_resource", "remember", "remember_correction", "update_memory", "forget",
                 "session_search", "session_scroll", "session_recent", "propose_new_skill", "propose_skill_update",
                 "list_mcp_tools", "list_mcp_prompts", "unknown"}


def _threshold(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        result = int(value)
        if 1 <= result <= _MAX_TRACKER_EVENTS:
            return result
    except ValueError:
        pass
    logger.warning("Invalid %s; using default %d", name, default)
    return default


@dataclass
class WorkflowPattern:
    pattern_id: str
    name: str
    category: str
    description: str
    steps: list[str]
    occurrences: int = 1
    first_seen: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_seen: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    examples: list[dict] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {**asdict(self), "first_seen": self.first_seen.isoformat(),
                "last_seen": self.last_seen.isoformat()}


@dataclass
class WorkflowEvent:
    event_type: str
    timestamp: datetime
    data: dict

    def to_dict(self) -> dict:
        return {"event_type": self.event_type, "timestamp": self.timestamp.isoformat(), "data": self.data}


@dataclass
class SkillProposal:
    skill_name: str
    category: str
    description: str
    workflow_steps: list[str]
    examples: list[str]
    tags: list[str]
    pattern: WorkflowPattern
    proposed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    proposal_id: str | None = None

    def to_dict(self) -> dict:
        result = {**asdict(self), "pattern": self.pattern.to_dict(), "proposed_at": self.proposed_at.isoformat()}
        if self.proposal_id is None:
            result.pop("proposal_id")
        return result


class WorkflowTracker:
    def __init__(self):
        self.events: list[WorkflowEvent] = []
        self.session_start = datetime.now(timezone.utc)
        self._lock = threading.Lock()

    def record_event(self, event_type: str, data: dict) -> None:
        with self._lock:
            self.events.append(WorkflowEvent(event_type, datetime.now(timezone.utc), data))
            del self.events[:-_MAX_TRACKER_EVENTS]

    def record_tool_call(self, tool_name: str, tool_args: dict, tool_result: Any = None,
                         session_id: str | None = None, result: Any = None, **_: Any) -> None:
        self.record_event("tool_call", {"tool": tool_name, "args_keys": list(tool_args) if isinstance(tool_args, dict) else [],
                                       "has_result": tool_result is not None or result is not None,
                                       "session_id": session_id})

    def record_question(self, question: str, context: str | None = None) -> None:
        self.record_event("question", {"question": question[:200], "context": context})

    def record_error(self, error_type: str, error_message: str, session_id: str | None = None) -> None:
        self.record_event("error", {"error_type": error_type, "message": error_message[:200],
                                    "session_id": session_id})

    def get_events_by_type(self, event_type: str) -> list[WorkflowEvent]:
        with self._lock:
            return [event for event in self.events if event.event_type == event_type]

    def get_recent_events(self, count: int = 10) -> list[WorkflowEvent]:
        with self._lock:
            return self.events[-count:]

    def clear(self) -> None:
        with self._lock:
            self.events.clear()
            self.session_start = datetime.now(timezone.utc)

    def get_session_duration(self) -> float:
        return (datetime.now(timezone.utc) - self.session_start).total_seconds() / 60


class PatternDetector:
    def __init__(self, min_occurrences: int = 2, min_steps: int = 3):
        self.min_occurrences = min_occurrences
        self.min_steps = min_steps
        self.detected_patterns: dict[str, WorkflowPattern] = {}
        self._observed_pattern_ids: set[str] = set()
        self._lock = threading.Lock()

    def detect_patterns(self, events: list[WorkflowEvent]) -> list[WorkflowPattern]:
        sessions: dict[str | None, list[WorkflowEvent]] = {}
        sequences: list[list[WorkflowEvent]] = []
        for event in events:
            session = event.data.get("session_id")
            current = sessions.get(session, [])
            if event.event_type == "error" and event.data.get("error_type") == "tool_failure":
                sessions.pop(session, None)
            elif event.event_type == "tool_call":
                if current and (event.timestamp - current[-1].timestamp).total_seconds() >= 300:
                    if len(current) >= self.min_steps:
                        sequences.append(current)
                    current = []
                current.append(event)
                sessions[session] = current
        sequences.extend(sequence for sequence in sessions.values() if len(sequence) >= self.min_steps)
        patterns = []
        for sequence in sequences:
            tools = [event.data.get("tool", "unknown") for event in sequence]
            category = ("cost-analysis" if any("cost" in t.lower() or "adx" in t.lower() for t in tools)
                        else "anomaly-detection" if any("anomaly" in t.lower() for t in tools)
                        else "resource-optimization" if any("resource" in t.lower() or "graph" in t.lower() for t in tools)
                        else "reporting" if any(any(word in t.lower() for word in ("csv", "json", "generate")) for t in tools)
                        else "custom")
            name = "-".join(tool.replace("_", "-").lower() for tool in tools[:2]) + "-workflow"
            patterns.append(WorkflowPattern("_".join(tools), name, category,
                                            f"Workflow involving {', '.join(tools[:3])}",
                                            [f"Execute {tool}" for tool in tools],
                                            examples=[{"sequence": tools}], tags=["skill-factory"]))
        with self._lock:
            observed: dict[str, WorkflowPattern] = {}
            for pattern in patterns:
                if pattern.pattern_id in observed:
                    observed[pattern.pattern_id].occurrences += 1
                else:
                    observed[pattern.pattern_id] = pattern
            for key in self._observed_pattern_ids:
                self.detected_patterns.pop(key, None)
            self.detected_patterns.update(observed)
            self._observed_pattern_ids = set(observed)
        return patterns

    def get_patterns_above_threshold(self) -> list[WorkflowPattern]:
        with self._lock:
            return [pattern for pattern in self.detected_patterns.values()
                    if pattern.occurrences >= self.min_occurrences]

    def clear(self) -> None:
        with self._lock:
            self.detected_patterns.clear()
            self._observed_pattern_ids.clear()


class SkillFactory:
    """Own proposed-skill storage and promotion lifecycle."""

    def __init__(self, *, llm_caller: Optional[Any] = None):
        from services.smart_skill_generator import SmartSkillGenerator

        self.smart_generator = SmartSkillGenerator(llm_caller=llm_caller)
        self._workflow_lock = threading.RLock()
        self._authoring_lock = threading.Lock()
        self.tracker = WorkflowTracker()
        self.detector = PatternDetector(_threshold("SKILL_FACTORY_MIN_OCCURRENCES", 2),
                                        _threshold("SKILL_FACTORY_MIN_STEPS", 3))
        self.proposal_queue: list[SkillProposal] = []
        self.generated_skills: list[dict] = []
        self.last_proposal: SkillProposal | None = None
        self._claimed: set[frozenset[str]] = set()
        self._workflow_status = "ok"

    def record_tool_call(self, tool_name: str, tool_args: Dict[str, Any],
                         tool_result: Any = None, session_id: Optional[str] = None) -> None:
        if not isinstance(tool_name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", tool_name):
            tool_name = "unknown"
        session = hashlib.sha256(str(session_id or "").encode()).hexdigest()
        self.tracker.record_event("tool_call", {"tool": tool_name, "session_id": session})

    def record_question(self, question: str, context: Optional[str] = None) -> None:
        self.tracker.record_event("question", {})

    def record_error(self, error_type: str, error_message: str, session_id: Optional[str] = None) -> None:
        session = hashlib.sha256(str(session_id or "").encode()).hexdigest()
        self.tracker.record_error(error_type, "", session_id=session)

    def _patterns(self) -> list[WorkflowPattern]:
        with self._workflow_lock:
            self.detector.detect_patterns(self.tracker.get_recent_events(_MAX_TRACKER_EVENTS))
            return sorted(self.detector.get_patterns_above_threshold(), key=lambda pattern: pattern.occurrences,
                          reverse=True)

    def should_propose(self) -> bool:
        return bool(self._patterns())

    def claim_repeated_workflow(self) -> list[str]:
        """The tools several questions needed, once for each set. Empty when nothing new repeated.

        The order can differ, and a skill that is still in the chat is not loaded again, so neither counts.
        """
        with self._workflow_lock:
            patterns = self.detector.detect_patterns(self.tracker.get_recent_events(_MAX_TRACKER_EVENTS))
            seen = Counter(frozenset(pattern.examples[0]["sequence"]) - _HOUSEKEEPING for pattern in patterns)
            for tools, count in seen.items():
                if len(tools) >= 2 and count >= self.detector.min_occurrences and tools not in self._claimed:
                    self._claimed.add(tools)
                    return sorted(tools)
        return []

    def generate_proposal(self) -> SkillProposal | None:
        patterns = self._patterns()
        if not patterns:
            return None
        pattern = patterns[0]
        proposal = SkillProposal(pattern.name, pattern.category, pattern.description, pattern.steps,
                                 [f"Detected {pattern.occurrences} times"], ["skill-factory"], pattern)
        with self._workflow_lock:
            self.proposal_queue.append(proposal)
            del self.proposal_queue[:-_MAX_TRACKER_EVENTS]
            self.last_proposal = proposal
        return proposal

    def save_skill_smart(self, proposal: SkillProposal | None = None,
                         custom_name: Optional[str] = None) -> dict:
        from services.skill_store import SkillOutcomeUnknown

        with self._authoring_lock:
            with self._workflow_lock:
                proposal = proposal or self.last_proposal
            if proposal is None:
                return {"success": False, "error": "No proposal available to save"}
            try:
                result = self.smart_generator.generate_proposed_skill(
                    skill_name=custom_name or proposal.skill_name, category=proposal.category,
                    description=proposal.description, workflow_steps=proposal.workflow_steps,
                    examples=proposal.examples, tags=proposal.tags, occurrences=proposal.pattern.occurrences,
                )
            except SkillOutcomeUnknown:
                self._workflow_status = "unknown"
                raise
            self._workflow_status = (
                "ok" if result.get("success") else
                "unknown" if result.get("outcome") == "unknown" else "error"
            )
            if result.get("success"):
                with self._workflow_lock:
                    self.proposal_queue = [item for item in self.proposal_queue if item is not proposal]
                    if self.last_proposal is proposal:
                        self.last_proposal = self.proposal_queue[-1] if self.proposal_queue else None
                    self.generated_skills.append(result)
                    del self.generated_skills[:-_MAX_TRACKER_EVENTS]
            return result

    def save_skill(self, proposal: SkillProposal | None = None, custom_name: Optional[str] = None) -> dict:
        return self.save_skill_smart(proposal, custom_name)

    def auto_author_proposals(self) -> dict:
        from services.skill_store import SkillOutcomeUnknown

        summary: dict = {"considered": 0, "authored": [], "skipped": [], "errors": []}
        try:
            patterns = self._patterns()
        except Exception as exc:
            logger.warning("Skill Factory pattern lookup failed: %s", type(exc).__name__)
            self._workflow_status = "error"
            summary["errors"].append({"error": "Workflow pattern lookup failed", "outcome": "unavailable"})
            return summary
        summary["considered"] = len(patterns)
        for pattern in patterns[:5]:
            try:
                proposal = SkillProposal(pattern.name, pattern.category, pattern.description, pattern.steps,
                                         [f"Detected {pattern.occurrences} times"], ["skill-factory"], pattern)
                if self._skill_already_exists(self.smart_generator._sanitize_skill_name(pattern.name), pattern.category):
                    summary["skipped"].append({"skill_name": pattern.name, "reason": "already exists"})
                    continue
                result = self.save_skill_smart(proposal)
                summary["authored" if result.get("success") else "errors"].append(result)
            except SkillOutcomeUnknown:
                summary["errors"].append({"skill_name": pattern.name,
                                          "error": "Skill outcome unknown; check drafts before retrying",
                                          "outcome": "unknown"})
            except TimeoutError:
                summary["errors"].append({"skill_name": pattern.name,
                                          "error": "Skill storage timed out", "outcome": "unavailable"})
            except Exception as exc:
                logger.warning("Skill Factory auto-authoring failed: %s", type(exc).__name__)
                summary["errors"].append({"skill_name": pattern.name,
                                          "error": "Skill authoring failed", "outcome": "unavailable"})
        summary["skipped"].extend({"skill_name": pattern.name, "reason": "per-run authoring limit"}
                                  for pattern in patterns[5:])
        self._workflow_status = (
            "unknown" if any(item.get("outcome") == "unknown" for item in summary["errors"]) else
            "error" if summary["errors"] else "ok"
        )
        return summary

    def get_status(self) -> dict:
        with self._workflow_lock:
            return {"session_duration_minutes": round(self.tracker.get_session_duration(), 1),
                    "events_tracked": len(self.tracker.get_recent_events(_MAX_TRACKER_EVENTS)),
                    "patterns_detected": len(self.detector.detected_patterns),
                    "proposals_queued": len(self.proposal_queue), "skills_generated": len(self.generated_skills),
                    "last_proposal": self.last_proposal.to_dict() if self.last_proposal else None,
                    "workflow_status": self._workflow_status}

    def clear_session(self) -> None:
        with self._workflow_lock:
            self.tracker.clear()
            self.detector.clear()
            self.proposal_queue.clear()
            self.last_proposal = None
            self._workflow_status = "ok"

    def propose_skill(
        self,
        *,
        skill_name: str,
        category: str,
        description: str,
        workflow_steps: List[str],
        examples: List[str],
        tags: List[str],
        reason: str = "",
    ) -> Dict[str, Any]:
        return self.smart_generator.generate_proposed_skill(
            skill_name=skill_name,
            category=category,
            description=description,
            workflow_steps=workflow_steps,
            examples=examples,
            tags=tags,
            reason=reason,
        )

    def propose_skill_update(self, *, skill_name: str, change: str, reason: str) -> dict:
        return self.smart_generator.generate_skill_update(skill_name=skill_name, change=change, reason=reason)

    def share_private_draft(self, *, skill_name: str, category: str, proposal_id: str, etag: str,
                            confirm_share: bool) -> dict:
        return self.smart_generator.share_private_draft(skill_name=skill_name, category=category,
            proposal_id=proposal_id, etag=etag, confirm_share=confirm_share)

    def withdraw_private_draft(self, *, skill_name: str, category: str, proposal_id: str, etag: str,
                               confirm_withdraw: bool) -> dict:
        return self.smart_generator.withdraw_private_draft(skill_name=skill_name, category=category,
            proposal_id=proposal_id, etag=etag, confirm_withdraw=confirm_withdraw)

    def promote_skill(self, skill_name: str, category: str, *, proposal_id: str, etag: str) -> dict:
        return self.smart_generator.promote_skill(skill_name=skill_name, category=category,
                                                  proposal_id=proposal_id, etag=etag)

    def retire_skill(self, skill_name: str, category: str, *, etag: str) -> dict:
        return self.smart_generator.retire_skill(skill_name=skill_name, category=category, etag=etag)

    def reject_proposed_skill(self, skill_name: str, category: str, *, proposal_id: str, etag: str) -> dict:
        return self.smart_generator.reject_proposed(skill_name=skill_name, category=category,
                                                    proposal_id=proposal_id, etag=etag)

    def list_proposed_skills(self) -> List[Dict[str, Any]]:
        return self.smart_generator.list_proposed()

    def list_proposed_rewrites(self) -> List[Dict[str, Any]]:
        return [{**row, "observed_active_etag": row.get("base_etag")}
                for row in self.list_proposed_skills()
                if row.get("private_draft") and row.get("action") == "update"]

    def promote_rewrite(self, skill_name: str, category: str, etag: str,
                        observed_active_etag: str = "", proposal_id: str = "") -> dict:
        return self.smart_generator.promote_rewrite(
            skill_name=skill_name, category=category, etag=etag,
            observed_active_etag=observed_active_etag, proposal_id=proposal_id)

    def reject_rewrite(self, skill_name: str, category: str, etag: str, proposal_id: str = "") -> dict:
        return self.smart_generator.reject_rewrite(
            skill_name=skill_name, category=category, etag=etag, proposal_id=proposal_id)

    def rewrite_underperforming_skills(self, *, max_rewrites: int = 5,
                                       min_grades: Optional[int] = None) -> dict:
        from services.owner_context import current_owner_id
        from services.skill_eval import get_skill_evaluator
        from services.skill_store import SkillOutcomeUnknown, get_skill_store

        if type(max_rewrites) is not int or not 0 <= max_rewrites <= 5:
            raise ValueError("max_rewrites must be between 0 and 5")
        store = get_skill_store()
        active = store.list_by_status("active")
        drafts = self.list_proposed_skills()
        scores = get_skill_evaluator().get_personal_scoreboard(include_untested=False, strict=True)
        eligible = [score for score in scores if score.status == "underperforming"
                    and (min_grades is None or score.total_graded >= min_grades)]
        summary: dict = {"considered": len(eligible), "rewritten": [], "skipped": [], "errors": []}
        attempts = 0
        for score in eligible:
            if attempts >= max_rewrites:
                break
            skill = next((row for row in active if row["name"] == score.skill_name), None)
            if not skill or skill.get("owner") != current_owner_id():
                summary["skipped"].append({"skill_name": score.skill_name, "reason": "not an owned tenant skill"})
                continue
            if any(row["skill_name"] == score.skill_name for row in drafts):
                summary["skipped"].append({"skill_name": score.skill_name, "reason": "draft already proposed"})
                continue
            attempts += 1
            try:
                result = self.smart_generator.rewrite_underperforming_skill(
                    skill_name=score.skill_name, category=skill["category"],
                    helpful_rate=score.helpful_rate, helpful_count=score.helpful_count,
                    total_graded=score.total_graded, status=score.status,
                )
            except SkillOutcomeUnknown:
                result = {"success": False, "skill_name": score.skill_name, "outcome": "unknown",
                          "error": "Skill outcome unknown; check drafts before retrying"}
            except Exception as exc:
                logger.warning("Skill rewrite failed: %s", type(exc).__name__)
                result = {"success": False, "skill_name": score.skill_name, "outcome": "unavailable",
                          "error": "Skill authoring failed"}
            summary["rewritten" if result.get("success") else "errors"].append(result)
        return summary

    def list_active_skills(self) -> list[dict]:
        from services.skill_catalog import packaged_skills
        from services.skill_store import get_skill_store

        active = get_skill_store().list_by_status("active")
        builtins = {skill.name for skill in packaged_skills()} if active else set()
        return [
            dict(skill_name=row["name"], category=row["category"], etag=row["etag"],
                 builtin_override=row["name"] in builtins, approved_updates=row.get("approved_updates", 0))
            for row in active
        ]

    def skill_already_exists(self, sanitized_name: str, category: str) -> bool:
        from services.skill_store import get_skill_store

        return get_skill_store().exists(sanitized_name)

    def _skill_already_exists(self, sanitized_name: str, category: str) -> bool:
        return self.skill_already_exists(sanitized_name, category)


_skill_factories: OrderedDict[tuple, tuple[float, SkillFactory]] = OrderedDict()
_skill_factory_lock = threading.Lock()


def get_skill_factory(llm_caller: Optional[Any] = None) -> SkillFactory:
    from services.owner_context import (current_auth_source, current_identity_tenant_id,
                                        current_owner_id, has_current_owner_context)
    from services.skill_store import team

    if not has_current_owner_context():
        raise PermissionError("Authenticated owner and tenant are required")
    try:
        tenant = team()
    except PermissionError as exc:
        raise PermissionError("Authenticated owner and tenant are required") from exc
    key = (tenant, current_owner_id(), current_identity_tenant_id(), current_auth_source())
    with _skill_factory_lock:
        now = time.monotonic()
        for old in [key for key, (last, _) in _skill_factories.items() if now - last >= _FACTORY_TTL_SECONDS]:
            del _skill_factories[old]
        entry = _skill_factories.pop(key, None)
        if entry is None:
            resolved_caller = llm_caller
            if resolved_caller is None:
                try:
                    from utils.llm_caller_factory import build_azure_openai_llm_caller

                    resolved_caller = build_azure_openai_llm_caller(
                        system_prompt="Author concise, actionable Haris SKILL.md proposals.",
                        temperature=0.3,
                        # An update returns the whole skill: up to about 4,000 tokens for the packaged ones, plus
                        # reasoning. At 50-75 tokens per second that takes minutes. Container Apps closes a request
                        # after 240 seconds, which leaves no room for a second attempt.
                        max_tokens=12000,
                        timeout=200.0,
                        single_attempt=True,
                        raise_errors=True,
                    )
                except Exception:
                    logger.debug("Skill authoring LLM unavailable")
                    resolved_caller = None
            factory = SkillFactory(llm_caller=resolved_caller)
        else:
            factory = entry[1]
        _skill_factories[key] = (now, factory)
        while len(_skill_factories) > _MAX_FACTORIES:
            _skill_factories.popitem(last=False)
        return factory


def reset_skill_factory() -> None:
    with _skill_factory_lock:
        _skill_factories.clear()


__all__ = ["WorkflowEvent", "WorkflowTracker", "WorkflowPattern", "PatternDetector",
           "SkillFactory", "SkillProposal", "get_skill_factory", "reset_skill_factory"]
