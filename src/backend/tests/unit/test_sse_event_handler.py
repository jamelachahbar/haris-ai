"""
Unit tests for SSEAgentEventHandler (STREAM-001) and TokenBatcher (STREAM-002)

Skipped: SSEAgentEventHandler and TokenBatcher not yet extracted from agent_runner.py (REFACTOR planned).
"""
import pytest
import time
import threading
from unittest.mock import MagicMock, patch

try:
    from services.agent_runner import SSEAgentEventHandler, TokenBatcher, format_streaming_sse
except ImportError:
    pytest.skip("SSEAgentEventHandler/TokenBatcher not yet extracted (REFACTOR planned)", allow_module_level=True)


class TestSSEAgentEventHandler:
    """Test suite for SSEAgentEventHandler class."""
    
    def test_init_creates_empty_state(self):
        """Handler initializes with empty state."""
        handler = SSEAgentEventHandler()
        
        assert handler.events == []
        assert handler.first_token_time is None
        assert handler.is_complete is False
        assert handler.requires_action is False
        assert handler.current_run is None
        assert handler.error is None
    
    def test_on_message_delta_records_first_token_time(self):
        """First token time is recorded on first delta."""
        handler = SSEAgentEventHandler()
        
        # Create mock delta with text attribute
        delta = MagicMock()
        delta.text = "Hello"
        delta.delta = None
        
        before = time.time()
        handler.on_message_delta(delta)
        after = time.time()
        
        assert handler.first_token_time is not None
        assert before <= handler.first_token_time <= after
    
    def test_on_message_delta_captures_text(self):
        """Delta text is captured in events."""
        handler = SSEAgentEventHandler()
        
        delta = MagicMock()
        delta.text = "Hello world"
        delta.delta = None
        
        handler.on_message_delta(delta)
        
        events = handler.events
        assert len(events) == 1
        assert events[0]['type'] == 'delta'
        assert events[0]['text'] == "Hello world"
        assert 'timestamp' in events[0]
    
    def test_on_message_delta_multiple_tokens(self):
        """Multiple deltas accumulate in events."""
        handler = SSEAgentEventHandler()
        
        tokens = ["Hello", " ", "world", "!"]
        for token in tokens:
            delta = MagicMock()
            delta.text = token
            delta.delta = None
            handler.on_message_delta(delta)
        
        events = handler.events
        assert len(events) == 4
        
        # Get all text
        all_text = handler.get_all_text()
        assert all_text == "Hello world!"
    
    def test_on_thread_run_detects_requires_action(self):
        """Requires action status is detected."""
        handler = SSEAgentEventHandler()
        
        # Mock RunStatus enum
        with patch('services.agent_runner.RunStatus') as mock_status:
            mock_status.REQUIRES_ACTION = "requires_action"
            mock_status.COMPLETED = "completed"
            
            run = MagicMock()
            run.id = "run_123"
            run.status = "requires_action"
            
            handler.on_thread_run(run)
            
            assert handler.requires_action is True
            assert handler.current_run == run
            
            events = handler.events
            assert any(e['type'] == 'requires_action' for e in events)
    
    def test_on_thread_run_handles_completed(self):
        """Completed status is handled."""
        handler = SSEAgentEventHandler()
        
        with patch('services.agent_runner.RunStatus') as mock_status:
            mock_status.REQUIRES_ACTION = "requires_action"
            mock_status.COMPLETED = "completed"
            
            run = MagicMock()
            run.id = "run_456"
            run.status = "completed"
            
            handler.on_thread_run(run)
            
            assert handler.requires_action is False
            assert handler.current_run == run
    
    def test_on_done_signals_completion(self):
        """on_done sets stream complete flag."""
        handler = SSEAgentEventHandler()
        
        handler.on_done()
        
        assert handler.is_complete is True
        events = handler.events
        assert events[-1]['type'] == 'done'
    
    def test_on_done_flushes_buffer(self):
        """on_done flushes any remaining buffer."""
        handler = SSEAgentEventHandler()
        
        # Add some tokens
        delta = MagicMock()
        delta.text = "Hello"
        delta.delta = None
        handler.on_message_delta(delta)
        
        # Manually set buffer content (simulating partial batch)
        handler._buffer = " world"
        
        handler.on_done()
        
        events = handler.events
        # Should have: delta, flush, done
        flush_events = [e for e in events if e['type'] == 'flush']
        assert len(flush_events) == 1
        assert flush_events[0]['text'] == " world"
    
    def test_on_error_captures_error(self):
        """Errors are captured."""
        handler = SSEAgentEventHandler()
        
        handler.on_error("Connection lost")
        
        assert handler.error == "Connection lost"
        events = handler.events
        assert any(e['type'] == 'error' and e['error'] == "Connection lost" for e in events)
    
    def test_get_buffered_content_clears_buffer(self):
        """get_buffered_content returns and clears buffer."""
        handler = SSEAgentEventHandler()
        
        # Add token to buffer
        delta = MagicMock()
        delta.text = "Hello"
        delta.delta = None
        handler.on_message_delta(delta)
        
        # Buffer should have content
        content = handler.get_buffered_content()
        assert content == "Hello"
        
        # Buffer should be empty now
        assert handler.get_buffered_content() == ""
    
    def test_reset_clears_all_state(self):
        """reset() clears all handler state."""
        handler = SSEAgentEventHandler()
        
        # Build up some state
        delta = MagicMock()
        delta.text = "Hello"
        delta.delta = None
        handler.on_message_delta(delta)
        handler._error = "some error"
        handler._stream_complete = True
        
        # Reset
        handler.reset()
        
        assert handler.events == []
        assert handler.first_token_time is None
        assert handler.is_complete is False
        assert handler.requires_action is False
        assert handler.error is None
    
    def test_thread_safety(self):
        """Handler is thread-safe for concurrent access."""
        handler = SSEAgentEventHandler()
        
        def add_deltas(start_char):
            for i in range(100):
                delta = MagicMock()
                delta.text = f"{start_char}{i}"
                delta.delta = None
                handler.on_message_delta(delta)
        
        # Run multiple threads adding deltas
        threads = [
            threading.Thread(target=add_deltas, args=("A",)),
            threading.Thread(target=add_deltas, args=("B",)),
            threading.Thread(target=add_deltas, args=("C",)),
        ]
        
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        
        # Should have 300 events without any race conditions
        events = handler.events
        assert len(events) == 300


