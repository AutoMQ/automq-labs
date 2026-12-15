---
last_updated: 2026-12-15
---

# Create an AutoMQ Kafka Instance on Azure with Terraform

The [Instance example](instance/main.tf) deploys three AutoMQ nodes across
three availability zones on an existing Azure Kubernetes Service (AKS)
cluster. It uses usage-based pricing and Azure managed disks for the
write-ahead log (WAL) by default.

## Prerequisites

- Terraform 1.3 or later. This example pins the [AutoMQ provider](https://registry.terraform.io/providers/automq/automq/0.4.8/docs) to version 0.4.8.
- An [Azure BYOC environment](../README.md) with Console System Initialization complete.
- An AKS node pool with enough capacity to place a node in each of three zones.
- A Data Plane version and Instance type available in your environment for
  AKS, the selected WAL mode, and usage-based pricing. Confirm that your
  Console version supports these settings before deploying.

## Authenticate to the Console

In the AutoMQ Console, open **Service Accounts**. Create or use a
[Service Account](https://docs.automq.com/automq-cloud/manage-identities-and-access/service-accounts)
with permission to manage Kafka Instances. Set these environment variables
in the shell that runs Terraform.

| Variable | Value |
| --- | --- |
| `AUTOMQ_BYOC_ENDPOINT` | Console base URL reachable from the Terraform machine |
| `AUTOMQ_BYOC_ACCESS_KEY` | Service Account Access Key ID |
| `AUTOMQ_BYOC_SECRET_KEY` | Service Account Secret Access Key |

Use a secret manager to supply the keys. Kafka clients use separate credentials.
Keep credentials, Terraform state, and saved plans out of version control.

## Configure the Instance

From `automq-example/`, enter the Instance directory. On the first run,
copy the [example configuration](instance/terraform.tfvars.example).

```bash
cd instance
cp -n terraform.tfvars.example terraform.tfvars
```

If you used the Azure BYOC Terraform setup, run these commands from
`instance/` to get the AKS and subnet values.

```bash
terraform -chdir=../.. output -raw kubernetes_cluster_id
terraform -chdir=../.. output -raw automq_nodepool_name
terraform -chdir=../.. output -raw private_subnet_id
```

Edit the `instance` object in `terraform.tfvars`. Replace the placeholders
and check the example values against your environment.

| Instance setting | Value |
| --- | --- |
| `name` | A unique name for the Instance in this environment. |
| `environment_id` | Azure BYOC environment ID from **System Settings** in the Console. |
| `automq_version` | Data Plane version offered by the Console for this environment. |
| `kubernetes_cluster_id` | Full AKS ARM resource ID from `kubernetes_cluster_id`. |
| `load_balancer_subnet_id` | Full ARM resource ID from `private_subnet_id` for the private load balancer. |
| `node_pool_name` | Name of the dedicated node pool from `automq_nodepool_name`. |
| `instance_type` | Supported VM size matching the node pool, such as `Standard_D4as_v5`. |
| `zones` | Three distinct zone IDs available to the node pool, such as `["1", "2", "3"]`. |
| `wal_mode` | Optional. Defaults to `EBSWAL` for Azure managed disks. Use `S3WAL` only if the selected Data Plane version supports object storage for WAL. |

### Placement, storage, and client access

- **Placement.** The scheduling policy selects the node pool by affinity and
  tolerates its `dedicated=automq:NoSchedule` taint. Azure subnets are regional.
  The example leaves `networks[].subnets` empty and sets the load balancer
  subnet separately in `kubernetes_load_balancer_subnets`.
- **Storage and identity.** The Control Plane creates the Data Bucket, Data
  Plane managed identity, and Private DNS Zone. The example omits
  `data_buckets`, `instance_role`, and `dns_zone` from `compute_specs` so
  AutoMQ manages these resources. The environment keeps its existing Ops Bucket.
- **Client access.** The private `SASL_PLAINTEXT` listener authenticates
  Kafka clients without encrypting traffic. Choose a TLS configuration if
  your deployment requires transport encryption.

## Create and verify the Instance

Run these commands from `instance/`. Review the plan for the expected
environment, AKS cluster, and node pool before confirming the apply.

```bash
terraform init
terraform validate
terraform plan
terraform apply
terraform output -raw instance_id
terraform output instance_status
terraform output endpoints
```

Wait for the Instance to reach `Running`. In the Console, verify that the three
nodes run in the intended zones. For update behavior and other settings, see
the [Kafka Instance resource documentation](https://registry.terraform.io/providers/automq/automq/0.4.8/docs/resources/kafka_instance).

## Cleanup

When you no longer need the Instance, stop clients and preserve any data
you need. Review the deletion plan and confirm the destroy from `instance/`.

```bash
terraform plan -destroy
terraform destroy
```

The [Azure BYOC environment](../README.md#cleanup) has separate Terraform
state and remains in place.
