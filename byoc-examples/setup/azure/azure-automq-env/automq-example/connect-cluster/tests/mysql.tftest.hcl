# The two stages share the same in-memory test state. No live providers.
mock_provider "azurerm" {
  mock_data "azurerm_kubernetes_cluster" {
    defaults = {
      location            = "eastus"
      oidc_issuer_enabled = true
      oidc_issuer_url     = "https://issuer.example/"
      kube_config = [{
        host                   = "https://test-aks.example"
        cluster_ca_certificate = "dGVzdC1jYQ=="
      }]
      kube_admin_config = [{
        host                   = "https://admin-aks.example"
        cluster_ca_certificate = "ZmFrZS1jYQ=="
        client_certificate     = "ZmFrZS1jZXJ0"
        client_key             = "ZmFrZS1rZXk="
      }]
    }
  }
  mock_resource "azurerm_user_assigned_identity" {
    defaults = {
      id           = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/test/providers/Microsoft.ManagedIdentity/userAssignedIdentities/uai-test-connect"
      principal_id = "33333333-3333-3333-3333-333333333333"
      client_id    = "44444444-4444-4444-4444-444444444444"
    }
  }
}
mock_provider "kubernetes" {
  mock_data "kubernetes_secret_v1" {
    defaults = {
      data = { CDC_PASSWORD = "mock-secret-value" }
    }
  }
}
mock_provider "random" {}
mock_provider "automq" {
  mock_resource "automq_connect_cluster" {
    defaults = { id = "connect-cluster-test", state = "RUNNING" }
  }
  mock_resource "automq_connector" {
    defaults = { id = "conn-test", state = "RUNNING" }
  }
}

variables {
  aks_auth_mode = "admin"
  connect = {
    environment_id        = "env-example"
    kafka_instance_id     = "kf-example"
    name                  = "test-connect"
    version               = "5.4.0"
    plugin_version        = "3.1.2"
    worker_count          = 1
    worker_resource_spec  = "TIER1"
    kubernetes_cluster_id = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/test/providers/Microsoft.ContainerService/managedClusters/test-aks"
    node_pool_name        = "automq"
    namespace             = "connect-demo"
    service_account       = "connect-worker"
    ops_container_id      = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/test/providers/Microsoft.Storage/storageAccounts/demostorage/blobServices/default/containers/ops"
    blob_role_id          = "/subscriptions/11111111-1111-1111-1111-111111111111/providers/Microsoft.Authorization/roleDefinitions/22222222-2222-2222-2222-222222222222"
  }
  create_mysql_connector  = false
  kafka_bootstrap_servers = ""
  mysql_password          = null
  mysql_password_secret   = null
  mysql_hostname          = ""
  mysql_user              = "debezium"
  mysql_database          = "inventory"
  mysql_table             = "customers"
  topic_prefix            = "mysql-cdc"
  connector_name          = "mysql-cdc-demo"
  kafka_username          = "mysql-cdc-writer"
}

run "invalid_aks_auth_mode" {
  command = plan
  variables {
    aks_auth_mode = "unknown"
  }
  expect_failures = [var.aks_auth_mode]
}

run "azurecli_with_admin_available" {
  command = plan
  variables {
    aks_auth_mode = "azurecli"
  }
  assert {
    condition     = !local.use_aks_admin && local.aks_config.host == "https://test-aks.example"
    error_message = "Azure CLI mode must keep the caller's identity even when admin credentials are available."
  }
}

run "admin_without_aks_user_credentials" {
  command = plan
  override_data {
    target = data.azurerm_kubernetes_cluster.target
    values = {
      oidc_issuer_enabled = true
      oidc_issuer_url     = "https://issuer.example/"
      kube_config         = []
      kube_admin_config = [{
        host                   = "https://admin-aks.example"
        cluster_ca_certificate = "ZmFrZS1jYQ=="
        client_certificate     = "ZmFrZS1jZXJ0"
        client_key             = "ZmFrZS1rZXk="
      }]
    }
  }
  assert {
    condition     = local.use_aks_admin && local.aks_config.host == "https://admin-aks.example"
    error_message = "Admin mode must select the AKS admin endpoint without requiring cluster user credentials."
  }
}

