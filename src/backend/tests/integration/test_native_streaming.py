"""
Integration tests for native SDK streaming (STREAM-003 & STREAM-004).

Skipped at module load: this suite targets the legacy Azure AI Agents
`create_agent` API which is not available in the pinned azure-ai-projects
build. The current backend uses the agent-framework `AzureAIClient` path
(create_version + conversations + responses) and these tests must be
rewritten before being re-enabled.
"""
import pytest

pytest.skip(
    "Legacy Azure AI Agents create_agent API is not supported by the pinned SDK; "
    "this suite targets a removed agent surface and is disabled until rewritten "
    "against the agent-framework AzureAIClient.",
    allow_module_level=True,
)
import os
import sys
import time
import json
import unittest

# Add backend to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import config


class TestNativeStreamingIntegration(unittest.TestCase):
    """Integration tests for native streaming."""
    
    @classmethod
    def setUpClass(cls):
        """Set up test fixtures."""
        from azure.identity import DefaultAzureCredential
        from azure.ai.projects import AIProjectClient
        from azure.ai.agents.models import FunctionTool
        
        # Create client
        credential = DefaultAzureCredential()
        cls.client = AIProjectClient(
            endpoint=config.PROJECT_ENDPOINT,
            credential=credential
        )
        
        # Create test tool
        def get_test_data() -> str:
            """Get test data for validation."""
            return json.dumps({"status": "ok", "timestamp": time.time()})
        
        cls.test_tool = get_test_data
        cls.tool_defs = FunctionTool(functions={get_test_data}).definitions
        
        # Create agent
        model_name = config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME or "gpt-4o-mini"
        cls.agent = cls.client.agents._create_agent(
            model=model_name,
            name="StreamTest-Native",
            instructions="You are a helpful assistant. Keep responses very brief.",
            tools=cls.tool_defs,
            temperature=0.2
        )
        print(f"✅ Test agent created: {cls.agent.id[:16]}...")
        
    @classmethod
    def tearDownClass(cls):
        """Clean up test fixtures."""
        try:
            cls.client.agents.delete_agent(cls.agent.id)
            print(f"🧹 Test agent deleted")
        except Exception as e:
            print(f"⚠️ Failed to delete agent: {e}")
    
    def test_simple_streaming(self):
        """Test basic streaming without tools."""
        from services.agent_runner import stream_response_native
        
        # Create thread
        thread = self.client.agents.threads.create()
        session_id = f"test-{int(time.time())}"
        
        try:
            # Time the streaming
            start_time = time.time()
            first_token_time = None
            chunks = []
            
            for chunk in stream_response_native(
                user_input="Say hello in exactly 3 words.",
                session_id=session_id,
                project_client=self.client,
                agent_id=self.agent.id,
                thread_id=thread.id,
                all_handlers=[self.test_tool]
            ):
                if first_token_time is None and 'agent' in chunk:
                    first_token_time = time.time()
                chunks.append(chunk)
            
            total_time = time.time() - start_time
            ttft = first_token_time - start_time if first_token_time else None
            
            # Validate results
            self.assertGreater(len(chunks), 0, "Should have received chunks")
            
            # Check DONE marker
            last_chunk = chunks[-1]
            self.assertIn('[DONE]', last_chunk, "Should end with [DONE]")
            
            # Check SSE format
            agent_chunks = [c for c in chunks if 'role' in c and 'agent' in c]
            self.assertGreater(len(agent_chunks), 0, "Should have agent response chunks")
            
            print(f"\n✅ Simple streaming passed:")
            print(f"   Total chunks: {len(chunks)}")
            print(f"   TTFT: {ttft:.2f}s" if ttft else "   TTFT: N/A")
            print(f"   Total time: {total_time:.2f}s")
            
        finally:
            # Thread cleanup happens automatically
            pass
    
    def test_sse_format(self):
        """Test that SSE format is correct for frontend."""
        from services.agent_runner import format_streaming_sse
        
        # Test basic format
        sse = format_streaming_sse("Hello world")
        self.assertTrue(sse.startswith("data: "))
        self.assertTrue(sse.endswith("\n\n"))
        
        # Parse the JSON
        data = json.loads(sse.replace("data: ", "").strip())
        self.assertEqual(data['role'], 'agent')
        self.assertEqual(data['agent'], 'Haris')
        self.assertEqual(data['content'], 'Hello world')
        
        # Test system role
        sse_system = format_streaming_sse("Tool executing...", role="system")
        data_system = json.loads(sse_system.replace("data: ", "").strip())
        self.assertEqual(data_system['role'], 'system')
        
        print("\n✅ SSE format test passed")
    
    def test_token_batcher(self):
        """Test token batching logic."""
        from services.agent_runner import TokenBatcher
        
        batcher = TokenBatcher(batch_size=50, batch_timeout=10.0)
        
        # Test sentence boundary detection
        batcher.add_token("Hello world. ")
        content = batcher.get_if_ready()
        self.assertEqual(content, "Hello world. ", "Should flush at sentence boundary")
        
        # Test size limit
        batcher.reset()
        long_text = "a" * 60  # Exceeds batch_size
        batcher.add_token(long_text)
        content = batcher.get_if_ready()
        self.assertIsNotNone(content, "Should flush when exceeding size")
        self.assertLessEqual(len(content), 60, "Should respect size limit")
        
        # Test flush
        batcher.reset()
        batcher.add_token("partial content")
        content = batcher.flush()
        self.assertEqual(content, "partial content")
        self.assertTrue(batcher.is_empty)
        
        print("\n✅ Token batcher test passed")
    
    def test_feature_flag(self):
        """Test that STREAMING_ENABLED config exists."""
        self.assertTrue(hasattr(config, 'STREAMING_ENABLED'))
        print(f"\n✅ STREAMING_ENABLED = {config.STREAMING_ENABLED}")


