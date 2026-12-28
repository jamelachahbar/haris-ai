import json
import os
import unittest
from unittest.mock import patch

from services.feature_policy import FeatureDisabled, capabilities, feature_enabled, require_feature, switch_enabled


class FeaturePolicyTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_defaults_and_invalid_modes_fail_closed(self):
        self.assertEqual(capabilities("owner", "tenant"), {
            "action_center": False, "weekly_insights": False, "savings_ledger": False, "preflight": False,
        })
        os.environ["ACTION_CENTER_MODE"] = "true"
        self.assertFalse(feature_enabled("action_center", "owner", "tenant"))
        self.assertFalse(feature_enabled("unknown", "owner", "tenant"))
        with self.assertRaises(FeatureDisabled):
            require_feature("action_center", "owner", "tenant")

    def test_modes_are_independent(self):
        os.environ["SAVINGS_LEDGER_MODE"] = "public"
        self.assertTrue(feature_enabled("savings_ledger", "owner", "tenant"))
        self.assertFalse(feature_enabled("action_center", "owner", "tenant"))

    def test_preview_requires_exact_principal_and_tenant_pair(self):
        os.environ["ACTION_CENTER_MODE"] = "preview"
        os.environ["FEATURE_PREVIEW_PRINCIPALS"] = json.dumps([
            {"user_id": "owner", "tenant_id": "tenant"},
            {"user_id": "admin", "tenant_id": None},
        ])
        self.assertTrue(feature_enabled("action_center", "owner", "tenant"))
        self.assertTrue(feature_enabled("action_center", "admin", None))
        self.assertFalse(feature_enabled("action_center", "owner", "other"))
        self.assertFalse(feature_enabled("action_center", "admin", "tenant"))
        self.assertFalse(feature_enabled("action_center", "other", "tenant"))

    def test_preview_tenant_and_malformed_configuration(self):
        os.environ["WEEKLY_INSIGHTS_MODE"] = "preview"
        os.environ["FEATURE_PREVIEW_TENANTS"] = '["tenant"]'
        self.assertTrue(feature_enabled("weekly_insights", "owner", "tenant"))
        self.assertFalse(feature_enabled("weekly_insights", None, "tenant"))
        os.environ["FEATURE_PREVIEW_TENANTS"] = '{"tenant": true}'
        os.environ["FEATURE_PREVIEW_PRINCIPALS"] = "invalid"
        self.assertFalse(feature_enabled("weekly_insights", "owner", "tenant"))

    def test_preview_accepts_documented_object_ids_in_deployment_tenant_only(self):
        os.environ["PREFLIGHT_MODE"] = "preview"
        os.environ["FEATURE_PREVIEW_PRINCIPALS"] = " oid-1 , oid-2,"
        self.assertFalse(feature_enabled("preflight", "oid-1", "tenant"))
        os.environ["ENTRA_TENANT_ID"] = "tenant"
        self.assertTrue(feature_enabled("preflight", "oid-1", "tenant"))
        self.assertTrue(feature_enabled("preflight", "oid-2", "tenant"))
        self.assertFalse(feature_enabled("preflight", "oid-1", "other"))
        self.assertFalse(feature_enabled("preflight", "oid-1", None))
        self.assertFalse(feature_enabled("preflight", "oid-3", "tenant"))
        self.assertFalse(feature_enabled("action_center", "oid-1", "tenant"))

    def test_operational_switches_default_off(self):
        self.assertFalse(switch_enabled("WEEKLY_INSIGHTS_GENERATION_ENABLED"))
        os.environ["WEEKLY_INSIGHTS_GENERATION_ENABLED"] = "true"
        self.assertTrue(switch_enabled("WEEKLY_INSIGHTS_GENERATION_ENABLED"))