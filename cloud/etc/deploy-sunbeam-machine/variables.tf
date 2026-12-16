# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

variable "machine_ids" {
  description = "List of machine ids to include"
  type        = list(string)
  default     = []
}

variable "charm_channel" {
  description = "Charm channel to deploy sunbeam-machine charm from"
  type        = string
  default     = "2026.2/beta"
}

variable "charm_revision" {
  description = "Charm channel revision to deploy sunbeam-machine charm from"
  type        = number
  default     = null
}

variable "charm_config" {
  description = "Charm config to deploy sunbeam-machine charm from"
  type        = map(string)
  default     = {}
}

variable "machine_model_uuid" {
  description = "UUID of Juju model to use for deployment"
  type        = string
}

variable "endpoint_bindings" {
  description = "Endpoint bindings for sunbeam-machine"
  type        = set(map(string))
  default     = null
}

variable "charm_epa_orchestrator_channel" {
  description = "Operator channel for epa-orchestrator deployment"
  type        = string
  default     = "2026.2/beta"
}

variable "charm_epa_orchestrator_revision" {
  description = "Operator revision for epa-orchestrator deployment"
  type        = number
  default     = null
}

variable "charm_epa_orchestrator_config" {
  description = "Operator config for epa-orchestrator deployment"
  type        = map(string)
  default     = {}
}

variable "epa_orchestrator_endpoint_bindings" {
  description = "Endpoint bindings for epa-orchestrator"
  type        = set(map(string))
  default     = null
}

variable "charm_base" {
  description = "Ubuntu base of the target Juju machines"
  type        = string
  default     = "ubuntu@26.04"
}

variable "charm_chrony_client_channel" {
  description = "Operator channel for chrony-client deployment"
  type        = string
  default     = "latest/stable"
}

variable "charm_chrony_client_revision" {
  description = "Operator revision for chrony-client deployment"
  type        = number
  default     = null
}

variable "chrony_ntp_sources" {
  description = "chrony-client sources built from core.config.ntp-servers; null keeps the charm defaults"
  type        = string
  default     = null
  nullable    = true
}

variable "charm_chrony_client_config" {
  description = "Operator config for chrony-client deployment"
  type        = map(string)
  default     = {}
}