run "missing_aks_admin_credentials" {
  command = plan
  override_data {
    target = data.azurerm_kubernetes_cluster.target
    values = {
      oidc_issuer_enabled = true
      oidc_issuer_url     = "https://issuer.example/"
      kube_admin_config   = []
      kube_config = [{
        host                   = "https://test-aks.example"
        cluster_ca_certificate = "dGVzdC1jYQ=="
      }]
    }
  }
  expect_failures = [data.azurerm_kubernetes_cluster.target]
}

run "missing_aks_admin_key" {
  command = plan
  override_data {
    target = data.azurerm_kubernetes_cluster.target
    values = {
      oidc_issuer_enabled = true
      oidc_issuer_url     = "https://issuer.example/"
      kube_admin_config = [{
        host                   = "https://admin-aks.example"
        cluster_ca_certificate = "ZmFrZS1jYQ=="
        client_certificate     = "ZmFrZS1jZXJ0"
        client_key             = ""
      }]
    }
  }
  expect_failures = [data.azurerm_kubernetes_cluster.target]
}

run "missing_aks_user_credentials" {
  command = plan
  variables {
    aks_auth_mode = "azurecli"
  }
  override_data {
    target = data.azurerm_kubernetes_cluster.target
    values = {
      oidc_issuer_enabled = true
      oidc_issuer_url     = "https://issuer.example/"
      kube_config         = []
    }
  }
  expect_failures = [data.azurerm_kubernetes_cluster.target]
}

run "missing_aks_oidc_issuer" {
  command = plan
  variables {
    aks_auth_mode = "azurecli"
  }
  override_data {
    target = data.azurerm_kubernetes_cluster.target
    values = {
      oidc_issuer_enabled = false
      oidc_issuer_url     = ""
      kube_config = [{
        host                   = "https://test-aks.example"
        cluster_ca_certificate = "dGVzdC1jYQ=="
      }]
    }
  }
  expect_failures = [data.azurerm_kubernetes_cluster.target]
}

run "preserve_identity_region_override" {
  command = plan
  variables {
    connect = merge(var.connect, { location = "westus2" })
  }
  assert {
    condition     = azurerm_user_assigned_identity.worker.location == "westus2"
    error_message = "An explicit location must override the AKS region for existing worker identities."
  }
}

run "initial_plan_with_secret" {
  command = plan
  variables {
    create_mysql_connector  = true
    mysql_hostname          = "mysql-cdc.mysql-demo.svc.cluster.local"
    kafka_bootstrap_servers = "private.example:9102"
    mysql_password_secret   = { namespace = "mysql-demo", name = "mysql-cdc-auth", key = "CDC_PASSWORD" }
  }

  assert {
    condition = (
      length(data.kubernetes_secret_v1.mysql) == 1 &&
      automq_connector.mysql[0].connector_config_sensitive["database.password"] == "mock-secret-value" &&
      output.mysql_data_topic == "mysql-cdc.inventory.customers"
    )
    error_message = "The first plan must supply the existing Secret value to the Connector without a separate password input."
  }
}

run "missing_secret_key" {
  command = plan
  variables {
    create_mysql_connector  = true
    mysql_hostname          = "source.example"
    kafka_bootstrap_servers = "private.example:9102"
    mysql_password_secret   = { namespace = "mysql-demo", name = "mysql-cdc-auth", key = "MISSING" }
  }
  expect_failures = [automq_kafka_topic.cdc]
}

