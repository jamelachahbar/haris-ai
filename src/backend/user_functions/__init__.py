# user_functions/__init__.py

from typing import Set, Callable
# from user_functions.vector_search import run_vector_search
# from user_functions.search_kql_docs import search_kql_docs_vector_only

# Import functions with graceful error handling for missing dependencies
user_functions: Set[Callable] = set()

try:
    from user_functions.query_adx_strict import query_adx_database
    user_functions.add(query_adx_database)
except ImportError as e:
    print(f"Warning: Could not import query_adx_database: {e}")

try:
    from .azure_cost_management import get_azure_cost_management_data
    user_functions.add(get_azure_cost_management_data)
except ImportError as e:
    print(f"Warning: Could not import get_azure_cost_management_data: {e}")

# Always try to import anomaly detection since it should work without azure dependencies
try:
    from .anomaly_detection import analyze_multivariate_anomalies
    user_functions.add(analyze_multivariate_anomalies)
except ImportError as e:
    print(f"Warning: Could not import analyze_multivariate_anomalies: {e}")

try:
    from .session_search_tool import session_search, session_scroll, session_recent
    user_functions.add(session_search)
    user_functions.add(session_scroll)
    user_functions.add(session_recent)
except ImportError as e:
    print(f"Warning: Could not import session history tools: {e}")

# FOCUS cost analysis — agent-callable tools over ingested cost & usage data
# (the offline/snapshot upload path). Lets Haris analyze an uploaded FOCUS
# export ("summarize my cost data", "which service costs most") from chat.
try:
    from .cost_analysis_tool import (
        list_cost_datasets,
        summarize_cost_dataset,
        query_cost_items,
        analyze_cost_kpis,
        analyze_live_cost_kpis,
    )
    user_functions.add(list_cost_datasets)
    user_functions.add(summarize_cost_dataset)
    user_functions.add(query_cost_items)
    user_functions.add(analyze_cost_kpis)
    user_functions.add(analyze_live_cost_kpis)
except ImportError as e:
    print(f"Warning: Could not import cost analysis tools: {e}")