class TestSSEAgentEventHandlerIntegration:
    """Integration tests for SSEAgentEventHandler with simulated SDK behavior."""
    
    def test_simulated_streaming_session(self):
        """Simulate a full streaming session."""
        handler = SSEAgentEventHandler()
        
        # Simulate stream of tokens
        tokens = ["Hello", ",", " I", " am", " Haris", ".", " How", " can", " I", " help", "?"]
        
        for token in tokens:
            delta = MagicMock()
            delta.text = token
            delta.delta = None
            handler.on_message_delta(delta)
        
        # Simulate stream completion
        handler.on_done()
        
        # Verify
        assert handler.is_complete is True
        assert handler.first_token_time is not None
        
        all_text = handler.get_all_text()
        assert all_text == "Hello, I am Haris. How can I help?"
    
    def test_simulated_tool_call_session(self):
        """Simulate a session with tool calls."""
        handler = SSEAgentEventHandler()
        
        # Simulate initial tokens
        delta = MagicMock()
        delta.text = "Let me check that for you."
        delta.delta = None
        handler.on_message_delta(delta)
        
        # Simulate requires_action
        with patch('services.agent_runner.RunStatus') as mock_status:
            mock_status.REQUIRES_ACTION = "requires_action"
            mock_status.COMPLETED = "completed"
            
            run = MagicMock()
            run.id = "run_tool_test"
            run.status = "requires_action"
            run.required_action = MagicMock()
            run.required_action.submit_tool_outputs = MagicMock()
            run.required_action.submit_tool_outputs.tool_calls = [MagicMock()]
            
            handler.on_thread_run(run)
            
            assert handler.requires_action is True
            assert handler.current_run.id == "run_tool_test"


# ============================================================================
# TokenBatcher Tests (STREAM-002)
# ============================================================================

