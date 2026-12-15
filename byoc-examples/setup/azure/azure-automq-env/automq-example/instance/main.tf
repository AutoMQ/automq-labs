terraform {
  required_version = ">= 1.3"

  required_providers {
    automq = {
      source  = "automq/automq"
      version = "= 0.4.8"
    }
  }
}

# Read the endpoint and Service Account credentials from AUTOMQ_BYOC_* variables.
provider "automq" {}

variable "instance" {
  description = "Settings for a three-zone AutoMQ Kafka instance on an existing AKS node pool."
  nullable    = false
  type = object({
    name                    = string
    environment_id          = string
    automq_version          = string
    kubernetes_cluster_id   = string
    node_pool_name          = string
    instance_type           = string
    zones                   = list(string)
    load_balancer_subnet_id = string
    wal_mode                = optional(string, "EBSWAL")

    # Provider 0.4.8 rejects a literal K8S type while the cluster ID is still unknown.
    deploy_type = optional(string, "K8S")
  })

  validation {
    condition     = var.instance.deploy_type == "K8S"
    error_message = "This Azure example requires a K8S deployment."
  }

  validation {
    condition     = length(var.instance.zones) == 3 && length(distinct(var.instance.zones)) == 3
    error_message = "Provide three distinct availability zones for the AKS node pool."
  }
}

resource "automq_kafka_instance" "demo" {
  environment_id = var.instance.environment_id
  name           = var.instance.name
  description    = "Azure managed three zone demo"
  version        = var.instance.automq_version

  compute_specs = {
    deploy_type         = var.instance.deploy_type
    pricing_mode        = "UsageBased"
    reserved_node_count = 3
    instance_types      = [var.instance.instance_type]

    kubernetes_cluster_id            = var.instance.kubernetes_cluster_id
    kubernetes_load_balancer_subnets = [var.instance.load_balancer_subnet_id]
    networks = [for zone in var.instance.zones : {
      zone    = zone
      subnets = [] # AKS workload zones come from the node pool.
    }]

    schedule_spec = yamlencode({
      affinity = {
        nodeAffinity = {
          requiredDuringSchedulingIgnoredDuringExecution = {
            nodeSelectorTerms = [{
              matchExpressions = [{
                key      = "kubernetes.azure.com/agentpool"
                operator = "In"
                values   = [var.instance.node_pool_name]
              }]
            }]
          }
        }
      }
      tolerations = [{
        key      = "dedicated"
        operator = "Equal"
        value    = "automq"
        effect   = "NoSchedule"
      }]
    })

    # Omit data_buckets, instance_role, and dns_zone for Control Plane management.
    # Do not supply the environment setup's customer-provided resource outputs.
    # The Control Plane also assigns the namespace and ServiceAccount.
  }

  features = {
    wal_mode = var.instance.wal_mode
    security = {
      authentication_methods   = ["sasl"]
      transit_encryption_modes = ["plaintext"]
    }
  }
}

output "instance_id" {
  value = automq_kafka_instance.demo.id
}

output "instance_status" {
  value = automq_kafka_instance.demo.status
}

output "endpoints" {
  value = automq_kafka_instance.demo.endpoints
}
