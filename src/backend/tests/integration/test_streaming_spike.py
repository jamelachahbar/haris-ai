"""
Quick spike test to validate Azure AI SDK streaming works.
Run this to confirm streaming is viable before full implementation.

Skipped at module load: this script targets the legacy Azure AI Agents
`create_agent` API which is not available in the pinned azure-ai-projects
build. The current backend uses the agent-framework `AzureAIClient` path
(create_version + conversations + responses) and this spike must be
rewritten before being re-enabled.

Usage:
    python test_streaming_spike.py
"""
import pytest

pytest.skip(
    "Legacy Azure AI Agents create_agent API is not supported by the pinned SDK; "
    "this script targets a removed agent surface and is disabled until rewritten "
    "against the agent-framework AzureAIClient.",
    allow_module_level=True,
)
import os
import sys
import time

# Add backend to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import config
from azure.identity import DefaultAzureCredential
from azure.ai.projects import AIProjectClient
from azure.ai.agents.models import AgentEventHandler, MessageDeltaChunk, ThreadRun, RunStatus


class TestStreamHandler(AgentEventHandler):
    """Simple handler to test streaming works."""
    
    def __init__(self):
        super().__init__()
        self.tokens = []
        self.first_token_time = None
        self.start_time = None
        self.tool_calls_detected = False
        self.completed = False
        self.error = None
    
    def on_message_delta(self, delta: MessageDeltaChunk) -> None:
        """Called for each token."""
        if self.first_token_time is None:
            self.first_token_time = time.time()
            ttft = self.first_token_time - self.start_time
            print(f"\n⚡ First token at {ttft:.2f}s")
        
        text = ""
        if hasattr(delta, 'text') and delta.text:
            text = delta.text
        elif hasattr(delta, 'delta') and delta.delta:
            if hasattr(delta.delta, 'content') and delta.delta.content:
                for part in delta.delta.content:
                    if hasattr(part, 'text') and part.text:
                        if hasattr(part.text, 'value'):
                            text += part.text.value
                        else:
                            text += str(part.text)
        
        if text:
            self.tokens.append(text)
            print(text, end='', flush=True)
    
    def on_thread_run(self, run: ThreadRun) -> None:
        """Called when run status changes."""
        print(f"\n📊 Run status: {run.status}")
        self._current_run = run  # Store for tool call handling
        
        if run.status == RunStatus.REQUIRES_ACTION:
            self.tool_calls_detected = True
            print("🔧 Tool call detected!")
            if hasattr(run, 'required_action') and run.required_action:
                if hasattr(run.required_action, 'submit_tool_outputs'):
                    tool_calls = run.required_action.submit_tool_outputs.tool_calls
                    for tc in tool_calls:
                        print(f"   Tool: {tc.function.name}")
    
    def on_done(self) -> None:
        """Called when stream completes."""
        self.completed = True
        total_time = time.time() - self.start_time
        print(f"\n\n✅ Stream complete!")
        print(f"   Total tokens: {len(self.tokens)}")
        print(f"   Total time: {total_time:.2f}s")
        if self.first_token_time:
            ttft = self.first_token_time - self.start_time
            print(f"   TTFT: {ttft:.2f}s")
    
    def on_error(self, data: str) -> None:
        """Called on error."""
        self.error = data
        print(f"\n❌ Error: {data}")


def test_simple_streaming():
    """Test streaming with a simple question (no tools)."""
    print("\n" + "="*60)
    print("TEST 1: Simple Streaming (No Tools)")
    print("="*60)
    
    # Create client
    credential = DefaultAzureCredential()
    client = AIProjectClient(
        endpoint=config.PROJECT_ENDPOINT,
        credential=credential
    )
    
    # Create a simple agent (no tools)
    model_name = config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME or "gpt-4o-mini"
    
    print(f"Creating agent with model: {model_name}")
    agent = client.agents._create_agent(
        model=model_name,
        name="StreamTest-Simple",
        instructions="You are a helpful assistant. Keep responses brief.",
        temperature=0.2
    )
    print(f"✅ Agent created: {agent.id[:16]}...")
    
    # Create thread
    thread = client.agents.threads.create()
    print(f"✅ Thread created: {thread.id[:16]}...")
    
    # Add message
    client.agents.messages.create(
        thread_id=thread.id,
        role="user",
        content="Say hello and count to 5 slowly."
    )
    print(f"✅ Message created")
    
    # Create handler
    handler = TestStreamHandler()
    handler.start_time = time.time()
    
    # Stream!
    print("\n🚀 Starting stream...")
    try:
        with client.agents.runs.stream(
            thread_id=thread.id,
            agent_id=agent.id,
            event_handler=handler
        ) as stream:
            stream.until_done()
        
        success = handler.completed and not handler.error
        print(f"\n{'✅ TEST PASSED' if success else '❌ TEST FAILED'}")
        
    except Exception as e:
        print(f"\n❌ Stream failed: {e}")
        success = False
    
    # Cleanup
    client.agents.delete_agent(agent.id)
    print("🧹 Agent deleted")
    
    return success


