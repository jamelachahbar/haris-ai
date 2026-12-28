# Haris API - Terraform Deployment

> [!WARNING]
> **Not supported yet. Deploy Haris with [Bicep](./main.bicep), the default in `azure.yaml`.**
> The Terraform files are kept for contributors and do not deploy the same application:
>
> - Cosmos DB has no full-text search capability and lacks the composite indexes for the
>   `memory`, `mcpservers`, `sessions`, `skilleval` and `costitems` containers. Chat search
>   falls back to slow substring matching, and sorted queries can fail.
> - The scheduled FinOps jobs are not created.
> - The Preflight and Weekly Insights settings are not passed to the API.
>
> An end-to-end Terraform deployment of this version has not been verified.

This directory contains Terraform files alongside the supported Bicep deployment.

## Architecture

The infrastructure uses **Azure Verified Modules (AVM)** for:
- ✅ Managed Identity (`Azure/avm-res-managedidentity-userassignedidentity`)
- ✅ Log Analytics Workspace (`Azure/avm-res-operationalinsights-workspace`)
- ✅ Application Insights (`Azure/avm-res-insights-component`)
- ✅ Container Registry (`Azure/avm-res-containerregistry-registry`)
- ✅ Container Apps Environment (`Azure/avm-res-app-managedenvironment`)
- ✅ Key Vault (`Azure/avm-res-keyvault-vault`)
- ✅ Cognitive Services / Speech (`Azure/avm-res-cognitiveservices-account`)

Additional resources:
- Cosmos DB (NoSQL API, serverless) - using `azurerm` provider directly
- Container Apps - using `azurerm` provider directly
- Subscription-level role assignments

## Prerequisites

1. **Azure CLI** - authenticated (`az login`)
2. **Terraform** >= 1.9.0
3. **Azure Developer CLI (azd)** - for integrated deployment
4. **Permissions**:
   - Contributor on the target resource group
   - Reader on the subscription (for role assignments)
   - User Access Administrator (if deploying custom roles)

## Deployment Options

### Option 1: Deploy with azd

The Azure Developer CLI (`azd`) integrates with Terraform:

```powershell
# Set Terraform as the infrastructure provider
azd config set infra.provider terraform

# Initialize and provision
azd up -e <environment-name>
```

In `azure.yaml`, switch the `infra` section to the commented Terraform option. `azd` will then:
1. Run `terraform init`
2. Run `terraform apply` with your variables
3. Extract outputs for service deployment
4. Build and push container images
5. Deploy to Container Apps

### Option 2: Manual Terraform Deployment

```powershell
cd infra

# Initialize Terraform
terraform init

# Create terraform.tfvars from example
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars with your values

# Set required secrets as environment variables
$env:TF_VAR_auth_password = "your-secure-password"
$env:TF_VAR_AZURE_SUBSCRIPTION_ID = (az account show --query id -o tsv)
$env:TF_VAR_AZURE_RESOURCE_GROUP_NAME = "rg-haris-dev"

# Plan and apply
terraform plan -out=tfplan
terraform apply tfplan
```

## Configuration

### Required Variables

Set via `terraform.tfvars` or environment variables:

- `AZURE_SUBSCRIPTION_ID` - Your Azure subscription ID
- `AZURE_RESOURCE_GROUP_NAME` - Target resource group (must exist)
- `auth_password` - Application authentication password (sensitive)

### Optional Variables

See [`variables.tf`](./variables.tf) for all configurable parameters.

Key settings:
- `deploy_with_cosmos_memory` - Deploy Cosmos DB for durable agent memory (default: `true`)
- `deploy_with_frontend` - Deploy the UI container app (default: `true`)
- `deploy_custom_roles` - Create custom RBAC roles for ARO/AKS (default: `false`)
- `reasoning_effort` - GPT-5/o-series model reasoning intensity (`minimal` to `xhigh`)

## Switching Between Bicep and Terraform

The two options do **not** deploy the same infrastructure; see the warning at the top. To switch:

**From Bicep to Terraform:**
```powershell
# Configure azd to use Terraform
azd config set infra.provider terraform

# Deploy
azd up -e <environment-name>
```

**From Terraform to Bicep:**
```powershell
# Configure azd to use Bicep
azd config set infra.provider bicep

# Deploy
azd up -e <environment-name>
```

**Note:** If you already have infrastructure deployed with one tool, deploying with the other will create **new resources** (Terraform and Bicep maintain separate state). To migrate:
1. Export current state
2. Destroy old resources
3. Deploy with new tool
4. Re-deploy application services

## State Management

**Local State (Default):**
Terraform state is stored locally in `terraform.tfstate`. This is suitable for dev/testing.

**Remote State (Production):**
Configure an Azure Storage backend for team collaboration:

```hcl
terraform {
  backend "azurerm" {
    resource_group_name  = "rg-terraform-state"
    storage_account_name = "sttfstate<unique>"
    container_name       = "tfstate"
    key                  = "haris.terraform.tfstate"
  }
}
```

## Outputs

After deployment, Terraform outputs resource details used by `azd`:

```powershell
# View all outputs
terraform output

# Get specific output
terraform output containerRegistryLoginServer
terraform output containerAppFQDN
```

## Known Limitations

### Azure AI Foundry
[`foundry.tf`](./foundry.tf) creates the AI Services account and model deployments with `azurerm`
and the Foundry project with `azapi`, because there is no stable AVM Terraform module for them yet.

## Troubleshooting

### Error: "purge_soft_delete_on_destroy"
If Key Vault deployment fails due to soft-delete protection:
```powershell
# Purge any soft-deleted vaults
az keyvault purge --name <vault-name>
```

### Error: "Role assignment already exists"
If re-deploying after a failed run:
```powershell
# Terraform will handle this gracefully on retry
terraform apply
```

### Cosmos DB throughput errors
If you see throughput errors on serverless Cosmos DB, verify the `capabilities` block in `main.tf` includes `EnableServerless`.

## Cleanup

### Via azd
```powershell
azd down
```

### Manual Terraform
```powershell
cd infra
terraform destroy
```

## Contributing

When adding new resources:
1. **Check AVM first** - use Azure Verified Modules when available
2. **Follow naming conventions** - use `local.` variables for resource names
3. **Add outputs** - expose resource IDs/endpoints for `azd`
4. **Update docs** - document new variables and dependencies
5. **Close the gaps** - compare with the Bicep deployment and update the warning at the top

## Resources

- [Azure Verified Modules (Terraform)](https://azure.github.io/Azure-Verified-Modules/indexes/terraform/)
- [azd Terraform Support](https://learn.microsoft.com/azure/developer/azure-developer-cli/use-terraform-for-azd)
- [Terraform azurerm Provider](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs)
- [Bicep comparison](./main.bicep)
