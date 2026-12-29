# Haris with Terraform

> [!WARNING]
> **Not supported yet. Deploy Haris with [Bicep](./main.bicep), the default in `azure.yaml`.** The Terraform files are for
> contributors and don't deploy the same application:
>
> - Cosmos DB has no full-text search and lacks indexes for the `memory`, `mcpservers`, `sessions`, `skilleval` and
>   `costitems` containers. Chat search is slower, and some sorted queries can fail.
> - The scheduled FinOps jobs are missing.
> - The Preflight and Weekly Insights settings don't reach the API.
>
> Nobody has tested a complete Terraform deployment of this version.

## Try it

You need the Azure CLI, Terraform 1.9 or later, and azd. Your account needs Contributor on the resource group, and Owner or
User Access Administrator for the role assignments.

**With azd:** in [azure.yaml](../azure.yaml), comment out "OPTION 2: BICEP" and uncomment "OPTION 1: TERRAFORM". Then run
`azd up -e <environment-name>`.

**With Terraform:**

```powershell
cd infra
terraform init
cp terraform.tfvars.example terraform.tfvars   # then edit it
$env:TF_VAR_auth_password = "your-secure-password"
$env:TF_VAR_AZURE_SUBSCRIPTION_ID = (az account show --query id -o tsv)
$env:TF_VAR_AZURE_RESOURCE_GROUP_NAME = "rg-haris-dev"   # must exist
terraform plan -out=tfplan
terraform apply tfplan
```

[variables.tf](./variables.tf) lists all settings. Keep `base_name` the same on an existing deployment.

## Good to know

- **Don't switch an existing environment** between Bicep and Terraform. Each keeps its own state, so the other tool
  creates new resources or fails. Use a new environment.
- **State** is stored in `terraform.tfstate` on your computer. It contains secrets, so never commit it. For a team, use an
  [Azure Storage backend](https://learn.microsoft.com/azure/developer/terraform/store-state-in-azure-storage).
- **Most resources use Azure Verified Modules.** Cosmos DB and Container Apps use `azurerm`. The Foundry project uses
  `azapi`, in [foundry.tf](./foundry.tf).
- **Key Vault says the name is taken?** A deleted vault may still exist: `az keyvault purge --name <vault-name>`. This
  can't be undone.
- **Remove everything** with `azd down` or `terraform destroy`.

## Contribute

Use Azure Verified Modules where they exist, name resources with the `local.` variables, and add outputs that azd needs.
When you close a gap, update the warning at the top.

More: [azd with Terraform](https://learn.microsoft.com/azure/developer/azure-developer-cli/use-terraform-for-azd) and
[Azure Verified Modules](https://azure.github.io/Azure-Verified-Modules/indexes/terraform/).
