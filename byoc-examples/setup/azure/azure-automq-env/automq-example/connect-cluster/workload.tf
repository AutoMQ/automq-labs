resource "azurerm_user_assigned_identity" "worker" {
  name                = "uai-${var.connect.name}"
  resource_group_name = local.resource_group_name
  location            = coalesce(var.connect.location, data.azurerm_kubernetes_cluster.target.location)
}

# Reuse the Labs blob data role, scoped only to the Ops container.
resource "azurerm_role_assignment" "worker_ops" {
  scope              = var.connect.ops_container_id
  role_definition_id = var.connect.blob_role_id
  principal_id       = azurerm_user_assigned_identity.worker.principal_id
  principal_type     = "ServicePrincipal"
}

resource "kubernetes_namespace_v1" "connect" {
  metadata {
    name = var.connect.namespace
  }
}

resource "kubernetes_service_account_v1" "worker" {
  metadata {
    name      = var.connect.service_account
    namespace = kubernetes_namespace_v1.connect.metadata[0].name
    annotations = {
      "azure.workload.identity/client-id" = azurerm_user_assigned_identity.worker.client_id
    }
  }
}

resource "azurerm_federated_identity_credential" "worker" {
  name                      = "fic-${var.connect.name}"
  user_assigned_identity_id = azurerm_user_assigned_identity.worker.id
  audience                  = ["api://AzureADTokenExchange"]
  issuer                    = data.azurerm_kubernetes_cluster.target.oidc_issuer_url
  subject                   = "system:serviceaccount:${kubernetes_namespace_v1.connect.metadata[0].name}:${kubernetes_service_account_v1.worker.metadata[0].name}"
}
