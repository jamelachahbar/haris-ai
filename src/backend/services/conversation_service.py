"""
Conversation Service - Business logic for agent conversations with tracing.

Following FastAPI best practices:
- Service layer handles business logic
- Tracing concerns separated from HTTP layer
- DRY principles applied
"""

import json
import uuid
import logging
import time
import re
from typing import Generator, Dict, Any, Optional
from dataclasses import dataclass
from enum import Enum

import tiktoken
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from services.agent_runner import stream_response
from core import config
from core.version import VERSION
from models.sse_contract import TokenUsage, encode_sse

logger = logging.getLogger(__name__)

_KPI_BLOCK_RE = re.compile(r"<!--ui:([\w-]+)-->([\s\S]*?)<!--/ui-->")
_VALID_KPI_STATUS = {"green", "yellow", "red", "info", "na"}


class ResponseFormat(Enum):
    STREAMING = "streaming"
    JSON = "json"
    CONTENT_ONLY = "content_only"


@dataclass(frozen=True)
class TokenMetrics:
    """Immutable token metrics for better data handling."""
    input_tokens: int
    output_tokens: int
    total_tokens: int
    
    @classmethod
    def create(cls, input_tokens: int, output_tokens: int) -> 'TokenMetrics':
        return cls(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens
        )

    def as_dict(self) -> Dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass
class ConversationMetrics:
    """Mutable conversation metrics that update during streaming."""
    tokens: TokenMetrics
    message_count: int
    duration_seconds: float = 0.0
    
    def update_output_tokens(self, additional_tokens: int) -> None:
        """Update output tokens and recalculate totals."""
        new_output = self.tokens.output_tokens + additional_tokens
        self.tokens = TokenMetrics.create(self.tokens.input_tokens, new_output)
        self.message_count += 1

    def as_dict(self) -> Dict[str, Any]:
        return {
            "tokens": self.tokens.as_dict(),
            "message_count": self.message_count,
            "duration_seconds": self.duration_seconds,
        }


@dataclass
class SessionTokenTracker:
    """Tracks cumulative tokens per session across exchanges."""
    input_tokens: int = 0
    output_tokens: int = 0
    exchanges: int = 0

    def update(self, metrics: TokenMetrics) -> None:
        self.input_tokens += metrics.input_tokens
        self.output_tokens += metrics.output_tokens
        self.exchanges += 1

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def as_dict(self) -> Dict[str, int]:
        return {
            "session_input_tokens": self.input_tokens,
            "session_output_tokens": self.output_tokens,
            "session_total_tokens": self.total_tokens,
            "session_exchanges": self.exchanges,
        }


@dataclass
class ContextUsage:
    """Comprehensive context window usage metrics."""
    current_tokens: int
    max_tokens: int
    percentage_used: float
    message_count: int
    tokens_remaining: int
    status: str  # "ok", "warning", "critical"
    
    @classmethod
    def create(
        cls,
        current_tokens: int,
        max_tokens: int,
        message_count: int = 0,
    ) -> "ContextUsage":
        percentage = (current_tokens / max_tokens * 100) if max_tokens > 0 else 0
        tokens_remaining = max(0, max_tokens - current_tokens)
        
        # Determine status based on usage
        if percentage >= 85:
            status = "critical"
        elif percentage >= 70:
            status = "warning"
        else:
            status = "ok"
        
        return cls(
            current_tokens=current_tokens,
            max_tokens=max_tokens,
            percentage_used=round(percentage, 1),
            message_count=message_count,
            tokens_remaining=tokens_remaining,
            status=status
        )
    
    def as_dict(self) -> Dict[str, Any]:
        return {
            "current_tokens": self.current_tokens,
            "max_tokens": self.max_tokens,
            "percentage_used": self.percentage_used,
            "message_count": self.message_count,
            "tokens_remaining": self.tokens_remaining,
            "status": self.status,
        }


# In-memory tracking per session
session_token_usage: Dict[str, SessionTokenTracker] = {}


