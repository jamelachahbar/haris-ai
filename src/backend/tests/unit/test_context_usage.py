"""
Tests for Context Usage API Response (US-008).

Tests the ContextUsage dataclass and its integration with
conversation service for exposing context metrics in API responses.
"""

import pytest
from dataclasses import dataclass
from unittest.mock import patch, MagicMock

from services.conversation_service import (
    ContextUsage,
    SessionTokenTracker,
    TokenMetrics,
    ConversationService,
    session_token_usage,
)


class TestContextUsage:
    """Tests for ContextUsage dataclass."""
    
    def test_create_basic(self):
        usage = ContextUsage.create(
            current_tokens=50000,
            max_tokens=128000,
        )
        assert usage.current_tokens == 50000
        assert usage.max_tokens == 128000
        assert usage.percentage_used == pytest.approx(39.1, rel=0.1)
        assert usage.tokens_remaining == 78000
        assert usage.status == "ok"
    
    def test_create_warning_status(self):
        # 70-85% usage = warning
        usage = ContextUsage.create(
            current_tokens=96000,  # 75% of 128000
            max_tokens=128000,
        )
        assert usage.status == "warning"
        assert usage.percentage_used == 75.0
    
    def test_create_critical_status(self):
        # >= 85% usage = critical
        usage = ContextUsage.create(
            current_tokens=115000,  # ~90% of 128000
            max_tokens=128000,
        )
        assert usage.status == "critical"
    
    def test_create_with_message_count(self):
        usage = ContextUsage.create(
            current_tokens=50000,
            max_tokens=128000,
            message_count=10,
        )
        assert usage.message_count == 10
    
    def test_as_dict(self):
        usage = ContextUsage.create(
            current_tokens=64000,
            max_tokens=128000,
            message_count=8,
        )
        d = usage.as_dict()
        
        assert d["current_tokens"] == 64000
        assert d["max_tokens"] == 128000
        assert d["percentage_used"] == 50.0
        assert d["message_count"] == 8
        assert d["tokens_remaining"] == 64000
        assert d["status"] == "ok"
    
    def test_zero_max_tokens(self):
        """Test edge case of zero max tokens."""
        usage = ContextUsage.create(
            current_tokens=100,
            max_tokens=0,
        )
        assert usage.percentage_used == 0
        assert usage.tokens_remaining == 0
    
    def test_negative_remaining(self):
        """Test when current exceeds max (shouldn't happen but handle gracefully)."""
        usage = ContextUsage.create(
            current_tokens=130000,
            max_tokens=128000,
        )
        assert usage.tokens_remaining == 0  # Should be 0, not negative
        assert usage.status == "critical"


class TestConversationServiceContextUsage:
    """Tests for ConversationService context usage methods."""
    
    def setup_method(self):
        """Reset state before each test."""
        session_token_usage.clear()
    
    def test_get_context_usage_no_session(self):
        service = ConversationService()
        usage = service.get_context_usage("nonexistent-session")
        
        assert usage.current_tokens == 0
        assert usage.message_count == 0
        assert usage.status == "ok"
    
    def test_get_context_usage_with_tracker(self):
        service = ConversationService()
        
        # Set up session tracker
        tracker = SessionTokenTracker()
        tracker.update(TokenMetrics.create(5000, 3000))
        tracker.update(TokenMetrics.create(4000, 2000))
        session_token_usage["test-session"] = tracker
        
        usage = service.get_context_usage("test-session")
        
        assert usage.current_tokens == 14000  # 5000+3000+4000+2000
        assert usage.message_count == 2  # 2 exchanges
    
    def test_get_context_usage_with_override(self):
        service = ConversationService()
        
        # Even with tracker, override should be used
        tracker = SessionTokenTracker()
        tracker.update(TokenMetrics.create(5000, 3000))
        session_token_usage["test-session"] = tracker
        
        usage = service.get_context_usage("test-session", current_tokens=50000)
        
        assert usage.current_tokens == 50000  # Override used
        assert usage.message_count == 1  # Still uses tracker for message count


class TestContextUsageIntegration:
    """Integration tests for context usage in responses."""
    
    def setup_method(self):
        session_token_usage.clear()
    
    def test_session_tracker_update_reflects_in_context(self):
        """Test that updating session tracker reflects in context usage."""
        service = ConversationService()
        
        # Simulate conversation progress
        metrics1 = TokenMetrics.create(10000, 8000)
        service._update_session_token_usage("test-session", metrics1)
        
        usage1 = service.get_context_usage("test-session")
        assert usage1.current_tokens == 18000
        assert usage1.message_count == 1
        
        # More conversation
        metrics2 = TokenMetrics.create(12000, 10000)
        service._update_session_token_usage("test-session", metrics2)
        
        usage2 = service.get_context_usage("test-session")
        assert usage2.current_tokens == 40000
        assert usage2.message_count == 2
    
    def test_context_usage_status_progression(self, monkeypatch):
        """Test status changes as context fills up."""
        # Thresholds below assume a 128K window, independent of the configured model.
        monkeypatch.setenv("MAX_CONTEXT_TOKENS", "128000")
        service = ConversationService()
        
        # Start OK
        usage = service.get_context_usage("test", current_tokens=50000)
        assert usage.status == "ok"
        
        # Move to warning
        usage = service.get_context_usage("test", current_tokens=96000)
        assert usage.status == "warning"
        
        # Move to critical
        usage = service.get_context_usage("test", current_tokens=110000)
        assert usage.status == "critical"


class TestContextUsageSerialization:
    """Tests for context usage serialization in API responses."""
    
    def test_context_usage_json_serializable(self):
        import json
        
        usage = ContextUsage.create(
            current_tokens=50000,
            max_tokens=128000,
            message_count=5,
        )
        
        # Should serialize without error
        json_str = json.dumps(usage.as_dict())
        parsed = json.loads(json_str)
        
        assert parsed["current_tokens"] == 50000
        assert parsed["status"] == "ok"
    
    def test_context_usage_in_response_structure(self):
        """Test that context_usage fits expected API response structure."""
        usage = ContextUsage.create(
            current_tokens=75000,
            max_tokens=128000,
            message_count=10,
        )
        
        # Simulate full API response
        response = {
            "response": {"role": "assistant", "content": "Hello"},
            "token_usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
            "session_token_usage": {"session_total_tokens": 75000},
            "context_usage": usage.as_dict(),
        }
        
        import json
        json_response = json.dumps(response)
        parsed = json.loads(json_response)
        
        assert "context_usage" in parsed
        assert parsed["context_usage"]["percentage_used"] == pytest.approx(58.6, rel=0.1)
        assert parsed["context_usage"]["status"] == "ok"
