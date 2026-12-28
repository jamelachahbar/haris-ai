from __future__ import annotations

import re

from services.actions.models import DependentResource

_RESOURCE_ID = re.compile(
    r"^/subscriptions/([^/]+)(?:/resourceGroups/([^/]+))?(?:/providers/.+)?$",
    re.IGNORECASE,
)


def resource_scope(resource_id: str) -> tuple[str, str | None] | None:
    match = _RESOURCE_ID.fullmatch(resource_id.strip())
    if not match:
        return None
    return match.group(1), match.group(2)


def discover_dependents(resource_id: str) -> list[DependentResource]:
    """Find resources whose indexed properties reference the target resource id."""
    scope = resource_scope(resource_id)
    if not scope:
        raise ValueError("Target resource id is not a valid Azure resource id")
    subscription_id, _ = scope
    from azure.mgmt.resourcegraph.models import QueryRequest, QueryRequestOptions
    from utils.cached_clients import get_resource_graph_client

    escaped_id = resource_id.replace("'", "''").lower()
    request = QueryRequest(
        subscriptions=[subscription_id],
        query=(
            "Resources "
            f"| where tolower(tostring(properties)) contains '{escaped_id}' "
            "| project id, name, type "
            "| take 50"
        ),
        options=QueryRequestOptions(result_format="objectArray", top=50),
    )
    response = get_resource_graph_client().resources(request)
    data = response.data if hasattr(response, "data") else response
    dependents: list[DependentResource] = []
    for item in data or []:
        dependent_id = str(item.get("id", ""))
        if dependent_id.lower() == resource_id.lower():
            continue
        dependents.append(
            DependentResource(
                resource_id=dependent_id,
                name=item.get("name"),
                resource_type=item.get("type"),
            )
        )
    return dependents
