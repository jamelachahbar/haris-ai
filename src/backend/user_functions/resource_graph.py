# user_functions/resource_graph.py

import json
import os
from typing import List, Optional
from azure.mgmt.resourcegraph.models import QueryRequest
from dotenv import load_dotenv
from utils.file_generator import generate_downloadable_file, get_download_url
from utils.azure_clients import get_resource_graph_client

# Load environment variables from .env
load_dotenv()

# ---------- Subscription Helpers ----------

def get_env_subscriptions() -> List[str]:
    """Load subscriptions from .env file (comma-separated)."""
    raw = os.getenv("SUBSCRIPTIONS", "")
    return [s.strip() for s in raw.split(",") if s.strip()]

def load_subscriptions_from_file(path: str = "subscriptions.txt") -> List[str]:
    """Load subscriptions from a local file, one per line."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [line.strip() for line in f if line.strip()]
    except FileNotFoundError:
        return []

def get_all_subscriptions() -> List[str]:
    """Get all enabled subscriptions using Azure SDK with managed identity."""
    try:
        from azure.mgmt.subscription import SubscriptionClient
        from utils.cached_clients import get_azure_credential
        
        credential = get_azure_credential()
        subscription_client = SubscriptionClient(credential)
        
        subscriptions = []
        for sub in subscription_client.subscriptions.list():
            if sub.state == "Enabled":
                subscriptions.append(sub.subscription_id)
        
        print(f"✅ Discovered {len(subscriptions)} enabled subscriptions using Azure SDK")
        return subscriptions
    except Exception as e:
        print(f"⚠️ Failed to list subscriptions via Azure SDK: {e}")
        # Fallback to environment variable from deployment
        azure_sub_id = os.getenv("AZURE_SUBSCRIPTION_ID")
        if azure_sub_id:
            print(f"✅ Using AZURE_SUBSCRIPTION_ID from environment: {azure_sub_id}")
            return [azure_sub_id]
        return []

def get_subscriptions(prefer_file: bool = True) -> List[str]:
    """Main selector: file > .env > CLI"""
    if prefer_file:
        subs_from_file = load_subscriptions_from_file()
        if subs_from_file:
            return subs_from_file

    subs_from_env = get_env_subscriptions()
    if subs_from_env:
        return subs_from_env

    return get_all_subscriptions()

# ---------- Query Function ----------

def query_resource_graph(query: str, subscriptions: Optional[List[str]] = None, generate_file: bool = False, file_format: str = "csv") -> str:
    """
    Run a Kusto query on Azure Resource Graph to explore resources like VMs, storage, disks, or network interfaces.
    Use this when the user is asking about Azure resources and infrastructure metadata.

    Args:
        query (str): The Kusto query string to execute.
        subscriptions (List[str], optional): Subscription IDs to target.
        generate_file (bool): Whether to generate a downloadable file with all results.
        file_format (str): Format for the downloadable file ("csv" or "json").    Returns:
        str: A JSON string with a 'summary', 'preview' of the results, and optionally a 'download_url'.
    """

    try:
        if not subscriptions:
            subscriptions = get_subscriptions()
        
        if not subscriptions:
            raise ValueError("❌ No subscriptions found. Please ensure the managed identity has 'Reader' role on subscriptions or set SUBSCRIPTIONS in environment variables.")
        
        print("\n🔎 Azure Resource Graph Query:")
        print(f"Query: {query}")
        print(f"Subscriptions: {subscriptions}\n")

        # Use cached Resource Graph client - no more authentication on every call!
        client = get_resource_graph_client()

        request = QueryRequest(query=query, subscriptions=subscriptions)
        result = client.resources(request)

        # Convert data to a list before calculating length to avoid "__len__" error
        if hasattr(result, 'data') and result.data is not None:
            if isinstance(result.data, list):
                data_list = result.data
            else:
                # If not a list, wrap the data in a list
                data_list = [result.data]
        else:
            data_list = []
        
        # Ensure data_list contains dictionaries for type safety
        converted_data = []
        for item in data_list:
            if isinstance(item, dict):
                converted_data.append(item)
            elif hasattr(item, '__dict__'):
                converted_data.append(vars(item))
            else:
                converted_data.append(item)
        data_list = converted_data
        
        total = len(data_list)
        summary = f"✅ Query executed successfully. Found {total} resources."
        preview = data_list[:25] if data_list else []

        print(f"Result count: {total}")
        if preview:
            print("Preview of first result(s):")
            for i, row in enumerate(preview[:10]):
                print(f"[{i+1}] {json.dumps(row, indent=2)[:500]}")
            if total > 10:
                print(f"... (showing 10 of {total} results)")
        else:
            print("No results returned.")

        # Prepare response
        response_data = {
            "summary": summary
        }
        if not generate_file:
            response_data["preview"] = preview

        # Generate downloadable file if requested
        if generate_file and data_list:
            try:
                filename = generate_downloadable_file(data_list, file_format, "azure_resources")
                download_url = get_download_url(filename)
                response_data["download_url"] = download_url
                response_data["filename"] = filename
                response_data["total_records"] = total
                print(f"✅ Generated downloadable {file_format.upper()} file: {filename}")
            except Exception as file_error:
                print(f"⚠️ Failed to generate downloadable file: {file_error}")
                response_data["file_error"] = "Download file generation failed."

        return json.dumps(response_data)

    except Exception as e:
        print(f"❌ Error running Resource Graph query: {e}")
        return json.dumps({"error": str(e)})