class TestSSEAgentEventHandler(unittest.TestCase):
    """Unit tests for SSEAgentEventHandler."""
    
    def test_token_accumulation(self):
        """Test that tokens are accumulated correctly."""
        from services.agent_runner import SSEAgentEventHandler
        from unittest.mock import MagicMock
        
        handler = SSEAgentEventHandler()
        
        # Create mock delta
        delta = MagicMock()
        delta.text = "Hello"
        delta.delta = None
        
        handler.on_message_delta(delta)
        
        self.assertEqual(len(handler.events), 1)
        self.assertEqual(handler.events[0]['type'], 'delta')
        self.assertEqual(handler.events[0]['text'], 'Hello')
        self.assertIsNotNone(handler.first_token_time)
        
        print("\n✅ Token accumulation test passed")
    
    def test_completion_handling(self):
        """Test stream completion handling."""
        from services.agent_runner import SSEAgentEventHandler
        
        handler = SSEAgentEventHandler()
        
        # Simulate buffer content
        handler._buffer = "remaining text"
        
        handler.on_done()
        
        self.assertTrue(handler.is_complete)
        self.assertEqual(handler._buffer, "")  # Buffer should be flushed
        
        # Check flush event was added
        flush_events = [e for e in handler.events if e['type'] == 'flush']
        self.assertEqual(len(flush_events), 1)
        self.assertEqual(flush_events[0]['text'], 'remaining text')
        
        print("\n✅ Completion handling test passed")


def main():
    print("\n" + "="*60)
    print("🧪 NATIVE STREAMING INTEGRATION TESTS")
    print("="*60)
    print(f"Endpoint: {config.PROJECT_ENDPOINT[:50]}...")
    print(f"Model: {config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME}")
    print(f"STREAMING_ENABLED: {config.STREAMING_ENABLED}")
    print()
    
    # Run tests
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    
    # Add test classes
    suite.addTests(loader.loadTestsFromTestCase(TestNativeStreamingIntegration))
    suite.addTests(loader.loadTestsFromTestCase(TestSSEAgentEventHandler))
    
    # Run with verbosity
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    
    # Summary
    print("\n" + "="*60)
    print("📊 SUMMARY")
    print("="*60)
    print(f"  Tests run: {result.testsRun}")
    print(f"  Failures: {len(result.failures)}")
    print(f"  Errors: {len(result.errors)}")
    
    if result.wasSuccessful():
        print("\n✅ All tests passed!")
        return 0
    else:
        print("\n❌ Some tests failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
