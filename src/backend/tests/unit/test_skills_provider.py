"""
Unit tests for the skills_catalog structure and SkillsProvider integration.

Tests:
- skills_catalog directory structure and SKILL.md validity
- SkillsProvider discovers all 4 skills
- Each skill has non-empty description and content
- Skills instructions injection contains all skill names
- REST endpoint imports correctly
"""

import re
import sys
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Ensure backend is on sys.path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from agent_framework import SkillsProvider

# Path to the skills_catalog directory relative to this file
BACKEND_DIR = Path(__file__).parent.parent.parent  # src/backend/
SKILLS_CATALOG = BACKEND_DIR / "skills_catalog"

EXPECTED_SKILLS = [
    "azure-cost-optimization",
    "anomaly-detection",
    "kql-authoring",
    "resource-optimization",
    "vm-rightsizing-skaelvox",
    "azure-waste-patterns",
    "aro-optimization",
    "pareto-analysis",
    "azure-waste-compute",
    "azure-waste-data",
    "azure-waste-network",
    "finops-kpis",
]


class TestSkillsCatalogStructure:
    """Verify the skills_catalog directory structure and SKILL.md format."""

    def test_skills_catalog_exists(self):
        """skills_catalog directory must exist."""
        assert SKILLS_CATALOG.exists(), f"skills_catalog not found at {SKILLS_CATALOG}"
        assert SKILLS_CATALOG.is_dir()

    def test_expected_skill_directories_exist(self):
        """All 8 expected skill subdirectories must exist."""
        for skill_name in EXPECTED_SKILLS:
            skill_dir = SKILLS_CATALOG / skill_name
            assert skill_dir.exists(), f"Skill directory missing: {skill_name}"
            assert skill_dir.is_dir()

    def test_each_skill_has_skill_md(self):
        """Each skill directory must have a SKILL.md file."""
        for skill_name in EXPECTED_SKILLS:
            skill_file = SKILLS_CATALOG / skill_name / "SKILL.md"
            assert skill_file.exists(), f"SKILL.md missing for: {skill_name}"

    def test_skill_md_has_valid_yaml_frontmatter(self):
        """Each SKILL.md must have --- delimited YAML frontmatter with required fields."""
        required_fields = ["name", "description", "version", "category"]
        for skill_name in EXPECTED_SKILLS:
            skill_file = SKILLS_CATALOG / skill_name / "SKILL.md"
            content = skill_file.read_text(encoding="utf-8")
            assert content.startswith("---"), f"{skill_name}/SKILL.md missing frontmatter ---"
            match = re.match(r"^---\n(.*?)\n---", content, re.DOTALL)
            assert match, f"{skill_name}/SKILL.md has malformed frontmatter"
            frontmatter = match.group(1)
            for field in required_fields:
                assert field in frontmatter, (
                    f"{skill_name}/SKILL.md missing frontmatter field: {field}"
                )

    def test_skill_bodies_are_non_empty(self):
        """Each SKILL.md must have a non-empty body after frontmatter (≥ 100 words)."""
        for skill_name in EXPECTED_SKILLS:
            skill_file = SKILLS_CATALOG / skill_name / "SKILL.md"
            content = skill_file.read_text(encoding="utf-8")
            body = re.sub(r"^---\n.*?\n---\n", "", content, flags=re.DOTALL).strip()
            word_count = len(body.split())
            assert word_count >= 100, (
                f"{skill_name} body too short: {word_count} words (need ≥ 100)"
            )

    def test_skills_reference_haris_tools(self):
        """At least 3 skills must reference a Haris tool function name."""
        haris_tools = [
            "query_adx_database",
            "query_costs",
            "query_cost_data_specialized",
            "query_resource_graph",
            "robust_analyze_timeseries_anomalies",
            "analyze_multivariate_anomalies",
        ]
        skills_with_tools = []
        for skill_name in EXPECTED_SKILLS:
            skill_file = SKILLS_CATALOG / skill_name / "SKILL.md"
            content = skill_file.read_text(encoding="utf-8")
            if any(tool in content for tool in haris_tools):
                skills_with_tools.append(skill_name)
        assert len(skills_with_tools) >= 3, (
            f"Only {len(skills_with_tools)} skills reference Haris tools (need ≥ 3): "
            f"{skills_with_tools}"
        )


