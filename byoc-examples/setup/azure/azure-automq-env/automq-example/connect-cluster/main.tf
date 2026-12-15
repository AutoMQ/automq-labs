terraform {
  required_version = ">= 1.5"

  required_providers {
    automq = {
      source  = "automq/automq"
      version = "= 0.4.8"
    }
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.16.0"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 3.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
}

variable "aks_auth_mode" {
  description = "Use admin for AKS local administrator credentials or azurecli for Microsoft Entra authentication via kubelogin."
  type        = string
  # Existing deployments keep their Azure CLI identity unless they opt in to admin.
  default  = "azurecli"
  nullable = false

  validation {
    condition     = contains(["admin", "azurecli"], var.aks_auth_mode)
    error_message = "Set aks_auth_mode to \"admin\" or \"azurecli\"."
  }
}

variable "connect" {
  description = "Settings for a Connect Cluster backed by an existing AutoMQ Kafka instance on AKS."
  type = object({
    environment_id        = string
    kafka_instance_id     = string
    name                  = string
    version               = string
    plugin_version        = string
    worker_count          = number
    worker_resource_spec  = string
    kubernetes_cluster_id = string
    location              = optional(string)
    node_pool_name        = string
    namespace             = string
    service_account       = string
    ops_container_id      = string
    blob_role_id          = string
  })

  validation {
    condition     = can(regex("^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft.ContainerService/managedClusters/[^/]+$", var.connect.kubernetes_cluster_id))
    error_message = "Set kubernetes_cluster_id to the full AKS ARM resource ID."
  }
}

locals {
  use_aks_admin       = var.aks_auth_mode == "admin"
  aks_id_parts        = split("/", var.connect.kubernetes_cluster_id)
  aks_name            = local.aks_id_parts[8]
  resource_group_name = local.aks_id_parts[4]
}

provider "automq" {}

provider "azurerm" {
  subscription_id                 = local.aks_id_parts[2]
  resource_provider_registrations = "none"
  features {}
}

# AKS is provisioned by the environment stack before this example runs.
data "azurerm_kubernetes_cluster" "target" {
  name                = local.aks_name
  resource_group_name = local.resource_group_name

  lifecycle {
    postcondition {
      condition = !local.use_aks_admin || try(
        startswith(self.kube_admin_config[0].host, "https://") &&
        alltrue([for value in [
          self.kube_admin_config[0].cluster_ca_certificate,
          self.kube_admin_config[0].client_certificate,
          self.kube_admin_config[0].client_key,
        ] : length(trimspace(base64decode(value))) > 0]),
        false
      )
      error_message = "AKS admin credentials are unavailable. Check that local accounts are enabled and the Terraform identity can list cluster admin credentials, or set aks_auth_mode to \"azurecli\" to use Microsoft Entra authentication."
    }
    postcondition {
      condition = local.use_aks_admin || try(
        startswith(self.kube_config[0].host, "https://") &&
        length(trimspace(base64decode(self.kube_config[0].cluster_ca_certificate))) > 0,
        false
      )
      error_message = "AKS did not return the API endpoint and CA. Check that the Terraform identity can list cluster user credentials on the selected AKS cluster."
    }
    postcondition {
      condition     = self.oidc_issuer_enabled && try(startswith(self.oidc_issuer_url, "https://"), false)
      error_message = "Enable the OIDC issuer and Workload Identity on the selected AKS cluster before creating Connect workers."
    }
  }
}

locals {
  aks_config = (local.use_aks_admin
    ? data.azurerm_kubernetes_cluster.target.kube_admin_config
    : data.azurerm_kubernetes_cluster.target.kube_config
  )[0]
}

provider "kubernetes" {
  host                   = local.aks_config.host
  cluster_ca_certificate = base64decode(local.aks_config.cluster_ca_certificate)
  client_certificate     = local.use_aks_admin ? base64decode(local.aks_config.client_certificate) : null
  client_key             = local.use_aks_admin ? base64decode(local.aks_config.client_key) : null

  dynamic "exec" {
    for_each = local.use_aks_admin ? [] : [1]
    content {
      api_version = "client.authentication.k8s.io/v1beta1"
      command     = "kubelogin"
      args = [
        "get-token", "--login", "azurecli",
        "--subscription", local.aks_id_parts[2],
        # Microsoft Entra server application ID shared by AKS clusters.
        "--server-id", "6dae42f8-4368-4678-94ff-3960e28e3630",
      ]
    }
  }
}

resource "automq_connect_cluster" "mysql" {
  depends_on = [
    azurerm_federated_identity_credential.worker,
    azurerm_role_assignment.worker_ops,
  ]

  environment_id = var.connect.environment_id
  name           = var.connect.name
  version        = var.connect.version
  description    = "Connect workers for Debezium MySQL on AKS"

  kafka_cluster = {
    kafka_instance_id = var.connect.kafka_instance_id
  }

  plugins = [{
    name    = "debezium-mysql"
    version = var.connect.plugin_version
  }]

  # Match the JSON records in the Labs MySQL CDC example.
  worker_config = {
    "key.converter.schemas.enable"   = "false"
    "value.converter.schemas.enable" = "false"
  }

  capacity = {
    type = "provisioned"
    provisioned = {
      worker_count         = var.connect.worker_count
      worker_resource_spec = var.connect.worker_resource_spec
    }
  }

  compute = {
    type     = "k8s"
    iam_role = azurerm_user_assigned_identity.worker.id
    kubernetes = {
      cluster_id      = var.connect.kubernetes_cluster_id
      namespace       = kubernetes_namespace_v1.connect.metadata[0].name
      service_account = kubernetes_service_account_v1.worker.metadata[0].name

      # Match the YAML formatting returned by AutoMQ provider 0.4.8.
      scheduling_spec = trimspace(<<-YAML
        nodeSelector:
            kubernetes.azure.com/agentpool: ${var.connect.node_pool_name}
        tolerations:
            - effect: NoSchedule
              key: dedicated
              operator: Equal
              value: automq
      YAML
      )
    }
  }
}

output "connect_cluster_id" {
  value = automq_connect_cluster.mysql.id
}

output "connect_cluster_state" {
  value = automq_connect_cluster.mysql.state
}

output "kafka_connect_version" {
  value = automq_connect_cluster.mysql.kafka_connect_version
}

# Enable CDC on the initial apply or add it to an existing Connect Cluster.
variable "create_mysql_connector" {
  description = "Create the MySQL Source Connector, data topic and Kafka credentials. Turning this off deletes those resources."
  type        = bool
  default     = false
  nullable    = false
}

variable "mysql_hostname" {
  type     = string
  default  = ""
  nullable = false
}

variable "mysql_port" {
  type     = number
  default  = 3306
  nullable = false
  validation {
    condition     = var.mysql_port >= 1 && var.mysql_port <= 65535 && floor(var.mysql_port) == var.mysql_port
    error_message = "mysql_port must be an integer between 1 and 65535."
  }
}

variable "mysql_user" {
  type     = string
  default  = "debezium"
  nullable = false
}

variable "mysql_password" {
  description = "Supply TF_VAR_mysql_password when mysql_password_secret is not set."
  type        = string
  sensitive   = true
  default     = null
}

variable "mysql_password_secret" {
  description = "Existing Kubernetes Secret containing the MySQL CDC password. Takes precedence over mysql_password."
  type = object({
    namespace = string
    name      = string
    key       = string
  })
  default = null
}

data "kubernetes_secret_v1" "mysql" {
  count = var.create_mysql_connector && var.mysql_password_secret != null ? 1 : 0

  metadata {
    namespace = var.mysql_password_secret.namespace
    name      = var.mysql_password_secret.name
  }
}

variable "mysql_database" {
  type     = string
  default  = "inventory"
  nullable = false
  validation {
    condition     = can(regex("^[A-Za-z0-9_]+$", var.mysql_database))
    error_message = "Use a simple database name with letters, digits or underscores."
  }
}

variable "mysql_table" {
  type     = string
  default  = "customers"
  nullable = false
  validation {
    condition     = can(regex("^[A-Za-z0-9_]+$", var.mysql_table))
    error_message = "Use a simple table name with letters, digits or underscores."
  }
}

variable "mysql_server_id" {
  description = "Unique replication client ID, distinct from the MySQL server and other clients."
  type        = number
  default     = 184054
  nullable    = false
  validation {
    condition     = var.mysql_server_id >= 1 && var.mysql_server_id <= 4294967295 && floor(var.mysql_server_id) == var.mysql_server_id
    error_message = "mysql_server_id must be an integer between 1 and 4294967295."
  }
}

variable "connector_name" {
  type     = string
  default  = "mysql-cdc-demo"
  nullable = false
}

variable "topic_prefix" {
  type     = string
  default  = "mysql-cdc"
  nullable = false
}

variable "kafka_username" {
  type     = string
  default  = "mysql-cdc-writer"
  nullable = false
  validation {
    condition     = can(regex("^[A-Za-z0-9_-]{4,64}$", var.kafka_username))
    error_message = "Use 4 to 64 letters, digits, underscores or hyphens for the Kafka username."
  }
}

variable "kafka_bootstrap_servers" {
  description = "Optional private SASL_PLAINTEXT bootstrap address for schema history when endpoint selection is ambiguous."
  type        = string
  default     = ""
  nullable    = false
}

# Discover the endpoint for the Worker's Kafka instance unless explicitly supplied.
data "automq_kafka_instance" "cdc" {
  count = var.create_mysql_connector && trimspace(var.kafka_bootstrap_servers) == "" ? 1 : 0

  environment_id = var.connect.environment_id
  id             = var.connect.kafka_instance_id
}

locals {
  mysql_password = var.mysql_password_secret == null ? var.mysql_password : try(
    data.kubernetes_secret_v1.mysql[0].data[var.mysql_password_secret.key], null
  )
  discovered_endpoints = distinct([
    for endpoint in flatten(data.automq_kafka_instance.cdc[*].endpoints) : trimspace(endpoint.bootstrap_servers)
    if try(
      contains(["VPC", "PRIVATE"], upper(endpoint.network_type)) &&
      upper(endpoint.protocol) == local.protocol &&
      trimspace(endpoint.bootstrap_servers) != "",
      false
    )
  ])
  bootstrap_servers = (
    trimspace(var.kafka_bootstrap_servers) != ""
    ? trimspace(var.kafka_bootstrap_servers)
    : try(one(local.discovered_endpoints), null)
  )
  data_topic    = "${var.topic_prefix}.${var.mysql_database}.${var.mysql_table}"
  history_topic = "schema-history.${var.connector_name}"
  history_group = "${var.connector_name}-history"
  protocol      = "SASL_PLAINTEXT"
  mechanism     = "SCRAM-SHA-512"
  history_jaas = var.create_mysql_connector ? format(
    "org.apache.kafka.common.security.scram.ScramLoginModule required username=\"%s\" password=\"%s\";",
    automq_kafka_user.cdc[0].username, random_password.kafka[0].result
  ) : null
}

resource "automq_kafka_topic" "cdc" {
  count      = var.create_mysql_connector ? 1 : 0
  depends_on = [automq_connect_cluster.mysql]

  environment_id    = var.connect.environment_id
  kafka_instance_id = var.connect.kafka_instance_id
  name              = local.data_topic
  partition         = 1

  lifecycle {
    precondition {
      condition     = trimspace(var.mysql_hostname) != "" && trimspace(var.mysql_user) != "" && try(length(local.mysql_password) > 0, false)
      error_message = "Set mysql_hostname, mysql_user and a non-empty password via mysql_password_secret or TF_VAR_mysql_password."
    }
    precondition {
      condition     = local.bootstrap_servers != null
      error_message = "Expected one private SASL_PLAINTEXT listener. Set kafka_bootstrap_servers to the private address for this Kafka instance."
    }
  }
}

# Persist a generated password in state. Alphanumeric values are safe in the JAAS string.
resource "random_password" "kafka" {
  count   = var.create_mysql_connector ? 1 : 0
  length  = 32
  special = false

  min_lower   = 1
  min_upper   = 1
  min_numeric = 1
}

resource "automq_kafka_user" "cdc" {
  count      = var.create_mysql_connector ? 1 : 0
  depends_on = [automq_connect_cluster.mysql]

  environment_id    = var.connect.environment_id
  kafka_instance_id = var.connect.kafka_instance_id
  username          = var.kafka_username
  password          = random_password.kafka[0].result
}

resource "automq_kafka_acl" "cdc" {
  for_each = var.create_mysql_connector ? {
    data          = { type = "TOPIC", name = automq_kafka_topic.cdc[0].name, operation = "PRODUCE" }
    history       = { type = "TOPIC", name = local.history_topic, operation = "ALL" }
    history_group = { type = "GROUP", name = local.history_group, operation = "ALL" }
  } : {}

  environment_id    = var.connect.environment_id
  kafka_instance_id = var.connect.kafka_instance_id
  principal         = "User:${automq_kafka_user.cdc[0].username}"
  resource_type     = each.value.type
  resource_name     = each.value.name
  pattern_type      = "LITERAL"
  operation_group   = each.value.operation
  permission        = "ALLOW"
}

resource "automq_connector" "mysql" {
  count      = var.create_mysql_connector ? 1 : 0
  depends_on = [automq_kafka_acl.cdc]

  environment_id     = var.connect.environment_id
  connect_cluster_id = automq_connect_cluster.mysql.id
  name               = var.connector_name
  connector_class    = "io.debezium.connector.mysql.MySqlConnector"
  task_count         = 1

  kafka_cluster = {
    security_protocol = {
      protocol       = local.protocol
      sasl_mechanism = local.mechanism
      username       = automq_kafka_user.cdc[0].username
      password       = random_password.kafka[0].result
    }
  }

  connector_config = {
    "database.hostname"      = var.mysql_hostname
    "database.port"          = tostring(var.mysql_port)
    "database.user"          = var.mysql_user
    "database.server.id"     = tostring(var.mysql_server_id)
    "database.ssl.mode"      = "required"
    "database.include.list"  = var.mysql_database
    "table.include.list"     = "${var.mysql_database}\\.${var.mysql_table}"
    "topic.prefix"           = var.topic_prefix
    "snapshot.mode"          = "initial"
    "include.schema.changes" = "false"

    # Debezium uses separate clients for schema history and creates the history
    # topic with its own retention settings. Pin the recovery group for its ACL.
    "schema.history.internal.kafka.bootstrap.servers"        = local.bootstrap_servers
    "schema.history.internal.kafka.topic"                    = local.history_topic
    "schema.history.internal.consumer.group.id"              = local.history_group
    "schema.history.internal.producer.security.protocol"     = local.protocol
    "schema.history.internal.consumer.security.protocol"     = local.protocol
    "schema.history.internal.producer.sasl.mechanism"        = local.mechanism
    "schema.history.internal.consumer.sasl.mechanism"        = local.mechanism
    "schema.history.internal.store.only.captured.tables.ddl" = "true"
  }

  connector_config_sensitive = {
    "database.password"                                 = local.mysql_password
    "schema.history.internal.producer.sasl.jaas.config" = local.history_jaas
    "schema.history.internal.consumer.sasl.jaas.config" = local.history_jaas
  }

  timeouts = {
    create = "30m"
    update = "30m"
    delete = "10m"
  }
}

output "mysql_connector_id" {
  value = one(automq_connector.mysql[*].id)
}

output "mysql_connector_state" {
  value = one(automq_connector.mysql[*].state)
}

output "mysql_data_topic" {
  value = one(automq_kafka_topic.cdc[*].name)
}

output "mysql_schema_history_topic" {
  description = "Debezium creates and manages the schema history topic."
  value       = var.create_mysql_connector ? local.history_topic : null
}
