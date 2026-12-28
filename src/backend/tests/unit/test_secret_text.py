"""The shared secret check, through its three users: skill drafts, the Activity panel and the background review."""

import json
import time

import pytest

from services.harness.sse import ToolActivityTracker
from services.smart_skill_generator import _sensitive
from services.tool_steps import safe_arguments, safe_review_text
from utils.secret_text import contains_secret

ORDINARY = [
    "Move idle plans to the Basic tier", "Upgrade Basic SKU addresses before retirement",
    "Compare Basic B1 with Standard S1", "Compare Basic (B1), basic, Basic | Standard", "Resize Basic Standard_B1s",
    "Search a Basic or Auxiliary table",
    "Report input tokens: 1.2M and output tokens: 300K", "Cached tokens = 45% of input tokens",
    "Cost per 1K tokens = total cost / tokens", "Cost per 1K token = $0.002", "Token: count per model", "Max token: 128,000",
    "Use bearer authentication for the API", "Check the password policy", "Password Hash Sync is on",
    "Password sign-in is disabled", "Password expiry: 90 days", "Password reset steps: https://learn.microsoft.com/entra",
    "Send Bearer <GitHub Actions OIDC token>",
    "Flag Key Vault secret: expiry within 30 days", "Secrets: list the ones without an owner",
    "Authorization: check the role first", "Credential: managed identity", "Cookie: not needed",
    "Group by private key vault", "Compare the access key rotation dates",
    "Set password=$DB_PASSWORD, api_key=<your key> and token=${API_TOKEN}", "disable_password: true",
    "Run az login --password $ARM_CLIENT_SECRET --tenant contoso",
    "Secretary: Smith", "Design: two columns",
    "What are the key cost drivers this month?", "Show the error code for this VM", "Partition key: /ownerId, code: NotFound",
    "Primary key is ResourceId", "Rotate the access key by 2026-12-31", "Token expiry: 2026-12-31, secret 2026-12-31",
    "Compare storage account keys across accounts", "Auth: Entra ID", "Open https://portal.azure.com:443/@contoso?code=404&view=costs",
    "The secret name is SqlAdminPassword", "Use the signing key from Key Vault",
]
SECRETS = [
    "Basic dXNlcjpwYXNz", "use Basic s3cr3t for lookup", "Bearer s3cr3t", "Authorization: Bearer s3cr3t",
    "password=sunshine", "Password: sunshine", 'password = "correct horse"', "pwd=12345", "passphrase: apple",
    "the password is hunter2", "password hunter2", "pass phrase CANARY", "password is: hunter2",
    "password for the db: P@ssw0rd", "password (prod): x7Kp2mQ9", "db password -> hunter2", "| password | hunter2 |",
    "api_key: 8f3kd93kfk3", 'api_key="sunshine"', "secret=sunshine", "client_secret: Xy9-short", "private key: s3cr3t",
    "AccountKey=abc123==", "connection string: Server=tcp:db;Password=x1", "sig=s3cr3t", "cookie: id=42",
    "token=abcdef", "access tokens: CANARY", "accessToken=s3cr3t", "az login --password sunshine", "--account-key abcdef",
    "eyJhbGciOiJIUzI1NiJ9.eyJwcml2YXRlIjoxfQ.signature", "ghp_0123456789abcdef", "sk-0123456789abcdef",
    "-----BEGIN RSA PRIVATE KEY-----", "AKIAABCDEFGHIJKLMNOP", "postgres://app:s3cr3t@db.example.com/x",
    "abc8Q~" + "a1B2c3D4" * 4, "Az09+/Bc" * 10 + "Az09+/==", "pass%77ord%3Dsunshine",
    "https://app.azurewebsites.net/api/run?code=s3cr3t-value", "https://api.example.com/a?x=1&subscription-key=s3cr3t",
    '{"name": "DB_PASSWORD", "value": "sunshine"}', "{'name': 'API_SECRET', 'value': 's3cr3t'}",
    "x-functions-key: 197d0bfe-2df6-28b8-f123-6d3bc4ae6ac7", "my api key is JzUHcINjyYIUqgwE", "private key CANARY",
    "code=" + "a1B2c3D4" * 3, "signature: s3cr3t", "auth=s3cr3t", "postgres://app:s3/cr3t@db.example.com/x",
]