class TestTokenBatcher:
    """Test suite for TokenBatcher class."""
    
    def test_init_creates_empty_buffer(self):
        """Batcher initializes with empty buffer."""
        batcher = TokenBatcher()
        
        assert batcher.is_empty is True
        assert batcher.buffer_size == 0
    
    def test_add_token_accumulates(self):
        """Tokens accumulate in buffer."""
        batcher = TokenBatcher(batch_size=100)
        
        batcher.add_token("Hello")
        batcher.add_token(" ")
        batcher.add_token("world")
        
        assert batcher.buffer_size == 11
        assert batcher.is_empty is False
    
    def test_flush_returns_all_content(self):
        """Flush returns all buffered content."""
        batcher = TokenBatcher()
        
        batcher.add_token("Hello world")
        content = batcher.flush()
        
        assert content == "Hello world"
        assert batcher.is_empty is True
    
    def test_flush_empty_returns_none(self):
        """Flush on empty buffer returns None."""
        batcher = TokenBatcher()
        
        content = batcher.flush()
        
        assert content is None
    
    def test_get_if_ready_returns_none_when_not_ready(self):
        """get_if_ready returns None when flush conditions not met."""
        batcher = TokenBatcher(batch_size=100, batch_timeout=10.0)
        
        batcher.add_token("Hello")
        content = batcher.get_if_ready()
        
        assert content is None
    
    def test_sentence_boundary_triggers_flush(self):
        """Sentence boundary triggers flush."""
        batcher = TokenBatcher(batch_size=100, batch_timeout=10.0)
        
        batcher.add_token("Hello world. ")
        content = batcher.get_if_ready()
        
        assert content == "Hello world. "
    
    def test_question_mark_triggers_flush(self):
        """Question mark triggers flush."""
        batcher = TokenBatcher(batch_size=100, batch_timeout=10.0)
        
        batcher.add_token("How are you? ")
        content = batcher.get_if_ready()
        
        assert content == "How are you? "
    
    def test_exclamation_triggers_flush(self):
        """Exclamation mark triggers flush."""
        batcher = TokenBatcher(batch_size=100, batch_timeout=10.0)
        
        batcher.add_token("Great news! ")
        content = batcher.get_if_ready()
        
        assert content == "Great news! "
    
    def test_newline_after_period_triggers_flush(self):
        """Period followed by newline triggers flush."""
        batcher = TokenBatcher(batch_size=100, batch_timeout=10.0)
        
        batcher.add_token("End of line.\n")
        content = batcher.get_if_ready()
        
        assert content == "End of line.\n"
    
    def test_batch_size_triggers_flush(self):
        """Exceeding batch size triggers flush."""
        batcher = TokenBatcher(batch_size=20, batch_timeout=10.0)
        
        batcher.add_token("This is a longer sentence that exceeds batch size")
        content = batcher.get_if_ready()
        
        # Should flush - may break at word boundary before 20 chars
        assert content is not None
        assert len(content) > 0
    
    def test_decimal_not_treated_as_sentence_boundary(self):
        """Decimal points in numbers don't trigger flush."""
        batcher = TokenBatcher(batch_size=100, batch_timeout=10.0)
        
        batcher.add_token("The price is $1234.56")
        content = batcher.get_if_ready()
        
        # Should not flush because .56 is a decimal, not sentence end
        assert content is None
    
    def test_code_block_prevents_early_flush(self):
        """Code blocks prevent flushing at sentence boundaries until closed."""
        batcher = TokenBatcher(batch_size=200, batch_timeout=10.0)
        
        # Add code block start
        batcher.add_token("```python\n")
        batcher.add_token("print('hello. world')\n")  # Has period but inside code block
        
        content = batcher.get_if_ready()
        
        # Should not flush mid-code-block even though there's a period
        assert content is None
        
        # Close the code block and add sentence ending
        batcher.add_token("```\n")
        batcher.add_token("Done. ")
        content = batcher.get_if_ready()
        
        # Now it should flush (sentence boundary after code block)
        assert content is not None
    
    def test_timeout_triggers_flush(self):
        """Timeout triggers flush even without sentence boundary."""
        batcher = TokenBatcher(batch_size=100, batch_timeout=0.1)
        
        batcher.add_token("Partial content")
        
        # Wait for timeout
        time.sleep(0.15)
        
        content = batcher.get_if_ready()
        
        assert content == "Partial content"
    
    def test_reset_clears_state(self):
        """Reset clears all state."""
        batcher = TokenBatcher()
        
        batcher.add_token("Some content")
        batcher.add_token("```code")
        batcher.reset()
        
        assert batcher.is_empty is True
        assert batcher.buffer_size == 0
    
    def test_thread_safety(self):
        """Batcher is thread-safe for concurrent access."""
        batcher = TokenBatcher(batch_size=1000, batch_timeout=10.0)
        
        def add_tokens(prefix):
            for i in range(100):
                batcher.add_token(f"{prefix}{i} ")
        
        threads = [
            threading.Thread(target=add_tokens, args=("A",)),
            threading.Thread(target=add_tokens, args=("B",)),
            threading.Thread(target=add_tokens, args=("C",)),
        ]
        
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        
        # Should have accumulated without crashes
        assert batcher.buffer_size > 0
        content = batcher.flush()
        assert content is not None