def test_streaming_with_tool():
    """Test streaming with a tool call."""
    print("\n" + "="*60)
    print("TEST 2: Streaming With Tool Call")
    print("="*60)
    
    from azure.ai.agents.models import FunctionTool
    
    # Create client
    credential = DefaultAzureCredential()
    client = AIProjectClient(
        endpoint=config.PROJECT_ENDPOINT,
        credential=credential
    )
    
    # Define a simple test tool
    def get_current_time() -> str:
        """Get the current time."""
        import datetime
        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    tool = FunctionTool(functions=[get_current_time])
    
    # Create agent with tool
    model_name = config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME or "gpt-4o-mini"
    
    print(f"Creating agent with model: {model_name}")
    agent = client.agents._create_agent(
        model=model_name,
        name="StreamTest-WithTool",
        instructions="You are a helpful assistant. Use the get_current_time tool when asked about time.",
        tools=tool.definitions,
        temperature=0.2
    )
    print(f"✅ Agent created: {agent.id[:16]}...")
    
    # Create thread
    thread = client.agents.threads.create()
    print(f"✅ Thread created: {thread.id[:16]}...")
    
    # Add message that triggers tool
    client.agents.messages.create(
        thread_id=thread.id,
        role="user",
        content="What time is it right now?"
    )
    print(f"✅ Message created")
    
    # Create handler
    handler = TestStreamHandler()
    handler.start_time = time.time()
    
    # Stream!
    print("\n🚀 Starting stream...")
    try:
        with client.agents.runs.stream(
            thread_id=thread.id,
            agent_id=agent.id,
            event_handler=handler
        ) as stream:
            stream.until_done()
        
        # Check if we detected tool call
        if handler.tool_calls_detected:
            print("\n🔧 Tool call was detected during streaming!")
            print("   This means we need to implement submit_tool_outputs_stream()")
            
            # Execute the tool and submit output
            run = handler._current_run if hasattr(handler, '_current_run') else None
            if run and hasattr(run, 'required_action') and run.required_action:
                tool_calls = run.required_action.submit_tool_outputs.tool_calls
                tool_outputs = []
                for tc in tool_calls:
                    if tc.function.name == "get_current_time":
                        result = get_current_time()
                        tool_outputs.append({
                            "tool_call_id": tc.id,
                            "output": result
                        })
                        print(f"   Executed tool: {result}")
                
                # Submit and continue stream
                handler2 = TestStreamHandler()
                handler2.start_time = handler.start_time
                
                print("\n🔄 Submitting tool outputs and resuming stream...")
                
                # Create proper tool output objects
                from azure.ai.agents.models import ToolOutput
                structured_outputs = [
                    ToolOutput(tool_call_id=to["tool_call_id"], output=to["output"])
                    for to in tool_outputs
                ]
                
                # Submit and continue - use non-streaming first to validate it works
                # Then poll for result
                run_result = client.agents.runs.submit_tool_outputs(
                    thread_id=thread.id,
                    run_id=run.id,
                    tool_outputs=structured_outputs
                )
                print(f"   submit_tool_outputs returned run status: {run_result.status}")
                
                # Wait for completion
                import time as t
                while run_result.status not in ["completed", "failed", "cancelled", "expired"]:
                    t.sleep(0.5)
                    run_result = client.agents.runs.get(thread_id=thread.id, run_id=run.id)
                    print(f"   Run status: {run_result.status}")
                
                # Get the final messages
                if run_result.status == "completed":
                    messages = client.agents.messages.list(thread_id=thread.id)
                    for msg in messages:
                        if msg.role == "assistant":
                            for content in msg.content:
                                if hasattr(content, 'text'):
                                    print(f"\n📩 Assistant response: {content.text.value}")
                                    success = True
                                    break
                else:
                    success = False
            else:
                print("   Warning: Could not find run object for tool submission")
                success = False
        else:
            success = handler.completed and not handler.error
        
        print(f"\n{'✅ TEST PASSED' if success else '❌ TEST FAILED'}")
        
    except Exception as e:
        print(f"\n❌ Stream failed: {e}")
        import traceback
        traceback.print_exc()
        success = False
    
    # Cleanup
    client.agents.delete_agent(agent.id)
    print("🧹 Agent deleted")
    
    return success


def main():
    print("\n" + "="*60)
    print("🧪 STREAMING SPIKE TEST")
    print("="*60)
    print(f"Endpoint: {config.PROJECT_ENDPOINT[:50]}...")
    print(f"Model: {config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME}")
    
    results = {}
    
    # Test 1: Simple streaming
    results['simple'] = test_simple_streaming()
    
    # Test 2: Streaming with tool
    results['with_tool'] = test_streaming_with_tool()
    
    # Summary
    print("\n" + "="*60)
    print("📊 SUMMARY")
    print("="*60)
    for test, passed in results.items():
        status = "✅ PASS" if passed else "❌ FAIL"
        print(f"  {test}: {status}")
    
    all_passed = all(results.values())
    print(f"\n{'✅ All tests passed! Streaming is viable.' if all_passed else '❌ Some tests failed.'}")
    
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