class ConversationService:
    """Service for handling agent conversations with Azure AI Foundry tracing."""
    
    def __init__(self):
        self.tracer = trace.get_tracer(__name__, VERSION)

    def _update_session_token_usage(self, session_id: str, metrics: TokenMetrics) -> SessionTokenTracker:
        tracker = session_token_usage.get(session_id) or SessionTokenTracker()
        tracker.update(metrics)
        session_token_usage[session_id] = tracker
        return tracker

    def get_session_token_usage(self, session_id: str) -> Optional[SessionTokenTracker]:
        return session_token_usage.get(session_id)
    
    def get_context_usage(self, session_id: str, current_tokens: Optional[int] = None) -> ContextUsage:
        """
        Get comprehensive context usage metrics for a session.
        
        Args:
            session_id: Session identifier
            current_tokens: Override token count (if None, calculates from session tracker)
        """
        tracker = session_token_usage.get(session_id)
        model_name = config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME
        max_tokens = config.get_max_context_tokens(model_name)
        
        if current_tokens is not None:
            tokens = current_tokens
        elif tracker:
            tokens = tracker.total_tokens
        else:
            tokens = 0
        
        message_count = tracker.exchanges if tracker else 0
        
        return ContextUsage.create(
            current_tokens=tokens,
            max_tokens=max_tokens,
            message_count=message_count,
        )
    
    def _get_model_name(self) -> str:
        """Get the model name using the same logic as agent_runner."""
        model_name = config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME
        if not model_name:
            logger.warning("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME not set. Using default model.")
            model_name = "gpt-4o-mini"
        return model_name
    
    def _get_token_encoding(self):
        """Get tiktoken encoding for the model.
        
        For non-OpenAI models (Claude, Grok) we use cl100k_base as a reasonable
        approximation — tiktoken doesn't have native encoders for those models.
        """
        try:
            model_name = self._get_model_name().lower()
            if "gpt-4" in model_name or "gpt-5" in model_name:
                return tiktoken.encoding_for_model("gpt-4")
            elif "gpt-3.5" in model_name:
                return tiktoken.encoding_for_model("gpt-3.5-turbo")
            else:
                # cl100k_base is a reasonable approximation for Claude/Grok/other models
                return tiktoken.get_encoding("cl100k_base")
        except Exception as e:
            logger.warning(f"Could not get tiktoken encoding: {e}, falling back to cl100k_base")
            return tiktoken.get_encoding("cl100k_base")
    
    def _calculate_input_tokens(self, prompt: str) -> int:
        """Calculate input tokens from prompt text using tiktoken."""
        try:
            encoding = self._get_token_encoding()
            return len(encoding.encode(prompt))
        except Exception as e:
            logger.warning(f"Token counting failed: {e}, using fallback")
            return len(prompt) // 4  # Fallback to rough estimation
    
    def _extract_content_from_chunk(self, chunk: str) -> str:
        """Extract content from streaming chunk, return empty string if invalid."""
        if not chunk.startswith("data: ") or "[DONE]" in chunk:
            return ""
        
        try:
            data = json.loads(chunk.replace("data: ", "").strip())
            if "content" in data and data.get("role") in ("agent", "assistant"):
                content = data["content"]
                return content if content and content.strip() else ""
        except json.JSONDecodeError:
            pass
        return ""
    
    def _count_tokens_from_content(self, content: str) -> int:
        """Count tokens from content string using tiktoken."""
        if not content:
            return 0
        try:
            encoding = self._get_token_encoding()
            return len(encoding.encode(content))
        except Exception as e:
            logger.warning(f"Token counting failed: {e}, using fallback")
            return len(content) // 4 if content else 0
    
    def _count_tokens_from_chunk(self, chunk: str) -> int:
        """Extract and count tokens from a streaming chunk."""
        content = self._extract_content_from_chunk(chunk)
        return self._count_tokens_from_content(content)

    def _extract_first_number(self, value: Any) -> Optional[float]:
        """Best-effort parse for KPI numeric values from numbers or strings."""
        if isinstance(value, (int, float)):
            return float(value)
        if not isinstance(value, str):
            return None
        match = re.search(r"[-+]?\d+(?:,\d{3})*(?:\.\d+)?", value)
        if not match:
            return None
        try:
            return float(match.group(0).replace(",", ""))
        except ValueError:
            return None

    def _infer_kpi_status(self, label: str, kpi: Dict[str, Any]) -> str:
        """Infer a status when the LLM omits one in a KPI card payload."""
        raw_status = str(kpi.get("status") or "").lower().strip()
        if raw_status in _VALID_KPI_STATUS:
            return raw_status

        label_l = (label or "").lower()

        # Variance KPIs: negative variance is favorable (under budget).
        if "variance" in label_l:
            pct_val = self._extract_first_number(kpi.get("percent"))
            if pct_val is None:
                display = str(kpi.get("display") or kpi.get("value") or "")
                pct_match = re.search(r"\((-?\d+(?:\.\d+)?)%\)", display)
                if pct_match:
                    try:
                        pct_val = float(pct_match.group(1))
                    except ValueError:
                        pct_val = None
            if pct_val is not None:
                if pct_val <= -10:
                    return "green"
                if pct_val < 0:
                    return "yellow"
                if pct_val < 10:
                    return "yellow"
                return "red"

            # Fallback for currency-only variance strings.
            num_val = self._extract_first_number(kpi.get("value"))
            if num_val is not None:
                return "green" if num_val < 0 else "red"

        return "info"

    def _default_kpi_formula(self, label: str) -> str:
        """Provide readable default formulas for budget KPI cards."""
        label_l = (label or "").lower()
        if "actual variance" in label_l:
            return "Actual variance = Current spend − Budget"
        if "forecast variance" in label_l:
            return "Forecast variance = Forecast spend − Budget"
        if "current spend" in label_l:
            return "Current spend = Sum of actual costs in selected period"
        if "forecast spend" in label_l:
            return "Forecast spend = Projected end-of-period cost"
        if label_l == "budget" or "budget" in label_l:
            return "Budget = Configured spending limit for the period"
        return "Derived from budget and spend context"

    def _default_kpi_thresholds(self, label: str) -> str:
        """Provide sensible defaults when thresholds are omitted by the model."""
        label_l = (label or "").lower()
        if "variance" in label_l:
            return "Green < 0% · Yellow 0-10% · Red > 10%"
        return "Informational"

    def _default_kpi_detail(self, label: str, status: str) -> str:
        """Provide tooltip detail text when omitted by the model."""
        label_l = (label or "").lower()
        if "actual variance" in label_l:
            if status == "green":
                return "Current spend is below budget (favorable variance)."
            if status == "red":
                return "Current spend is above budget (unfavorable variance)."
            return "Current spend is near budget."
        if "forecast variance" in label_l:
            if status == "green":
                return "Forecasted spend is below budget."
            if status == "red":
                return "Forecasted spend is projected above budget."
            return "Forecasted spend is near budget."
        if "budget" in label_l:
            return "Configured cost guardrail used for variance checks."
        if "spend" in label_l:
            return "Measured or forecasted spend for the selected period."
        return "KPI generated from budget variance context."

    def _normalize_kpi_blocks_in_content(self, content: str, *, session_id: str) -> str:
        """Backfill missing KPI card semantics in LLM-emitted UI blocks."""
        if not content or "<!--ui:" not in content:
            return content

        logged_once = False

        def _replace(match: re.Match[str]) -> str:
            nonlocal logged_once
            block_type = match.group(1)
            raw_json = match.group(2).strip()
            if block_type not in {"kpi-strip", "cost-kpi-strip", "budget-kpi-strip"}:
                return match.group(0)
            try:
                payload = json.loads(raw_json)
            except json.JSONDecodeError:
                return match.group(0)

            kpis = payload.get("kpis")
            if not isinstance(kpis, list):
                return match.group(0)

            for kpi in kpis:
                if not isinstance(kpi, dict):
                    continue
                label = str(kpi.get("label") or kpi.get("name") or "KPI")
                status = self._infer_kpi_status(label, kpi)
                kpi["status"] = status
                if not kpi.get("formula"):
                    kpi["formula"] = self._default_kpi_formula(label)
                if not kpi.get("thresholds"):
                    kpi["thresholds"] = self._default_kpi_thresholds(label)
                if not kpi.get("detail"):
                    kpi["detail"] = self._default_kpi_detail(label, status)

            if not logged_once:
                logged_once = True
                sample = [
                    {
                        "label": str(k.get("label") or k.get("name") or ""),
                        "status": k.get("status"),
                        "has_detail": bool(k.get("detail")),
                        "has_formula": bool(k.get("formula")),
                        "has_thresholds": bool(k.get("thresholds")),
                    }
                    for k in kpis[:6]
                    if isinstance(k, dict)
                ]
                logger.info(
                    "[KPI-NORMALIZE] session=%s block=%s sample=%s",
                    session_id,
                    block_type,
                    sample,
                )

            normalized_json = json.dumps(payload, separators=(",", ":"))
            return f"<!--ui:{block_type}-->{normalized_json}<!--/ui-->"

        return _KPI_BLOCK_RE.sub(_replace, content)

    def _normalize_stream_chunk(self, chunk: str, *, session_id: str) -> str:
        """Normalize assistant payloads inside SSE chunks before streaming out."""
        if not chunk.startswith("data: ") or "[DONE]" in chunk:
            return chunk
        try:
            data = json.loads(chunk.replace("data: ", "").strip())
        except json.JSONDecodeError:
            return chunk

        if data.get("role") in ("agent", "assistant") and isinstance(data.get("content"), str):
            normalized = self._normalize_kpi_blocks_in_content(data["content"], session_id=session_id)
            if normalized != data["content"]:
                data["content"] = normalized
                return f"data: {json.dumps(data)}\n\n"
        return chunk
    
    def _setup_azure_ai_span_attributes(self, span: trace.Span, session_id: str, prompt: str, format_type: ResponseFormat) -> None:
        """Set up Azure AI Foundry attributes on an existing span."""
        import os
        
        model_name = self._get_model_name()
        project_endpoint = os.getenv("PROJECT_ENDPOINT")
        
        # Azure AI Foundry REQUIRED semantic conventions
        span.set_attribute("gen_ai.system", "azure_openai")
        span.set_attribute("gen_ai.operation.name", "completions")
        span.set_attribute("gen_ai.request.model", model_name)
        span.set_attribute("gen_ai.request.temperature", 0.2)
        span.set_attribute("gen_ai.request.max_tokens", 4000)
        
        # Session and conversation metadata
        span.set_attribute("session.id", session_id)
        span.set_attribute("user.query", prompt[:200])
        span.set_attribute("conversation.format", format_type.value)
        span.set_attribute("gen_ai.response.id", str(uuid.uuid4()))
        
        # Azure specific namespace and schema
        span.set_attribute("az.namespace", "Microsoft.CognitiveServices")
        span.set_attribute("az.schema_url", "https://opentelemetry.io/schemas/1.24.0")
        
        # Azure AI project context if available
        if project_endpoint:
            span.set_attribute("server.address", project_endpoint)
            try:
                project_id = project_endpoint.split('/')[-1].split('.')[0]
                span.set_attribute("az.ai_project.name", project_id)
            except Exception:
                logger.warning("Failed to extract project ID from endpoint")
        
        # CRITICAL: Initialize token counts - Azure AI Foundry requires these
        input_tokens = self._calculate_input_tokens(prompt)
        span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", 0)
        span.set_attribute("gen_ai.usage.total_tokens", input_tokens)
    
    def _finalize_azure_ai_span(self, span: trace.Span, metrics: ConversationMetrics) -> None:
        """Finalize Azure AI span with conversation metrics for Azure AI Foundry."""
        model_name = self._get_model_name()
        
        # CRITICAL: Final token counts - Azure AI Foundry tracks these
        span.set_attribute("gen_ai.usage.input_tokens", metrics.tokens.input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", max(metrics.tokens.output_tokens, 1))
        span.set_attribute("gen_ai.usage.total_tokens", metrics.tokens.total_tokens)
        
        # Response completion attributes
        span.set_attribute("gen_ai.response.model", model_name)
        span.set_attribute("gen_ai.response.finish_reason", "stop")
        
        # Conversation metadata
        span.set_attribute("conversation.messages_count", metrics.message_count + 1)
        
        # Azure AI Foundry success status
        span.set_status(trace.Status(trace.StatusCode.OK))
        
        logger.info(f"Azure AI Foundry span finalized: {metrics.tokens.input_tokens} input + {metrics.tokens.output_tokens} output = {metrics.tokens.total_tokens} total tokens")
    
    def stream_conversation(self, prompt: str, session_id: str) -> Generator[str, None, None]:
        """Stream a conversation with full tracing as child of current HTTP span."""
        # Not start_as_current_span: Starlette runs each next() in a fresh copied Context,
        # so a span held current across yields can't be detached.
        conversation_span = self.tracer.start_span("gen_ai.client.completions")
        span_ctx = trace.set_span_in_context(conversation_span)
        try:
            # Set up Azure AI Foundry attributes
            self._setup_azure_ai_span_attributes(conversation_span, session_id, prompt, ResponseFormat.STREAMING)
            
            # Initialize metrics
            metrics = ConversationMetrics(
                tokens=TokenMetrics.create(self._calculate_input_tokens(prompt), 0),
                message_count=0
            )
            
            inner = stream_response(prompt, session_id)
            try:
                # Stream and track tokens
                while True:
                    token = otel_context.attach(span_ctx)
                    try:
                        chunk = next(inner)
                    except StopIteration:
                        break
                    finally:
                        otel_context.detach(token)

                    chunk = self._normalize_stream_chunk(chunk, session_id=session_id)
                    chunk_tokens = self._count_tokens_from_chunk(chunk)
                    if chunk_tokens > 0:
                        metrics.update_output_tokens(chunk_tokens)
                        # CRITICAL: Update span with current token metrics for Azure AI Foundry
                        conversation_span.set_attribute("gen_ai.usage.output_tokens", metrics.tokens.output_tokens)
                        conversation_span.set_attribute("gen_ai.usage.total_tokens", metrics.tokens.total_tokens)
                        logger.debug(f"Token update: input={metrics.tokens.input_tokens}, output={metrics.tokens.output_tokens}, total={metrics.tokens.total_tokens}")
                    
                    yield chunk
                
                # Finalize metrics
                self._finalize_azure_ai_span(conversation_span, metrics)
                session_tracker = self._update_session_token_usage(session_id, metrics.tokens)
                context_usage = self.get_context_usage(session_id, session_tracker.total_tokens if session_tracker else 0)
                
                # Log context usage prominently for debugging
                logger.info(
                    f"📊 CONTEXT: Session {session_id[:8]}... - "
                    f"{context_usage.current_tokens:,}/{context_usage.max_tokens:,} tokens "
                    f"({context_usage.percentage_used:.1f}%) [{context_usage.status}]"
                )
                
                # Emit final usage event with context_usage for streaming clients
                yield encode_sse(TokenUsage(
                    token_usage=metrics.tokens.as_dict(),
                    session_token_usage=session_tracker.as_dict() if session_tracker else None,
                    context_usage=context_usage.as_dict(),
                ))
                
            except Exception as e:
                conversation_span.record_exception(e)
                conversation_span.set_attribute("error.type", type(e).__name__)
                conversation_span.set_attribute("error.message", str(e))
                conversation_span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
                logger.error(f"Conversation error: {e}")
                raise
            finally:
                inner.close()
        finally:
            conversation_span.end()
    
    def get_conversation_json(self, prompt: str, session_id: str) -> Dict[str, Any]:
        """Get conversation result as JSON with full tracing as child of current HTTP span."""
        # Create Azure AI conversation span as child of current HTTP span
        with self.tracer.start_as_current_span("gen_ai.client.completions") as conversation_span:
            # Set up Azure AI Foundry attributes
            self._setup_azure_ai_span_attributes(conversation_span, session_id, prompt, ResponseFormat.JSON)
            
            # Initialize metrics
            metrics = ConversationMetrics(
                tokens=TokenMetrics.create(self._calculate_input_tokens(prompt), 0),
                message_count=0
            )
            
            try:
                final_message = None
                
                # Process stream and extract final message
                for chunk in stream_response(prompt, session_id):
                    if chunk.startswith("data: "):
                        data_line = chunk.replace("data: ", "").strip()
                        try:
                            payload = json.loads(data_line)
                            if payload.get("content") == "[DONE]":
                                break
                            if payload.get("role") in ("agent", "assistant") and "content" in payload:
                                if isinstance(payload.get("content"), str):
                                    payload["content"] = self._normalize_kpi_blocks_in_content(
                                        payload["content"],
                                        session_id=session_id,
                                    )
                                final_message = payload
                                content = payload.get("content", "")
                                if content and content.strip():
                                    chunk_tokens = self._count_tokens_from_content(content)
                                    metrics.update_output_tokens(chunk_tokens)
                                    # Update span with current token metrics for Azure AI Foundry
                                    conversation_span.set_attribute("gen_ai.usage.output_tokens", metrics.tokens.output_tokens)
                                    conversation_span.set_attribute("gen_ai.usage.total_tokens", metrics.tokens.total_tokens)
                        except json.JSONDecodeError:
                            continue
                
                # Finalize span
                self._finalize_azure_ai_span(conversation_span, metrics)
                
                if final_message:
                    session_tracker = self._update_session_token_usage(session_id, metrics.tokens)
                    context_usage = self.get_context_usage(session_id, session_tracker.total_tokens if session_tracker else 0)
                    return {
                        "response": final_message,
                        "token_usage": metrics.tokens.as_dict(),
                        "session_token_usage": session_tracker.as_dict() if session_tracker else None,
                        "context_usage": context_usage.as_dict(),
                    }
                else:
                    raise ValueError("No valid agent response was received.")
                    
            except Exception as e:
                conversation_span.record_exception(e)
                conversation_span.set_attribute("error.type", type(e).__name__)
                conversation_span.set_attribute("error.message", str(e))
                conversation_span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
                logger.error(f"JSON conversation error: {e}")
                raise
    
    def get_conversation_content_only(self, prompt: str, session_id: str) -> str:
        """Get only the content string from conversation."""
        result = self.get_conversation_json(prompt, session_id)
        return result.get("response", {}).get("content", "")


# Singleton service instance
conversation_service = ConversationService()