run "cluster_only" {
  command = apply
  variables {
    mysql_password_secret = { namespace = "mysql-demo", name = "mysql-cdc-auth", key = "CDC_PASSWORD" }
  }
  assert {
    condition = (
      data.azurerm_kubernetes_cluster.target.name == "test-aks" &&
      data.azurerm_kubernetes_cluster.target.resource_group_name == "test" &&
      azurerm_user_assigned_identity.worker.location == "eastus" &&
      azurerm_federated_identity_credential.worker.issuer == "https://issuer.example/"
    )
    error_message = "Look up the selected AKS cluster by ARM ID and use its region and OIDC issuer for the worker identity."
  }
  assert {
    condition = (
      output.connect_cluster_state == "RUNNING" &&
      automq_connect_cluster.mysql.plugins[0].name == "debezium-mysql" &&
      length(data.automq_kafka_instance.cdc) == 0 &&
      length(data.kubernetes_secret_v1.mysql) == 0 &&
      length(random_password.kafka) == 0 &&
      length(automq_kafka_user.cdc) == 0 &&
      length(automq_kafka_topic.cdc) == 0 &&
      length(automq_kafka_acl.cdc) == 0 &&
      length(automq_connector.mysql) == 0 &&
      output.mysql_connector_id == null && output.mysql_data_topic == null
    )
    error_message = "Cluster-only deployment should work without a database or any CDC resources."
  }
}

run "missing_mysql_hostname" {
  command = plan
  variables {
    create_mysql_connector  = true
    mysql_password          = "test-only"
    kafka_bootstrap_servers = "private.example:9102"
  }
  expect_failures = [automq_kafka_topic.cdc]
}

run "missing_mysql_password" {
  command = plan
  variables {
    create_mysql_connector  = true
    mysql_hostname          = "source.example"
    kafka_bootstrap_servers = "private.example:9102"
  }
  expect_failures = [automq_kafka_topic.cdc]
}

run "missing_private_listener" {
  command = plan
  variables {
    create_mysql_connector = true
    mysql_hostname         = "source.example"
    mysql_password         = "test-only"
  }
  expect_failures = [automq_kafka_topic.cdc]
}

run "enable_cdc" {
  command = apply
  variables {
    create_mysql_connector  = true
    mysql_hostname          = "source.example"
    mysql_password          = "test-only"
    kafka_bootstrap_servers = "private.example:9102"
  }

  assert {
    condition = (
      automq_connector.mysql[0].connect_cluster_id == run.cluster_only.connect_cluster_id &&
      length(data.kubernetes_secret_v1.mysql) == 0 &&
      automq_connector.mysql[0].connector_config_sensitive["database.password"] == "test-only" &&
      output.mysql_connector_id == "conn-test" && output.mysql_connector_state == "RUNNING" &&
      output.mysql_data_topic == "mysql-cdc.inventory.customers" &&
      automq_kafka_topic.cdc[0].partition == 1 &&
      automq_connector.mysql[0].connector_config["table.include.list"] == "inventory\\.customers" &&
      automq_connector.mysql[0].connector_config["schema.history.internal.kafka.bootstrap.servers"] == "private.example:9102" &&
      automq_connector.mysql[0].kafka_cluster.security_protocol.sasl_mechanism == "SCRAM-SHA-512"
    )
    error_message = "The Connector must reuse the first cluster and select the private SASL endpoint."
  }

  assert {
    condition = (
      length(automq_kafka_acl.cdc) == 3 &&
      alltrue([for rule in automq_kafka_acl.cdc : rule.pattern_type == "LITERAL" && rule.principal == "User:mysql-cdc-writer"]) &&
      automq_kafka_acl.cdc["data"].operation_group == "PRODUCE" &&
      automq_kafka_acl.cdc["history"].resource_name == output.mysql_schema_history_topic &&
      automq_kafka_acl.cdc["history_group"].resource_name == automq_connector.mysql[0].connector_config["schema.history.internal.consumer.group.id"]
    )
    error_message = "Grant only the data topic, schema history and its recovery group."
  }
}

run "disable_cdc_preserves_workers" {
  command = plan
  assert {
    condition = (
      output.connect_cluster_id == run.cluster_only.connect_cluster_id &&
      output.mysql_connector_id == null && output.mysql_schema_history_topic == null &&
      length(automq_kafka_topic.cdc) == 0 && length(automq_kafka_acl.cdc) == 0 &&
      length(automq_kafka_user.cdc) == 0 && length(random_password.kafka) == 0
    )
    error_message = "Disabling CDC must leave the Connect Cluster intact."
  }
}