class TestSkillsProviderDiscovery:
    """Verify SkillsProvider correctly discovers and loads skills from catalog."""

    @pytest.fixture(scope="class")
    def provider(self):
        """Create a SkillsProvider for the actual skills_catalog."""
        from services.skill_catalog import packaged_skills

        return SkillsProvider(skills=packaged_skills())

    def test_provider_discovers_all_skills(self, provider):
        """SkillsProvider must discover at least the expected skills."""
        skills = provider._skills
        count = len(skills)
        assert count >= len(EXPECTED_SKILLS), (
            f"Expected ≥ {len(EXPECTED_SKILLS)} skills, got {count}: "
            f"{list(skills.keys()) if hasattr(skills, 'keys') else skills}"
        )

    def test_provider_discovers_expected_skill_names(self, provider):
        """All expected skill names must be present."""
        skills = provider._skills
        skill_names = (
            list(skills.keys()) if hasattr(skills, "keys") else [s.name for s in skills]
        )
        for expected in EXPECTED_SKILLS:
            assert expected in skill_names, f"Skill not discovered: {expected}"

    def test_instructions_contains_all_skill_names(self, provider):
        """The injected instructions must contain all 8 skill names."""
        instructions = provider._instructions
        assert instructions, "SkillsProvider._instructions is empty"
        for skill_name in EXPECTED_SKILLS:
            assert skill_name in instructions, (
                f"Skill name '{skill_name}' not found in injected instructions"
            )

    def test_instructions_contains_available_skills_block(self, provider):
        """Instructions must contain the <available_skills> XML block."""
        assert "<available_skills>" in provider._instructions

    def test_advertised_query_skills_do_not_capture_routine_cost_questions(self, provider):
        kql = provider._skills["kql-authoring"]
        pareto = provider._skills["pareto-analysis"]
        assert "Not for routine" in kql.description
        assert "cost by service" not in kql.description
        assert "trend query" not in kql.description
        assert "Not for routine" in pareto.description
        assert "which services cost the most" not in pareto.description
        for skill in (kql, pareto):
            assert "query_costs" in skill.content
            assert "human rejection" in skill.content

    def test_kql_reference_tool_description_is_not_a_routine_cost_trigger(self):
        from user_functions.kql_reference import get_kql_reference

        description = get_kql_reference.__doc__
        assert "Not needed for routine cost totals" in description
        assert "User asks about monthly costs" not in description

    def test_runtime_provider_does_not_inject_framework_load_first_policy(self, monkeypatch):
        from services import skill_catalog
        from services.harness import prompts

        monkeypatch.setattr(skill_catalog, "_snapshots", {})
        provider = prompts.get_skills_provider()
        instructions = provider._instructions
        assert "<available_skills>" in instructions
        assert "Skill-loading gate:" in instructions
        assert "Keyword overlap with a description is not a reason" in instructions
        assert "follow these steps in exact order" not in instructions
        assert "do not prefetch every referenced resource" in instructions
        assert "widget-design" in instructions
        assert "remote ARM MCP cost query first" in instructions
        assert "No local cost-API query fallback" in instructions

    def test_catalog_does_not_advertise_retired_local_cost_query_tools(self, provider):
        for name, skill in provider._skills.items():
            assert "query_cost_data_specialized" not in skill.content, name
            assert "get_azure_cost_management_data" not in skill.content, name

    def test_adx_tool_description_preserves_approval_and_optional_routing(self):
        from user_functions.query_adx_strict import query_adx_database

        assert query_adx_database.approval_mode == "always_require"
        assert "Optional advanced" in query_adx_database.description
        assert "Use query_costs directly" in query_adx_database.description

    @pytest.mark.parametrize("name", [
        "azure-cost-optimization", "anomaly-detection", "forecasting-budgets",
        "azure-mcp-toolkit", "aro-optimization",
    ])
    def test_investigation_skills_advertise_non_triggers(self, provider, name):
        skill = provider._skills[name]
        assert "Not for routine" in skill.description or "Not for a routine" in skill.description

    @pytest.mark.parametrize("name", ["azure-cost-optimization", "anomaly-detection", "aro-optimization"])
    def test_cost_recipes_do_not_reintroduce_adx_first(self, provider, name):
        content = provider._skills[name].content
        assert "query_costs" in content or "query_cost_data_specialized" in content
        assert "ADX-first" not in content
        assert "Try ADX first" not in content
        assert "human rejection" in content
        if name == "anomaly-detection":
            assert "ARM MCP" in content and "query_costs" in content
            assert "adx_output=arm_result" in content
            assert "get_kql_reference" not in content
            assert 'method="ensemble"` is required' not in content

    def test_anomaly_skill_retains_required_workflow_and_is_bounded(self, provider):
        skill = provider._skills["anomaly-detection"]
        content = skill.content
        for required in (
            "robust_analyze_timeseries_anomalies",
            "generate_chart=True",
            "rank_anomaly_drivers",
            "correlate_changes_with_anomalies",
            "query_costs",
        ):
            assert required in content
        assert len(content.split()) <= 650

    def test_cost_optimization_skill_retains_required_workflow_and_is_bounded(self, provider):
        skill = provider._skills["azure-cost-optimization"]
        content = skill.content
        for required in (
            "query_costs",
            "query_resource_graph",
            "skaelvox_vm_*",
            "include_amortized=True",
            "three evidence layers",
        ):
            assert required in content
        assert len(content.split()) <= 600

    def test_widget_skill_retains_render_contract_and_is_bounded(self, provider):
        skill = provider._skills["widget-design"]
        content = skill.content
        for required in (
            "render_widget",
            "Sandboxed",
            "haris:theme",
            "60,000 characters",
            "Accessibility",
            "--haris-chart-1",
            "--color-background-secondary",
            "no inner scrollbars",
        ):
            assert required in content
        assert len(content.split()) <= 700

    def test_provider_has_load_skill_tool(self, provider):
        """SkillsProvider must provide a load_skill tool."""
        tools = provider._tools
        tool_names = [t.name if hasattr(t, "name") else str(t) for t in tools]
        assert "load_skill" in tool_names, (
            f"load_skill tool not found. Tools: {tool_names}"
        )

    def test_provider_has_read_skill_resource_tool(self, provider):
        """SkillsProvider must provide a read_skill_resource tool."""
        tools = provider._tools
        tool_names = [t.name if hasattr(t, "name") else str(t) for t in tools]
        assert "read_skill_resource" in tool_names, (
            f"read_skill_resource tool not found. Tools: {tool_names}"
        )

    def test_aro_optimization_skill_exists(self, provider):
        assert "aro-optimization" in provider._skills, "aro-optimization skill not found"

    def test_aro_optimization_skill_has_content(self, provider):
        skill = provider._skills.get("aro-optimization")
        assert skill is not None
        assert len(skill.content) > 200

    def test_pareto_analysis_skill_exists(self, provider):
        assert "pareto-analysis" in provider._skills, "pareto-analysis skill not found"

    def test_pareto_analysis_skill_has_content(self, provider):
        skill = provider._skills.get("pareto-analysis")
        assert skill is not None
        assert len(skill.content) > 200

    def test_kql_authoring_uses_correct_columns(self, provider):
        """kql-authoring skill must NOT contain wrong legacy column names."""
        skill = provider._skills.get("kql-authoring")
        assert skill is not None
        content = skill.content
        # Must use FOCUS column names
        assert "ChargePeriodStart" in content, "Missing FOCUS column ChargePeriodStart"
        assert "x_ResourceGroupName" in content, "Missing FOCUS column x_ResourceGroupName"
        # Must NOT use old wrong column names
        assert "| `Date`" not in content, "Legacy column 'Date' still present"
        assert "| `ResourceGroup`" not in content, "Legacy column 'ResourceGroup' still present"

    def test_anomaly_detection_has_generate_chart_rule(self, provider):
        skill = provider._skills.get("anomaly-detection")
        assert skill is not None
        assert "generate_chart=True" in skill.content


