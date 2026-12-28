"""
Retry handler with exponential backoff for Azure AI Foundry operations.

This module provides retry logic for handling rate limits (429 errors) and 
transient failures when calling Azure AI Foundry APIs.
"""

import logging
import math
import random
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar

from opentelemetry import trace

T = TypeVar('T')
logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class RateLimitError(Exception):
    """Raised when a rate limit is encountered (HTTP 429)."""
    pass


class RetriableError(Exception):
    """Raised for errors that should be retried (transient failures)."""
    pass


def _exception_chain(exception: Exception):
    """Walk SDK wrappers without following cyclic cause/context links."""
    pending = [exception]
    seen: set[int] = set()
    while pending and len(seen) < 16:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend(e for e in (current.__cause__, current.__context__)
                       if isinstance(e, Exception))


def retry_after_seconds(exception: Exception) -> float | None:
    """Read genuine retry headers: seconds, HTTP date, or milliseconds."""
    for current in _exception_chain(exception):
        for obj in (current, getattr(current, "response", None)):
            delay = parse_retry_after(getattr(obj, "headers", None))
            if delay is not None:
                return delay
    return None


def parse_retry_after(headers: Any) -> float | None:
    """Parse only allowlisted retry headers, shared with structured MCP errors."""
    if not hasattr(headers, "items"):
        return None
    headers = {str(k).lower(): v for k, v in headers.items()}
    for key, scale in (("retry-after", 1), ("retry-after-ms", .001),
                       ("x-ms-retry-after-ms", .001)):
        value = headers.get(key)
        if value is None:
            continue
        try:
            delay = float(value) * scale
        except (ValueError, TypeError):
            if key != "retry-after":
                continue
            try:
                date = parsedate_to_datetime(str(value))
                if date.tzinfo is None:
                    continue
                delay = (date - datetime.now(UTC)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                continue
        if math.isfinite(delay) and delay >= 0:
            return delay
    return None


def user_error_message(exception: Exception) -> str:
    if not is_rate_limit_error(exception):
        return str(exception)
    delay = retry_after_seconds(exception)
    wait = f"Please wait {math.ceil(delay)} seconds" if delay is not None else "Please wait a moment"
    return f"Haris is temporarily rate limited by its AI service. {wait}, then try again."


def is_rate_limit_error(exception: Exception) -> bool:
    """
    Check if an exception is a rate limit error.
    
    Args:
        exception: Exception to check
        
    Returns:
        True if this is a rate limit error, False otherwise
    """
    for current in _exception_chain(exception):
        if any(str(getattr(obj, "status_code", "")) == "429"
               for obj in (current, getattr(current, "response", None))):
            return True
        # Never mistake timestamps or quota amounts for HTTP status.
        if re.search(r"\b(?:HTTP(?:\s+status)?|status(?:_code|\s+code)?|error(?:\s+code)?)"
                     r"\s*[:=]?\s*429\b|\b429\s*(?:Too Many Requests|rate limit)",
                     str(current), re.IGNORECASE):
            return True
        text = str(current).lower()
        if any(term in text for term in ("rate limit", "ratelimit", "too many requests",
                                         "token quota", "tokens quota", "token rate")):
            return True
    return False


def is_retriable_error(exception: Exception) -> bool:
    """
    Check if an exception should be retried (transient failure).
    
    Args:
        exception: Exception to check
        
    Returns:
        True if this error should be retried, False otherwise
    """
    # Rate limit errors are always retriable
    if is_rate_limit_error(exception):
        return True
    
    # Check for HTTP 503 (Service Unavailable) or 504 (Gateway Timeout)
    if hasattr(exception, 'status_code'):
        if exception.status_code in (503, 504):
            return True
    
    # Check for timeout or connection errors
    error_str = str(exception).lower()
    transient_indicators = [
        'timeout',
        'connection',
        'unavailable',
        'temporary',
        'throttl'
    ]
    
    return any(indicator in error_str for indicator in transient_indicators)


def get_retry_delay(
    exception: Exception,
    attempt: int,
    base_delay: float,
    max_delay: float,
    backoff_factor: float,
    jitter: bool
) -> float:
    """
    Calculate retry delay with exponential backoff and optional jitter.
    
    Args:
        exception: The exception that occurred
        attempt: Current retry attempt number (0-indexed)
        base_delay: Initial delay in seconds
        max_delay: Maximum delay in seconds
        backoff_factor: Multiplier for delay between retries
        jitter: Whether to add random jitter
        
    Returns:
        Delay in seconds before next retry
    """
    # Calculate exponential backoff delay
    delay = min(base_delay * (backoff_factor ** attempt), max_delay)
    
    # Add jitter (random variation) to prevent thundering herd
    if jitter:
        jitter_amount = random.uniform(0, 0.1 * delay)
        delay += jitter_amount
    
    # For rate limit errors, respect Retry-After header if available
    if is_rate_limit_error(exception):
        retry_after = retry_after_seconds(exception)
        if retry_after is not None:
            delay = max(delay, retry_after)
    
    return delay


def retry_with_exponential_backoff(
    func: Callable[[], T],
    max_retries: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    backoff_factor: float = 2.0,
    jitter: bool = True,
    operation_name: str = "operation"
) -> T:
    """
    Retry a function with exponential backoff and optional jitter.
    
    This function is designed to handle rate limits (429 errors) and transient
    failures when calling Azure AI Foundry APIs.
    
    Args:
        func: Function to retry (should take no arguments)
        max_retries: Maximum number of retry attempts (default: 3)
        base_delay: Initial delay in seconds (default: 1.0)
        max_delay: Maximum delay in seconds (default: 60.0)
        backoff_factor: Multiplier for delay between retries (default: 2.0)
        jitter: Add random jitter to delays (default: True)
        operation_name: Name of the operation for logging (default: "operation")
    
    Returns:
        Result of the function
        
    Raises:
        Last exception if all retries fail
        
    Example:
        >>> def create_agent():
        ...     return client.agents.create_agent(...)
        >>> agent = retry_with_exponential_backoff(
        ...     create_agent,
        ...     max_retries=5,
        ...     base_delay=2.0,
        ...     operation_name="agent.create"
        ... )
    """
    span = trace.get_current_span()
    if span:
        span.set_attribute("retry.operation", operation_name)
        span.set_attribute("retry.max_retries", max_retries)
    
    last_exception = None
    
    for attempt in range(max_retries + 1):
        try:
            # Execute the function
            result = func()
            
            # Log successful retry if not first attempt
            if attempt > 0:
                logger.info(
                    f"✅ {operation_name} succeeded after {attempt} retry attempt(s)"
                )
                if span:
                    span.set_attribute("retry.success_after_attempts", attempt)
            
            if span:
                span.set_attribute("retry.success", True)
            return result
            
        except Exception as e:
            last_exception = e
            
            # Check if this error should be retried
            if not is_retriable_error(e):
                logger.warning(
                    f"❌ {operation_name} failed with non-retriable error: {str(e)}"
                )
                if span:
                    span.set_attribute("retry.success", False)
                    span.set_attribute("retry.non_retriable_error", True)
                    span.record_exception(e)
                raise
            
            # Last attempt - raise the exception
            if attempt == max_retries:
                logger.error(
                    f"❌ {operation_name} failed after {max_retries} retry attempts: {str(e)}"
                )
                if span:
                    span.set_attribute("retry.success", False)
                    span.set_attribute("retry.exhausted", True)
                    span.set_attribute("retry.final_attempts", attempt + 1)
                    span.record_exception(e)
                raise
            
            # Calculate delay with exponential backoff
            delay = get_retry_delay(
                e, attempt, base_delay, max_delay, backoff_factor, jitter
            )
            
            # Determine error type for logging
            error_type = "rate_limit" if is_rate_limit_error(e) else "transient_error"
            
            # Log rate limits at ERROR level for high visibility
            if error_type == "rate_limit":
                logger.error(
                    f"🚨 RATE LIMIT HIT: {operation_name} (attempt {attempt + 1}/{max_retries + 1}). "
                    f"Error: {str(e)}. Waiting {delay:.2f}s before retry..."
                )
            else:
                logger.warning(
                    f"⚠️ {operation_name} failed on attempt {attempt + 1}/{max_retries + 1} "
                    f"({error_type}): {str(e)}. Retrying in {delay:.2f}s..."
                )
            
            # Record retry attempt in span
            if span:
                span.set_attribute(f"retry.attempt_{attempt}.error_type", error_type)
                span.set_attribute(f"retry.attempt_{attempt}.error_message", str(e))
                span.set_attribute(f"retry.attempt_{attempt}.delay_seconds", delay)
            
            # Sleep before next retry
            time.sleep(delay)
    
    # This should never be reached, but just in case
    if last_exception:
        raise last_exception
    else:
        raise RuntimeError(f"{operation_name} failed after {max_retries} retries")
