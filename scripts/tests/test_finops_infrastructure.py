"""Offline wiring guards; template compilation remains a separate Bicep check."""

from pathlib import Path
import json
import re


ROOT = Path(__file__).parents[2]


def test_auth_password_is_mapped_to_secure_bicep_parameter():
    parameters = json.loads(
        (ROOT / "infra" / "main.parameters.json").read_text(encoding="utf-8")
    )["parameters"]
    assert parameters["authPassword"]["value"] == "${AUTH_PASSWORD=}"
    template = (ROOT / "infra" / "main.bicep").read_text(encoding="utf-8")
    assert "@secure()\nparam authPassword string" in template


def test_independent_jobs_default_off_and_use_real_cli_modules():
    template = (ROOT / "infra" / "main.bicep").read_text(encoding="utf-8")
    assert "param deployWithIndependentFinopsJobs bool = false" in template
    assert "param weeklyInsightsMode string = 'off'" in template
    assert "param weeklyInsightsGenerationEnabled bool = false" in template
    assert "var deployWeeklyInsightsJobs = weeklyInsightsMode != 'off' && weeklyInsightsGenerationEnabled" in template
    assert "if (deployWeeklyInsightsJobs)" in template
    assert "if (deployEffectiveIndependentFinopsJobs)" in template
    for module in re.findall(r"entrypoint: '([^']+)'", template):
        path = ROOT / "src" / "backend" / Path(*module.split(".")).with_suffix(".py")
        assert path.exists(), f"Configured worker module missing: {module}"
    assert "cronExpression: '0 7 * * 1'" in template
    assert "name: 'HARIS_INDEPENDENT_FINOPS_ENABLED'" in template
    assert "value: string(deployEffectiveIndependentFinopsJobs)" in template
    assert "name: 'WEEKLY_INSIGHTS_MODE'" in template
    assert "name: 'WEEKLY_INSIGHTS_GENERATION_ENABLED'" in template


def test_workers_use_short_names_and_read_only_overrides():
    template = (ROOT / "infra" / "main.bicep").read_text(encoding="utf-8")
    worker = (ROOT / "infra" / "modules" / "finops-job.bicep").read_text(encoding="utf-8")
    assert "@maxLength(13)\nparam resourceToken" in template
    for prefix in ("cost", "anom", "vm", "digest"):
        assert len(f"job-{prefix}-{'e' * 6}-{'t' * 13}") <= 32
    for source in (template, worker):
        assert "contains(['HARIS_ACTIONS_EXECUTE', 'HARIS_SCHEDULER_ENABLED'], item.name)" in source
        assert "item.name == 'HARIS_EXECUTION_IDENTITY'" in source
        assert "value: 'managed_identity'" in source
    assert "@maxLength(32)\nparam name" in worker
    assert "identityId: userManagedIdentity.outputs.resourceId" in template


def test_provisioning_keeps_the_running_api_image():
    template = (ROOT / "infra" / "main.bicep").read_text(encoding="utf-8")
    parameters = json.loads((ROOT / "infra" / "main.parameters.json").read_text(encoding="utf-8"))["parameters"]
    assert parameters["apiAppExists"]["value"] == "${SERVICE_API_RESOURCE_EXISTS=false}"
    assert "exists: apiAppExists" in template
    # The API app, the weekly digest Job and the independent Jobs.
    assert len(re.findall(r"^\s*image: currentApiImage\.outputs\.image$", template, re.MULTILINE)) == 3
    assert not re.search(r"^\s*image: apiContainerImage$", template, re.MULTILINE)


def test_postdeploy_uses_guarded_image_only_sync():
    configuration = (ROOT / "azure.yaml").read_text(encoding="utf-8")
    assert "entraApiClientId: entraApiClientId" in configuration
    assert "independentFinopsJobNames: independentFinopsJobNames" in configuration
    assert "knownWeeklyDigestJobName: knownWeeklyDigestJobName" in configuration
    assert "weeklyInsightsJobsDeployed: weeklyInsightsJobsDeployed" in configuration
    postprovision = configuration.split("  postprovision:", 1)[1].split("  postdeploy:", 1)[0]
    assert "scripts\\assign_haris_user_role.py" in postprovision
    assert "scripts/assign_haris_user_role.py" in postprovision
    assert "scripts\\reconcile_weekly_insights_jobs.py" in postprovision
    assert "scripts/reconcile_weekly_insights_jobs.py" in postprovision
    postdeploy = configuration.split("  postdeploy:", 1)[1]
    assert "scripts\\sync_finops_job_images.py" in postdeploy
    assert "scripts/sync_finops_job_images.py" in postdeploy
    assert "az containerapp job update" not in postdeploy
    assert "az containerapp job start" not in postdeploy


def test_obo_entra_prerequisites_are_persistent_and_delegated():
    template = (ROOT / "infra" / "main.bicep").read_text(encoding="utf-8")
    entra = (ROOT / "infra" / "modules" / "entra-auth.bicep").read_text(encoding="utf-8")
    terraform = (ROOT / "infra" / "entra.tf").read_text(encoding="utf-8")
    module = template.split("module entraAuth ", 1)[1].split("var entraApiClientId", 1)[0]
    assert "backendPrincipalId: userManagedIdentity.outputs.principalId" in module
    assert "param actionExecutionIdentity string = 'obo'" in template
    patch = entra.split("resource apiAppPatch ", 1)[1].split("resource apiServicePrincipal ", 1)[0]
    assert "requiredResourceAccess:" in patch
    assert "resourceAppId: armAppId" in patch
    assert "id: armUserImpersonationScopeId" in patch
    assert "type: 'Scope'" in patch
    assert "resource runtimeTrust 'federatedIdentityCredentials@v1.0'" in patch
    assert "name: '${apiUniqueName}/haris-api-runtime-uami'" in patch
    assert "audiences: ['api://AzureADTokenExchange']" in patch
    assert "uri(environment().authentication.loginEndpoint, '${tenant().tenantId}/v2.0')" in patch
    assert "subject: backendPrincipalId" in patch
    assert "resource armServicePrincipal 'Microsoft.Graph/servicePrincipals@v1.0' existing" in entra
    consent = entra.split("resource armDelegatedConsent ", 1)[1].split("@description", 1)[0]
    assert "clientId: apiServicePrincipal.id" in consent
    assert "resourceId: armServicePrincipal.id" in consent
    assert "consentType: 'AllPrincipals'" in consent
    assert "scope: 'user_impersonation'" in consent
    assert "principalId:" not in consent
    assert "dependsOn: [apiAppPatch]" in consent
    assert "797f4846-ba00-4fd7-ba43-dac1f8f63013" in entra
    assert "41094075-9dad-400e-a0bd-54e686782033" in entra
    assert 'resource "azuread_application_federated_identity_credential" "haris_api_runtime"' in terraform
    assert 'subject        = module.user_managed_identity.principal_id' in terraform
    assert 'oauth2_permission_scope_ids["user_impersonation"]' in terraform
    grant = terraform.split('resource "azuread_service_principal_delegated_permission_grant" "haris_api_arm"', 1)[1]
    assert 'claim_values                         = ["user_impersonation"]' in grant
    assert "user_object_id" not in grant