class TestSkillsRESTRouter:
    """Verify the skills REST router imports correctly."""

    @pytest.fixture(autouse=True)
    def _patch_heavy_imports(self):
        """Mock agent_runner and auth.dependencies to avoid OpenTelemetry init."""
        mock_agent_runner = MagicMock()
        mock_agent_runner.get_skills_provider.return_value = MagicMock(_skills={})
        mock_auth_deps = MagicMock()
        mock_auth_deps.get_current_user = MagicMock(return_value=None)

        with (
            __import__("unittest.mock", fromlist=["patch"]).patch.dict(
                sys.modules,
                {
                    "services.agent_runner": mock_agent_runner,
                    "auth.dependencies": mock_auth_deps,
                },
            )
        ):
            sys.modules.pop("api.skills_routes", None)
            yield

    def test_skills_router_imports(self):
        """The skills router module must import without errors."""
        from api.skills_routes import router
        assert router is not None
        assert router.prefix == "/api/skills"

    def test_skills_router_has_health_route(self):
        """Router must have a /health route."""
        from api.skills_routes import router
        routes = [r.path for r in router.routes]
        assert any("health" in path for path in routes), (
            f"No health route found in: {routes}"
        )

    def test_skills_router_has_list_route(self):
        """Router must have a list skills route (/)."""
        from api.skills_routes import router
        routes = [r.path for r in router.routes]
        assert any(
            path in ("/api/skills/", "/", "") or path.endswith("/")
            for path in routes
        ), f"No list route found in: {routes}"
