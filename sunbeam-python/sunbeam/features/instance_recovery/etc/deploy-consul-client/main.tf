# Terraform manifest for deployment of Consul client
#
# SPDX-FileCopyrightText: 2024 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

terraform {
  required_providers {
    juju = {
      source  = "juju/juju"
      version = "= 2.3.1"
    }
  }
}

data "terraform_remote_state" "openstack" {
  backend = var.openstack-state-backend
  config  = var.openstack-state-config
}

module "consul-management" {
  count             = var.enable-consul-management ? 1 : 0
  source            = "./modules/consul-client"
  name              = "consul-client-management"
  base              = var.consul-base
  channel           = var.consul-channel
  revision          = var.consul-revision
  resource-configs  = merge(var.consul-config, lookup(var.consul-config-map, "consul-management", {}))
  endpoint-bindings = lookup(var.consul-endpoint-bindings-map, "consul-management", [])

  principal-application            = var.principal-application
  principal-application-model-uuid = var.principal-application-model-uuid

  consul-cluster-offer-url = try(data.terraform_remote_state.openstack.outputs.consul-management-cluster-offer-url, null)
}

module "consul-tenant" {
  count             = var.enable-consul-tenant ? 1 : 0
  source            = "./modules/consul-client"
  name              = "consul-client-tenant"
  base              = var.consul-base
  channel           = var.consul-channel
  revision          = var.consul-revision
  resource-configs  = merge(var.consul-config, lookup(var.consul-config-map, "consul-tenant", {}))
  endpoint-bindings = lookup(var.consul-endpoint-bindings-map, "consul-tenant", [])

  principal-application            = var.principal-application
  principal-application-model-uuid = var.principal-application-model-uuid

  consul-cluster-offer-url = try(data.terraform_remote_state.openstack.outputs.consul-tenant-cluster-offer-url, null)
}

module "consul-storage" {
  count             = var.enable-consul-storage ? 1 : 0
  source            = "./modules/consul-client"
  name              = "consul-client-storage"
  base              = var.consul-base
  channel           = var.consul-channel
  revision          = var.consul-revision
  resource-configs  = merge(var.consul-config, lookup(var.consul-config-map, "consul-storage", {}))
  endpoint-bindings = lookup(var.consul-endpoint-bindings-map, "consul-storage", [])

  principal-application            = var.principal-application
  principal-application-model-uuid = var.principal-application-model-uuid

  consul-cluster-offer-url = try(data.terraform_remote_state.openstack.outputs.consul-storage-cluster-offer-url, null)
}
