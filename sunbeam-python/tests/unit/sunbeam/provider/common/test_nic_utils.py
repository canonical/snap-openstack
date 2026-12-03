# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import base64
import gzip
import json
from unittest import mock

from sunbeam.provider.common import nic_utils


def _gzipped_b64(payload) -> str:
    """Build the base64-encoded gzip blob the list-nics action reports."""
    return base64.b64encode(gzip.compress(json.dumps(payload).encode())).decode()


NICS_PAYLOAD = {
    "nics": [
        {
            "name": "ens1f0",
            "pci_address": "0000:41:00.0",
            "vendor_id": "0x15b3",
            "product_id": "0x101e",
        }
    ],
    "candidates": ["ens1f0"],
}


class TestDecodeJsonResult:
    def test_plain_result_is_parsed(self):
        result = nic_utils._decode_json_result({"result": json.dumps(NICS_PAYLOAD)})
        assert result == NICS_PAYLOAD

    def test_gzipped_result_takes_precedence_over_plain(self):
        action_result = {
            "result": "SHOULD_BE_IGNORED",
            "result-gz": _gzipped_b64(NICS_PAYLOAD),
        }
        assert nic_utils._decode_json_result(action_result) == NICS_PAYLOAD


class TestFetchNicsGzipped:
    def _client(self, machineid=42):
        client = mock.Mock()
        client.cluster.get_node_info.return_value = {"machineid": machineid}
        return client

    def test_fetch_nics_returns_plain_result_when_not_gzipped(self):
        client = self._client()
        jhelper = mock.Mock()
        jhelper.get_unit_from_machine.return_value = "openstack-hypervisor/0"
        jhelper.run_action.return_value = {"result": json.dumps(NICS_PAYLOAD)}

        assert (
            nic_utils.fetch_nics(client, "compute-1", jhelper, "model") == NICS_PAYLOAD
        )

        client.cluster.get_node_info.assert_called_once_with("compute-1")
        jhelper.get_unit_from_machine.assert_called_once_with(
            "openstack-hypervisor", "42", "model"
        )
        jhelper.run_action.assert_called_once_with(
            "openstack-hypervisor/0", "model", "list-nics"
        )

    def test_fetch_nics_decodes_gzipped_result(self):
        client = self._client()
        jhelper = mock.Mock()
        jhelper.get_unit_from_machine.return_value = "openstack-hypervisor/0"
        jhelper.run_action.return_value = {
            "result": "TOO_LARGE_PLACEHOLDER",
            "result-gz": _gzipped_b64(NICS_PAYLOAD),
        }

        assert (
            nic_utils.fetch_nics(client, "compute-1", jhelper, "model") == NICS_PAYLOAD
        )

        jhelper.run_action.assert_called_once_with(
            "openstack-hypervisor/0", "model", "list-nics"
        )

    def test_fetch_nics_from_subordinate_decodes_gzipped_result(self):
        client = self._client(machineid=7)
        jhelper = mock.Mock()
        jhelper.get_unit_from_machine.return_value = "openstack-hypervisor/2"
        jhelper.run_action.return_value = {"result-gz": _gzipped_b64(NICS_PAYLOAD)}

        with mock.patch.object(nic_utils, "JujuStepHelper") as step_cls:
            step_cls.return_value.find_subordinate_unit_for.return_value = (
                "openstack-hypervisor/2:openstack-hypervisor-network-sriov"
            )
            assert (
                nic_utils.fetch_nics_from_subordinate(
                    client,
                    "compute-1",
                    jhelper,
                    "model",
                    "openstack-hypervisor",
                    "sriov",
                )
                == NICS_PAYLOAD
            )

        jhelper.get_unit_from_machine.assert_called_once_with(
            "openstack-hypervisor", "7", "model"
        )
        jhelper.run_action.assert_called_once_with(
            "openstack-hypervisor/2:openstack-hypervisor-network-sriov",
            "model",
            "list-nics",
        )


class TestAllowedlistRemoteManagedVf:
    def _vf(self, pci_address="0000:41:00.3", vendor="0x15b3", product="0x101e"):
        return {
            "name": "ens1f0v0",
            "pci_address": pci_address,
            "vendor_id": vendor,
            "product_id": product,
            "pf_pci_address": "0000:41:00.0",
            "sriov_available": False,
        }

    def test_builds_remote_managed_spec_with_address_and_null_physnet(self):
        pci_allowedlist: list[dict] = []
        excluded_devices: dict[str, list] = {}

        nic_utils.record_remote_managed_vf(
            "compute-1", self._vf(), pci_allowedlist, excluded_devices, "physnet1"
        )

        assert pci_allowedlist == [
            {
                "address": "0000:41:00.3",
                "vendor_id": "15b3",
                "product_id": "101e",
                "physical_network": None,
                "remote_managed": "true",
            }
        ]

    def test_keeps_one_spec_per_vf_address(self):
        pci_allowedlist: list[dict] = []
        excluded_devices: dict[str, list] = {}

        for func in (3, 4, 5, 6):
            nic_utils.record_remote_managed_vf(
                "compute-1",
                self._vf(pci_address=f"0000:41:00.{func}"),
                pci_allowedlist,
                excluded_devices,
                "physnet1",
            )

        assert [spec["address"] for spec in pci_allowedlist] == [
            "0000:41:00.3",
            "0000:41:00.4",
            "0000:41:00.5",
            "0000:41:00.6",
        ]

    def test_ignores_maas_physnet_for_remote_managed_vfs(self):
        pci_allowedlist: list[dict] = []
        excluded_devices: dict[str, list] = {}

        nic_utils.record_remote_managed_vf(
            "compute-1", self._vf(), pci_allowedlist, excluded_devices, "physnet1"
        )

        assert pci_allowedlist[0]["physical_network"] is None

    def test_removes_vf_from_exclusion_list(self):
        pci_allowedlist: list[dict] = []
        excluded_devices: dict[str, list] = {"compute-1": ["0000:41:00.3"]}

        nic_utils.record_remote_managed_vf(
            "compute-1", self._vf(), pci_allowedlist, excluded_devices, "physnet1"
        )

        assert "0000:41:00.3" not in excluded_devices["compute-1"]