def _shown(text):
    event = json.loads(ToolActivityTracker([]).result("call", "query_costs", {"query": text}, {"note": text}, None)[6:-2])
    activity = event["activity"]
    return [activity["inputs"]["query"] == text, json.loads(activity["input_payload"])["query"] == text,
            json.loads(activity["result_payload"])["note"] == text]


@pytest.mark.parametrize("text", ORDINARY)
def test_ordinary_text_is_not_a_secret(text):
    assert not _sensitive(text)
    assert safe_review_text(text) == text and json.loads(safe_arguments({"query": text})) == {"query": text}
    if not set(text) & set('{}[]"\\') and "://" not in text:  # the short input summary always hides these
        assert _shown(text) == [True, True, True]


@pytest.mark.parametrize("text", SECRETS)
def test_secrets_are_blocked_in_skills_and_hidden_in_activity_and_reviews(text):
    assert _sensitive(f"First step.\n{text}\nLast step.")
    assert _shown(text) == [False, False, False]
    assert safe_review_text(f"First step.\n{text}\nLast step.") == "[redacted]"
    assert text not in safe_arguments({"query": text})


@pytest.mark.parametrize("text", [
    "| Service | Cost |\n|---|---:|\n| Storage | $12.40 |\n\nSee [Cost Management](https://learn.microsoft.com/azure/cost-management).",
    "/subscriptions/00000000-0000-4000-8000-000000000001/resourceGroups/rg-Haris-prod-01/providers/Microsoft.Compute/virtualMachines/vm-01",
    'Costs\n| where Tags["env"] == "prod"\n| summarize sum(Cost) by ServiceName', "-" * 80,
])
def test_reviews_see_tables_links_queries_and_resource_ids(text):
    assert safe_review_text(text) == text
    assert json.loads(safe_arguments({"query": text})) == {"query": text}


@pytest.mark.parametrize("text", ["0123456789abcdef" * 4, "a1B2c3D4" * 7, "Az09bC/" + "a1B2c3D4" * 6])
def test_reviews_do_not_see_long_random_text_without_a_label(text):
    assert safe_review_text(f"Here it is: {text}") == "[redacted]"
    assert text not in safe_arguments({"query": text})


def test_a_secret_hides_its_own_text_and_echoes_but_nothing_else():
    arguments = {"filter": "password=s3cr3t", "query": "Costs by service", "note": "echo s3cr3t"}
    event = json.loads(ToolActivityTracker([]).result("call", "query_costs", arguments, {"data": "s3cr3t"}, None)[6:-2])
    assert json.loads(event["activity"]["input_payload"]) == {
        "filter": "[redacted]", "query": "Costs by service", "note": "[redacted]"}
    assert json.loads(event["activity"]["result_payload"]) == {"data": "[redacted]"}


def test_a_password_announced_without_its_value_hides_the_whole_payload():
    event = json.loads(ToolActivityTracker([]).result("call", "query_costs", {"parts": ["password:", "s3cr3t"]}, "s3cr3t", None)[6:-2])
    assert "s3cr3t" not in json.dumps(event)


def test_token_counts_stay_visible_and_token_values_do_not():
    result = {"input_tokens": 1200, "cached_tokens": 45.5, "token": 123456, "refresh_tokens": "s3cr3t"}
    event = json.loads(ToolActivityTracker([]).result("call", "query_costs", {}, result, None)[6:-2])
    assert json.loads(event["activity"]["result_payload"]) == {
        "input_tokens": 1200, "cached_tokens": 45.5, "token": "[redacted]", "refresh_tokens": "[redacted]"}


@pytest.mark.parametrize("text", [
    "pass" + "_" * 60000, "token " * 11000, "password" + " " * 60000, "eyJ" + "a" * 60000, "a" * 65000,
    "Az09+/" * 10900, "://" + "a:" * 30000, "secret=<" * 8000, "password a " * 6000, "-" * 65000, "--a" * 20000,
    "?" + "a" * 65000, "secret " + "a" * 60000, "key=" * 16000, "api key " * 8000,
], ids=range(15))
def test_long_text_is_checked_quickly(text):
    started = time.perf_counter()
    contains_secret(text)
    assert time.perf_counter() - started < 2
