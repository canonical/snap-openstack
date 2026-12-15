# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

variable "machine_ids" {
  description = "List of machine ids to include"
  type        = list(string)
  default     = []
}

variable "snap_channel" {
  description = "Snap channel to deploy openstack-hypervisor snap from"
  type        = string
  default     = "2026.2/beta"
}

variable "charm_channel" {
  description = "Charm channel to deploy openstack-hypervisor charm from"
  type        = string
  default     = "2026.2/beta"
}

variable "charm_revision" {
  description = "Charm channel revision to deploy openstack-hypervisor charm from"
  type        = number
  default     = null
}

variable "charm_config" {
  description = "Charm config to deploy openstack-hypervisor charm from"
  type        = map(string)
  default     = {}
}

variable "machine_model_uuid" {
  description = "UUID of Juju model to use for deployment"
  type        = string
}

variable "endpoint_bindings" {
  description = "Endpoint bindings for openstack-hypervisor"
  type        = set(map(string))
  default     = null
}

# Mandatory relation, no defaults
variable "rabbitmq-offer-url" {
  description = "Offer URL for openstack rabbitmq"
  type        = string
}

# Mandatory relation, no defaults
variable "keystone-offer-url" {
  description = "Offer URL for openstack keystone identity-credentials relation"
  type        = string
}

variable "cert-distributor-offer-url" {
  description = "Offer URL for openstack keystone certificate-transfer relation"
  type        = string
  default     = null
}

variable "ca-offer-url" {
  description = "Offer URL for Certificates"
  type        = string
  default     = null
}

variable "ceilometer-offer-url" {
  description = "Offer URL for openstack ceilometer"
  type        = string
  default     = null
}

variable "cinder-volume-ceph-application-name" {
  description = "Name for cinder-volume-ceph application"
  type        = string
  default     = null
}

# Mandatory relation, no defaults
variable "nova-offer-url" {
  description = "Offer URL for openstack nova"
  type        = string
}

variable "masakari-offer-url" {
  description = "Offer URL for openstack masakari"
  type        = string
  default     = null
}

variable "barbican-offer-url" {
  description = "Offer URL for openstack barbican"
  type        = string
  default     = null
}

variable "vault-kv-offer-url" {
  description = "Offer URL for the external vault-k8s vault-kv relation"
  type        = string
  default     = null
}

variable "vault-kv-offering-controller" {
  description = "Controller hosting a remote vault-kv offer, if any"
  type        = string
  default     = null
}

variable "vaultlocker-charm-channel" {
  description = "Charm channel for the vaultlocker subordinate"
  type        = string
  default     = "latest/edge"
}

variable "vaultlocker-charm-config" {
  description = "Charm config for the vaultlocker subordinate"
  type        = map(string)
  default     = {}
}

variable "vaultlocker-snap-channel" {
  description = "Snap channel for the vaultlocker"
  type        = string
  default     = "latest/edge"
}

variable "charm_base" {
  description = "Ubuntu base of the target Juju machines"
  type        = string
  default     = "ubuntu@26.04"
}
