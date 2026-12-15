---
last_updated: 2026-12-15
---

# Manage AutoMQ Resources on Azure with Terraform

Create a Kafka Instance and a Connect Cluster on Azure Kubernetes Service
(AKS). You can enable the MySQL CDC Connector during cluster creation or
add it later to stream changes from an existing MySQL table into Kafka.

Each directory has its own Terraform state.

| Directory | Resources |
| --- | --- |
| [instance/](instance/main.tf) | A three-zone, three-node Kafka Instance with S3WAL, SASL_PLAINTEXT, and usage-based pricing |
| [connect-cluster/](connect-cluster/main.tf) | A Connect Cluster with the built-in Debezium MySQL plugin, its AKS namespace and workload identity, and an optional MySQL CDC Connector |

## Prerequisites

- Terraform 1.5 or later for the full walkthrough. The Kafka Instance alone requires Terraform 1.3 or later.
- A completed [Azure BYOC environment setup](../README.md) and Console System
  Initialization.
- An AKS node pool spanning three availability zones with sufficient capacity.
- A Console and Data Plane version that supports Azure AKS, S3WAL, usage-based
  pricing, and Managed Connect.

The examples use AutoMQ provider 0.4.8. Confirm Azure compatibility with your
target version before deployment; the provider documentation does not yet list
an Azure minimum Control Plane version. Live Azure deployment has not been
verified for these examples.

## Configure