class TestTokenBatcherIntegration:
    """Integration tests for TokenBatcher with simulated streaming."""
    
    def test_streaming_simulation(self):
        """Simulate streaming tokens through batcher."""
        batcher = TokenBatcher(batch_size=50, batch_timeout=10.0)
        
        # Simulate streaming tokens
        tokens = [
            "Hello", ",", " I", " am", " Haris", ".", " ",
            "I", " can", " help", " with", " Azure", " costs", ".", " ",
            "What", " would", " you", " like", " to", " know", "?"
        ]
        
        batches = []
        for token in tokens:
            batcher.add_token(token)
            if content := batcher.get_if_ready():
                batches.append(content)
        
        # Flush remaining
        if content := batcher.flush():
            batches.append(content)
        
        # Should have multiple batches (sentence boundaries)
        assert len(batches) >= 2
        
        # Combined content should match original
        combined = "".join(batches)
        assert combined == "".join(tokens)
    
    def test_markdown_list_handling(self):
        """Markdown lists are handled correctly."""
        batcher = TokenBatcher(batch_size=100, batch_timeout=10.0)
        
        # Simulate markdown list with sentence ending
        text = "Here are the options:\n- Option 1. "
        batcher.add_token(text)
        
        # Should flush at sentence boundary
        content = batcher.get_if_ready()
        assert content is not None
    
    def test_code_block_with_periods(self):
        """Code blocks with periods don't cause premature flush."""
        batcher = TokenBatcher(batch_size=200, batch_timeout=10.0)
        
        # Add code block with periods
        batcher.add_token("```python\n")
        batcher.add_token("import os.path\n")
        batcher.add_token("result = 1.5 + 2.5\n")
        batcher.add_token("print(result)\n")
        
        # Should not flush yet (inside code block, periods are not sentence endings)
        content = batcher.get_if_ready()
        assert content is None
        
        # Close code block and add sentence ending
        batcher.add_token("```\nDone. ")
        
        # Now should flush
        content = batcher.get_if_ready()
        assert content is not None
        assert "```python" in content


class TestFormatStreamingSSE:
    """Test the format_streaming_sse helper function."""
    
    def test_basic_format(self):
        """Basic SSE formatting."""
        result = format_streaming_sse("Hello world")
        
        assert result.startswith("data: ")
        assert result.endswith("\n\n")
        assert '"content": "Hello world"' in result
        assert '"role": "agent"' in result
        assert '"agent": "Haris"' in result
    
    def test_custom_role(self):
        """Custom role in SSE."""
        result = format_streaming_sse("Test", role="system")
        
        assert '"role": "system"' in result
    
    def test_json_escaping(self):
        """Special characters are JSON escaped."""
        result = format_streaming_sse('Line 1\nLine 2\t"quoted"')
        
        # Should be valid JSON
        import json
        data_part = result[6:-2]  # Strip "data: " and "\n\n"
        parsed = json.loads(data_part)
        
        assert parsed['content'] == 'Line 1\nLine 2\t"quoted"'


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
