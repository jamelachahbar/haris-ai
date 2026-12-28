"""Shared LLM caller utility.

Builds a ``(prompt: str) -> str`` callable backed by the same Azure
OpenAI deployment the agent uses. Used by services that need ad-hoc
LLM calls outside the main agent loop (skill_factory for authoring,
skill_eval for grading, etc.) without each one re-implementing the
client construction.

Design choices:
  - **Sync interface** (``str -> str``) because the consumers
    (SmartSkillGenerator, SkillEvaluator) are sync. Internally calls
    the sync ``client.chat.completions.create`` from openai>=1.0.
  - **Lazy client construction** — the client is built on first call,
    not at import time. Avoids breaking module imports in test envs
    where AZURE_OPENAI_ENDPOINT isn't set.
  - **Graceful None** — when env vars are missing or client build
    fails, returns ``None`` instead of raising. Callers (SkillFactory,
    etc.) treat ``llm_caller=None`` as "fall back to non-LLM behavior".
  - **System-prompt + user-prompt split** — the caller can supply a
    system prompt at build time (e.g. "You are a skill author") so
    each ``call(prompt)`` only needs the user content. Defaults to
    "You are a helpful assistant" if none provided.
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

logger = logging.getLogger(__name__)


LLMCaller = Callable[[str], str]


class LLMCallError(RuntimeError):
    """No usable reply. The message is safe to show to users."""


def _failure_message(exc: Exception) -> str:
    from openai import APITimeoutError, RateLimitError

    if isinstance(exc, APITimeoutError):
        return "The model took too long to reply."
    if isinstance(exc, RateLimitError):
        return "The model is busy. Try again in a minute."
    return "The model call failed."


def build_azure_openai_llm_caller(
    *,
    system_prompt: str = "You are a helpful assistant.",
    temperature: float = 0.3,
    max_tokens: int = 1500,
    timeout: float = 30.0,
    deployment_override: Optional[str] = None,
    single_attempt: bool = False,
    raise_errors: bool = False,
) -> Optional[LLMCaller]:
    """Build a ``(prompt) -> str`` callable backed by Azure OpenAI.

    Returns ``None`` when configuration is missing or the client cannot
    be constructed — callers should treat None as "no LLM available"
    and fall back to non-LLM behavior.

    Args:
        system_prompt: System message prepended to every call. Set this
            per caller (e.g. "You are an expert skill author").
        temperature: Sampling temperature. Defaults to 0.3 for stable,
            mostly-deterministic output (suits skill authoring + grading).
        max_tokens: Token cap for the response, including the reasoning tokens
            of reasoning models. Override for chatty tasks.
        timeout: Per-call timeout in seconds.
        deployment_override: Use a different deployment than the agent's
            default. Useful if you want a cheaper model for ad-hoc calls.
        single_attempt: Disable SDK retries and the legacy parameter fallback.
        raise_errors: Raise ``LLMCallError`` for a failed or incomplete reply
            instead of returning an empty string.
    """
    try:
        from openai import OpenAI
        from azure.identity import get_bearer_token_provider
        from utils.cached_clients import get_azure_credential
        import core.config as config
    except ImportError:
        logger.debug("llm_caller_factory: missing import; returning None")
        return None

    endpoint = getattr(config, "AZURE_OPENAI_ENDPOINT", None)
    deployment = deployment_override or getattr(config, "AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", None)
    if not endpoint or not deployment:
        logger.debug("llm_caller_factory: endpoint/deployment not configured; returning None")
        return None

    try:
        credential = get_azure_credential()
        token_provider = get_bearer_token_provider(
            credential, "https://ai.azure.com/.default"
        )
        client = OpenAI(
            base_url=f"{endpoint.rstrip('/')}/openai/v1/",
            api_key=token_provider,
            timeout=timeout,
            max_retries=0 if single_attempt else 1,
        )
    except Exception:
        logger.warning("llm_caller_factory: failed to build Azure OpenAI client")
        return None

    def call(prompt: str) -> str:
        """Single-shot LLM call. Returns response text, or an empty string on error unless raise_errors is set."""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ]
        payload = {"model": deployment, "messages": messages}
        if config.supports_sampling(deployment):
            payload["temperature"] = temperature
        try:
            try:
                response = client.chat.completions.create(
                    **payload, max_completion_tokens=max_tokens,
                )
            except TypeError:
                if single_attempt:
                    raise
                # Older client / model rejected max_completion_tokens
                response = client.chat.completions.create(
                    **payload, max_tokens=max_tokens,
                )
            choice = response.choices[0]
            finish = getattr(choice, "finish_reason", None)
            if isinstance(finish, str) and finish != "stop":
                logger.warning("Ignoring incomplete model response: %s", finish)
                if raise_errors:
                    raise LLMCallError("The model's reply was cut off because it was too long." if finish == "length"
                                       else "The model stopped before finishing its reply.")
                return ""
            content = choice.message.content or ""
            return content.strip()
        except LLMCallError:
            raise
        except Exception as exc:
            logger.warning("llm_caller: chat.completions.create failed: %s", type(exc).__name__)
            if raise_errors:
                raise LLMCallError(_failure_message(exc)) from None
            return ""

    return call


__all__ = ["LLMCallError", "LLMCaller", "build_azure_openai_llm_caller"]
