---
last_updated: 2026-12-15
---

# Run an AutoMQ Connect Cluster on Azure with Terraform

Use this optional example to run Kafka Connect workers on Azure Kubernetes
Service (AKS) with an existing AutoMQ Kafka Instance. The default configuration
creates a Connect Cluster with the Debezium MySQL plugin. You can stop there
without preparing a database.

To stream changes from an existing MySQL table, [enable MySQL CDC](#enable-mysql-cdc)
on the first apply or add it later. Both steps use the same `terraform.tfvars`
and Terraform state in `automq-example/connect-cluster/`. Run all commands
from that directory.

## Prerequisites

- Terraform 1.5 or later and the [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli).
  The example pins the [AutoMQ provider](https://registry.terraform.io/providers/automq/automq/0.4.8/docs) to version 0.4.8.
- An initialized [Azure BYOC environment](../../README.md) with Managed
  Connect enabled and a running [Kafka Instance](../README.md) in that environment.
- An AKS cluster with Microsoft Entra integration, an OIDC issuer, Workload
  Identity, and capacity for the configured workers. The Terraform machine
  must reach the AKS API. For a private cluster, check private DNS and routing.
- A Connect version and an active `debezium-mysql` plugin version available
  in the Console, even if you deploy only the cluster.

## Authenticate to AutoMQ and AKS

Use a [Console Service Account](../README.md#authenticate-to-the-console)
with permission to manage Connect Clusters. For CDC, it must also be able to
manage Connectors, read the Kafka Instance, and manage Kafka topics, users,
and ACLs. Set `AUTOMQ_BYOC_ENDPOINT`, `AUTOMQ_BYOC_ACCESS_KEY`, and
`AUTOMQ_BYOC_SECRET_KEY` in the shell running Terraform.

Run `az login` if you need to sign in to the AKS tenant. Keep the session
valid for `plan`, `apply`, and `destroy`. The AzureRM identity needs permission
to read AKS, manage a user-assigned identity and its federated credential,
and assign the Blob role on the Ops container. The Console managed identity
has separate permissions.

### Choose how Terraform accesses AKS

The [example configuration](terraform.tfvars.example) sets
`aks_auth_mode = "admin"` at the top level, outside the `connect` object.
Terraform discovers the cluster from `connect.kubernetes_cluster_id`.
Neither mode requires a local kubeconfig file.

- **`admin`** is intended for a lab cluster with [local accounts enabled](https://learn.microsoft.com/en-us/azure/aks/manage-local-accounts-managed-azure-ad).
  The AzureRM identity must be allowed to [list cluster admin credentials](https://learn.microsoft.com/en-us/azure/aks/control-kubeconfig-access).
  Terraform uses the AKS administrator certificate and private key, equivalent
  to `az aks get-credentials --admin`. This grants cluster-wide access and
  requires no `kubelogin` installation.
- **`azurecli`** uses the signed-in Microsoft Entra identity. Choose this mode
  if local accounts are disabled or you need scoped permissions. Install
  [Azure kubelogin](https://azure.github.io/kubelogin/install.html)
  [v0.2.19 or later](https://github.com/Azure/kubelogin/releases/tag/v0.2.19).
  The AzureRM identity must be able to list cluster user credentials. The
  Azure CLI identity needs permission to manage the namespace and service
  account and to read the MySQL Secret if configured.

Existing configurations that omit `aks_auth_mode` keep using `azurecli`.
Terraform stops if the selected credentials are unavailable. It does not
switch identities automatically.

**Protect Terraform state and saved plans.** The [AKS data source](https://registry.terraform.io/providers/hashicorp/azurerm/5.16.0/docs/data-sources/kubernetes_cluster)
can store the cluster administrator private key in state whenever the AzureRM
identity can retrieve it, even in `azurecli` mode. Use encrypted storage
with restricted access.

## Configure the Connect Cluster

Copy the [example configuration](terraform.tfvars.example) on the first run.

```bash
cp -n terraform.tfvars.example terraform.tfvars
```

If you used the Labs environment and Instance examples, read their Terraform
outputs and the existing Ops container role assignment.

```bash
terraform -chdir=../instance output -raw instance_id
terraform -chdir=../.. output -raw kubernetes_cluster_id
terraform -chdir=../.. output -raw automq_nodepool_name
terraform -chdir=../.. state show 'module.iam.azurerm_role_assignment.workload_blob_runtime["ops"]'
```

Edit the `connect` object in `terraform.tfvars`. For resources managed outside
these examples, use the corresponding values from the Console and Azure.

| Setting | Value |
| --- | --- |
| `environment_id` | Environment ID from **System Settings** in the AutoMQ Console. |
| `kafka_instance_id` | The running Kafka Instance's `instance_id`. |
| `kubernetes_cluster_id`, `node_pool_name` | The full AKS resource ID and the `automq_nodepool_name` output. |
| `ops_container_id` | The role assignment's `scope`, the full Azure resource ID of the Ops container. The logical `ops_bucket_id` uses a different format. |
| `blob_role_id` | The same assignment's `role_definition_id` for the Labs Blob Runtime role. |
| `name`, `namespace`, `service_account` | A unique cluster name, a new dedicated namespace, and a worker service account name. Terraform creates all three. |
| `version`, `plugin_version` | The Connect and Debezium MySQL plugin versions available in the Console. |
| `worker_count`, `worker_resource_spec` | Worker count and size. The example starts with one `TIER1` worker. |
| `location` | Optional. The worker managed identity defaults to the AKS region. Keep an existing override if the identity uses a different region. |

Leave `create_mysql_connector = false` to deploy only the cluster. To create
the cluster and Connector in one apply, configure [MySQL CDC](#enable-mysql-cdc) first.

## Create and verify the cluster

```bash
terraform init
terraform validate
terraform plan
terraform apply
terraform output -raw connect_cluster_id
terraform output connect_cluster_state
terraform output kafka_connect_version
```

From empty state, the cluster alone adds six resources. [workload.tf](workload.tf)
creates the namespace, Kubernetes service account, Azure managed identity,
federated credential, and Ops container role assignment. [main.tf](main.tf)
creates the Connect Cluster. Check the worker status and plugin version in the
Console. The provider waits for the cluster before it creates a Connector.

## Enable MySQL CDC

The example captures one table with one Debezium task. It does not create
MySQL. Prepare an [existing MySQL source](https://debezium.io/documentation/reference/3.1/connectors/mysql.html#setting-up-mysql)
with TLS, row-based binary logging, full row images, and a CDC account.
Check that the workers can resolve and reach the MySQL host. Keep MySQL
outside the namespace Terraform creates for the workers.

Edit the existing top-level settings in `terraform.tfvars`, outside the
`connect` object. Replace the existing `create_mysql_connector` value.
Choose a replication client ID distinct from the MySQL server and all
other replication clients.

```hcl
create_mysql_connector = true
mysql_hostname         = "mysql.internal.example"
mysql_port             = 3306
mysql_user             = "debezium"
mysql_database         = "inventory"
mysql_table            = "customers"
mysql_server_id        = 184054
```

Supply the MySQL password through your secret manager as
`TF_VAR_mysql_password`, or reference a dedicated Kubernetes Secret on the
same AKS cluster. The Secret takes precedence. Terraform stores all keys
from that Secret in state.

```hcl
mysql_password_secret = {
  namespace = "mysql-demo"
  name      = "mysql-cdc-auth"
  key       = "CDC_PASSWORD"
}
```

Workers need a private `SASL_PLAINTEXT` listener on the selected Kafka
Instance. Terraform discovers it automatically. If multiple listeners match,
set `kafka_bootstrap_servers` to the intended private address of that Instance.
Use a unique `connector_name`, `kafka_username`, and `topic_prefix` for each
deployment.

### Apply and verify CDC

For a first deployment, run the [cluster creation commands](#create-and-verify-the-cluster)
once. If the cluster already exists, run these two commands in the same
directory using its existing state.

```bash
terraform plan
terraform apply
```

Adding CDC to an unchanged cluster creates seven resources, bringing the
total to 13. Terraform creates a Connector, a single-partition data topic,
a Kafka user, its generated password, and three ACLs for the data topic,
schema history topic, and recovery group. Debezium manages the history topic.

```bash
terraform output -raw mysql_connector_id
terraform output mysql_connector_state
terraform output -raw mysql_data_topic
terraform output -raw mysql_schema_history_topic
```

Check the Connector and its task in the Console. Use a separate authorized
consumer to read the initial snapshot from `mysql_data_topic`
(`mysql-cdc.inventory.customers` by default). Update a test row in the
source table and verify that the change appears on the same topic.

## Cleanup

**To pause capture, pause the Connector in the Console.** Applying
`create_mysql_connector = false` deletes the Connector, the data topic
and its messages, the Kafka user, the generated password, and the three ACLs.
The Connect Cluster and Debezium history topic remain.

To remove the entire deployment, destroy the Connect Cluster before deleting
its Kafka Instance or Azure BYOC environment. Save any data you need first.
Terraform deletes the worker namespace and everything in it, including
resources you added manually. If CDC is enabled, it also deletes the data
topic and its messages.

```bash
terraform plan -destroy
terraform destroy
```

The Kafka Instance, Azure BYOC environment, and external MySQL database
remain in place. The Debezium history topic remains on the Kafka Instance.

## Provider references

- [Connect Cluster](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/connect_cluster)
- [Connector](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/connector)
- [Kafka Topic](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/kafka_topic)
- [Kafka User](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/kafka_user)
- [Kafka ACL](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/kafka_acl)
