"""Build the A2A Agent Card that describes Haris to other agents."""

import os

from core.version import VERSION
from a2a.compat.v0_3.types import (
    AgentCapabilities,
    AgentCard,
    AgentProvider,
    AgentSkill,
)


def build_agent_card() -> AgentCard:
    """Construct the Haris Agent Card.

    The ``url`` field uses ``A2A_PUBLIC_URL`` when set, then ``BACKEND_URL``,
    and defaults to localhost.
    """
    base_url = os.getenv(
        "A2A_PUBLIC_URL",
        os.getenv("BACKEND_URL", "http://localhost:8000"),
    )

    return AgentCard(
        name="Haris",
        description=(
            "Azure FinOps AI Assistant — provides intelligent cost management, "
            "optimization recommendations, anomaly detection, resource graph "
            "queries, and KQL analytics across Azure subscriptions."
        ),
        url=base_url,
        version=VERSION,
        protocol_version="0.3.0",
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=False,
            state_transition_history=True,
        ),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain", "text/markdown"],
        provider=AgentProvider(
            organization="Haris Team",
            url=base_url,
        ),
        skills=[
            AgentSkill(
                id="cost-analysis",
                name="Azure Cost Analysis",
                description=(
                    "Query and analyze Azure costs using Cost Management APIs. "
                    "Break down spending by subscription, resource group, service, "
                    "and time period."
                ),
                tags=["azure", "cost", "finops", "billing"],
                examples=[
                    "What was my Azure spend last month?",
                    "Show cost breakdown by resource group",
                    "Compare costs for the last 3 months",
                ],
            ),
            AgentSkill(
                id="anomaly-detection",
                name="Cost Anomaly Detection",
                description=(
                    "Detect anomalies in Azure cost time-series data using "
                    "statistical and ML-based methods (univariate and multivariate)."
                ),
                tags=["azure", "anomaly", "cost", "ml"],
                examples=[
                    "Are there any cost anomalies in my subscription?",
                    "Detect spending spikes in the last 30 days",
                ],
            ),
            AgentSkill(
                id="resource-graph",
                name="Azure Resource Graph",
                description=(
                    "Query Azure Resource Graph to inventory and analyze "
                    "resources across subscriptions using KQL."
                ),
                tags=["azure", "resource-graph", "kql", "inventory"],
                examples=[
                    "List all VMs in my subscription",
                    "Find unattached disks",
                    "Show resources by region",
                ],
            ),
            AgentSkill(
                id="optimization",
                name="Cost Optimization",
                description=(
                    "Provide actionable optimization recommendations including "
                    "right-sizing, reservation opportunities, and waste elimination."
                ),
                tags=["azure", "optimization", "finops", "savings"],
                examples=[
                    "How can I reduce my Azure costs?",
                    "Show right-sizing recommendations",
                    "Find idle resources",
                ],
            ),
            AgentSkill(
                id="kql-analytics",
                name="KQL Analytics",
                description=(
                    "Query Azure Data Explorer using KQL for deep analytics "
                    "on cost, usage, and operational data."
                ),
                tags=["azure", "kql", "adx", "analytics"],
                examples=[
                    "Query ADX for cost trends",
                    "Run a KQL query against my data",
                ],
            ),
        ],
    )