Sign in to the AutoMQ Console, open **Service Accounts**, and create a Service
Account with permissions to manage the example resources. Create and download
its Access Key ID (AK) and Secret Access Key (SK). See
[Service Accounts](https://docs.automq.com/automq-cloud/manage-identities-and-access/service-accounts).

Export the Control Plane endpoint and credentials:

```bash
export AUTOMQ_BYOC_ENDPOINT="<console-endpoint>"
export AUTOMQ_BYOC_ACCESS_KEY="<service-account-access-key>"
export AUTOMQ_BYOC_SECRET_KEY="<service-account-secret-key>"
```

These credentials authenticate Terraform requests to AutoMQ. Kafka clients
and the MySQL CDC Connector use separate credentials. Keep credentials,
state, and saved plans out of version control.

## Create a Kafka Instance

For this example, we want a Kafka cluster on the AKS infrastructure created
during environment setup. The cluster should have three AutoMQ nodes across
three availability zones, use object storage for WAL, and use pay-as-you-go
pricing. Clients will connect over the private network using SASL_PLAINTEXT.
AutoMQ will create and manage the cluster's data storage, identity, and DNS zone.

### Choose the Instance Configuration

These deployment choices determine the fields in
[`automq_kafka_instance.demo`](instance/main.tf):

| Deployment choice | Terraform configuration |
| --- | --- |
| Run on the existing AKS cluster | Set `compute_specs.deploy_type = "K8S"` and select the cluster with `kubernetes_cluster_id`. |
| Use pay-as-you-go pricing with three AutoMQ nodes | Set `pricing_mode = "UsageBased"` and `reserved_node_count = 3`. |
| Place workloads across three AZs | Populate `networks` with three zone IDs supported by the selected node pool. |
| Use object-storage WAL | Set `features.wal_mode = "S3WAL"`; in Azure, this uses Azure Blob. |
| Authenticate clients using SASL_PLAINTEXT | Set `authentication_methods = ["sasl"]` and `transit_encryption_modes = ["plaintext"]` under `features.security`. |
| Let AutoMQ manage storage, identity, and DNS | Omit `data_buckets`, `instance_role`, and `dns_zone` from `compute_specs`. (If you do not want CMP to have permission to create these resources, prepare customer-provided resources that meet the documented requirements and explicitly supply these fields; CMP still needs the permissions required to use them.) |

Omitting those managed-resource fields lets the Control Plane create the Data
Bucket, Data Plane UAMI, and Private DNS Zone when it creates the Instance.
The existing AKS cluster, networking, and environment Ops Bucket remain the
foundation for the deployment.

The Instance also needs a node size and a scheduling target. `instance_types`
selects a supported compute specification, while `schedule_spec` selects the
AutoMQ node pool and tolerates its `dedicated=automq:NoSchedule` taint. The node
pool must have capacity in all three selected zones. Three AutoMQ nodes refer
to the Instance size, not the total number of AKS VMs.

SASL_PLAINTEXT provides authentication without transport encryption. This
example assumes private network access; choose a TLS configuration if your
deployment requires encrypted client connections.

### Supply the Environment Details

The deployment choices above are already written into the resource. To apply
them to your environment, fill in the `locals` block at the top of
[instance/main.tf](instance/main.tf):

| Local value | Information to provide |
| --- | --- |
| `environment_id` | The Azure BYOC Environment ID from the Console's System Settings. |
| `automq_version` | A Data Plane version offered by the Console for this environment, rather than the Console's own version. |
| `kubernetes_cluster_id` | The existing AKS cluster's full ARM resource ID; the environment setup exposes it as `kubernetes_cluster_id`. |
| `instance_type` | A supported Instance type compatible with the selected node pool. |
| `node_pool_name` | The dedicated AKS node pool name; the environment setup exposes it as `automq_nodepool_name`. |
| `zones` | Three AZ identifiers returned for the selected node pool in the Console. |
| `load_balancer_subnet_id` | The full ARM resource ID of the subnet used for the Instance's private load balancer. |

Azure subnets are regional. This K8S example leaves `networks[].subnets` empty
and takes workload placement from the node pool's zones. The load balancer
subnet is supplied separately through `kubernetes_load_balancer_subnets`.

The resource references these local values so each environment detail is
entered once. The Service Account credentials configured earlier authorize
Terraform to submit the resulting Instance configuration to AutoMQ.

### Create and Check the Instance

From this directory, initialize Terraform and review the plan. Check that it
creates the intended Instance in your environment, then apply it:

```bash
cd instance
terraform init
terraform plan
terraform apply
terraform output -raw instance_id
terraform output endpoints
```

Check the Instance status and node placement in the Console. Save the
`instance_id` output for the Connector example below. For additional options
and update behavior, see the
[Kafka Instance resource documentation](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/kafka_instance).

## Run MySQL CDC on AKS

### Authenticate to AKS

Terraform uses `kubernetes_cluster_id` to look up the AKS endpoint, CA
certificate, region and OIDC issuer. The Kubernetes provider uses
`kubelogin get-token` to refresh tokens for the subscription in that ID.
You can skip downloading a kubeconfig.

Install the [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli)
and [Azure kubelogin](https://azure.github.io/kubelogin/install.html) on
the machine running Terraform. Use [kubelogin v0.2.19 or later](https://github.com/Azure/kubelogin/releases/tag/v0.2.19)
for the `--subscription` option. Run `az login` if you need to sign in to
the AKS tenant. Keep the session valid for `plan`, `apply` and `destroy`.

- The Terraform machine must reach the AKS API. Private clusters require
  private DNS resolution and network access.
- The AzureRM identity needs permission to read the cluster, list cluster
  user credentials, create and federate a managed identity, and assign the
  Blob role. Protect state and saved plans because the AKS data source can
  also return admin credentials when the caller has that permission.
- The Azure CLI identity needs Kubernetes permissions to manage the namespace
  and service account. The Console's managed identity has separate permissions.

### Configure the Connect Cluster

Use [connect-cluster/terraform.tfvars.example](connect-cluster/terraform.tfvars.example)
as the template for `connect-cluster/terraform.tfvars`. Set `kafka_instance_id` to
the output of the previous step. Use the AKS cluster ID and node pool from the
environment outputs. The worker identity defaults to the AKS region. Keep
`connect.location` if your existing identity uses a different region.
Check the Connect version and active MySQL plugin version in the Console.
The Worker uses the Labs Blob Runtime role scoped to the Ops
container for logs and metrics. Use the scope and role definition ID of
`module.iam.azurerm_role_assignment.workload_blob_runtime["ops"]`.

Terraform creates the AKS namespace, service account, managed identity,
federated credential, Ops container role assignment and Connect Cluster.
If MySQL is ready, configure the Connector below before the first apply.
The AutoMQ provider waits for the cluster to become ready before creating
the Connector. To provision only the cluster, leave `create_mysql_connector`
set to `false` and skip to [Apply the configuration](#apply-the-configuration).

### Capture an existing MySQL table

Prepare a [MySQL source for Debezium](https://debezium.io/documentation/reference/3.1/connectors/mysql.html#setting-up-mysql)
with TLS, row-based binary logging, full row images and a CDC account.
The Worker must be able to resolve the hostname and reach the database.
Choose a replication client ID distinct from the server and all other clients.
Keep the source outside the Terraform-managed Connect namespace so that
removing the cluster does not delete the source database.

Edit the top-level settings in the same `terraform.tfvars` file. Replace the
existing switch and set the source values for your environment.

```hcl
create_mysql_connector = true
mysql_hostname         = "mysql.internal.example"
mysql_port             = 3306
mysql_user             = "debezium"
mysql_database         = "inventory"
mysql_table            = "customers"
mysql_server_id        = 184054
```

Terraform discovers the private `SASL_PLAINTEXT` listener of the Kafka instance.
If the instance has multiple matching listeners, set `kafka_bootstrap_servers`
to the intended private address of that same instance. Use a fresh connector
name, Kafka username and topic prefix for each deployment.

If the password is stored in an existing Kubernetes Secret on the same AKS
cluster, add its reference to `terraform.tfvars`. The Azure CLI identity needs
permission to read the Secret. Use a dedicated Secret because Terraform
stores all its keys in state. Restrict access to state and saved plans.

```hcl
mysql_password_secret = {
  namespace = "mysql-demo"
  name      = "mysql-cdc-auth"
  key       = "CDC_PASSWORD"
}
```

For other password sources, omit `mysql_password_secret` and supply
`TF_VAR_mysql_password` from your secret manager.

### Apply the configuration

From `connect-cluster/`, run the following commands with the AutoMQ environment
variables set. To add CDC to an existing cluster, use the same directory and
Terraform state.

```bash
terraform init
terraform validate
terraform plan
terraform apply
terraform output
```

An empty state yields six resources for the cluster alone or 13 with CDC.
Adding CDC to an unchanged cluster creates seven resources. They are
the Connector, a single-partition data topic, a Kafka user, its generated
password and three ACLs scoped to the data topic, schema history topic and
recovery group. Debezium creates its own history topic. Check the Connector
and task status in the Console. Use a separate authorized consumer to
verify the initial snapshot and subsequent changes on `mysql_data_topic`
(`mysql-cdc.inventory.customers` by default).

**Data retention:** Switching `create_mysql_connector` back to `false` removes
the Connector and its Terraform-managed resources, including the data topic
and its messages. To pause capture, pause the Connector in the Console.
The Debezium history topic remains after Terraform removes the Connector.

## Cleanup

Destroy the Connect Cluster before the Kafka Instance. Review the plan
before confirming each command. Removing the cluster also deletes the AKS
namespace and everything in it, including any resources you added manually.
If CDC is enabled, Terraform deletes the data topic and its messages.

From `automq-example/`, remove the resources you created in `connect-cluster/`.

```bash
terraform -chdir=connect-cluster destroy
```

If you created a dedicated Kafka Instance in `instance/` and no longer need
its data, remove it separately.

```bash
terraform -chdir=instance destroy
```

The MySQL database outside the Connect namespace and the Azure BYOC
environment remain in place.

## References

Refer to the provider documentation when adapting these examples:

- [Provider](https://registry.terraform.io/providers/automq/automq/0.4.8/docs)
- [Kafka Instance](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/kafka_instance)
- [Kafka Topic](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/kafka_topic)
- [Kafka User](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/kafka_user)
- [Kafka ACL](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/kafka_acl)
- [Connect Cluster](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/connect_cluster)
- [Connector](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/connector)
