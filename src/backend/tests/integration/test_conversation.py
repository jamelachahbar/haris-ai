#!/usr/bin/env python3
"""
Test conversation memory and context summarization locally.
Connects to Azure AI Foundry but runs the API logic locally.
"""

import asyncio
import os
import sys
import time

# Add the backend to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Load environment
from dotenv import load_dotenv
load_dotenv("../../.env")

# Set debug logging
os.environ["LOG_LEVEL"] = "DEBUG"

import logging
logging.basicConfig(level=logging.DEBUG, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

from services.agent_runner import stream_response, session_conversations, session_agents

async def test_conversation():
    """Test multi-turn conversation with same session."""
    
    session_id = f"test-local-{int(time.time())}"
    print(f"\n{'='*60}")
    print(f"Testing conversation with session: {session_id}")
    print(f"{'='*60}\n")
    
    questions = [
        "List all my storage accounts",
        "Find idle resources in my Azure environment",
        "Show me untagged resources",
        "Educate me on Azure cost management best practices based on live docs",
    ]
    
    for i, question in enumerate(questions, 1):
        print(f"\n{'─'*60}")
        print(f"Question {i}: {question}")
        print(f"{'─'*60}")
        
        print(f"Session conversations before: {session_conversations}")
        print(f"Session agents before: {session_agents}")
        
        full_response = ""
        token_info = None
        context_info = None
        
        for chunk in stream_response(question, session_id):
            if chunk.startswith("data: "):
                import json
                try:
                    data = json.loads(chunk[6:])
                    if data.get("role") == "agent":
                        content = data.get("content", "")
                        if not content.startswith("🛠"):  # Skip tool execution messages
                            full_response += content
                    elif data.get("event") == "token_usage":
                        token_info = data.get("session_token_usage", {})
                        context_info = data.get("context_usage", {})
                except json.JSONDecodeError:
                    pass
        
        print(f"\nAgent Response: {full_response[:500]}...")
        print(f"\nSession conversations after: {session_conversations}")
        print(f"Session agents after: {session_agents}")
        
        if token_info:
            print(f"\nSession Token Usage:")
            print(f"  - Input tokens: {token_info.get('session_input_tokens', 0):,}")
            print(f"  - Output tokens: {token_info.get('session_output_tokens', 0):,}")
            print(f"  - Total tokens: {token_info.get('session_total_tokens', 0):,}")
            print(f"  - Exchanges: {token_info.get('session_exchanges', 0)}")
        
        if context_info:
            print(f"\nContext Usage:")
            print(f"  - Current tokens: {context_info.get('current_tokens', 0):,}/{context_info.get('max_tokens', 0):,}")
            print(f"  - Percentage used: {context_info.get('percentage_used', 0):.1f}%")
            print(f"  - Message count: {context_info.get('message_count', 0)}")
            print(f"  - Status: {context_info.get('status', 'unknown')}")
        
        # Small delay between questions
        await asyncio.sleep(2)
    
    print(f"\n{'='*60}")
    print("Test complete!")
    print(f"Final session_conversations: {session_conversations}")
    print(f"Final session_agents: {session_agents}")
    print(f"{'='*60}\n")

if __name__ == "__main__":
    asyncio.run(test_conversation())
