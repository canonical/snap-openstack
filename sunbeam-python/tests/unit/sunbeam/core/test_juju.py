# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import dataclasses
import json
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import jubilant
import pytest
import yaml

import sunbeam.core.juju as jujulib

kubeconfig_yaml = """
apiVersion: v1
clusters:
- cluster:
    certificate-authority-data: LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCk1JSUREekNDQWZlZ0F3SUJBZ0lVSDh2MmtKZDE0TEs4VWIrM1RmUGVUY21pMWNrd0RRWUpLb1pJaHZjTkFRRUwKQlFBd0Z6RVZNQk1HQTFVRUF3d01NVEF1TVRVeUxqRTRNeTR4TUI0WERUSXpNRFF3TkRBMU1Ua3lOVm9YRFRNegpNRFF3TVRBMU1Ua3lOVm93RnpFVk1CTUdBMVVFQXd3TU1UQXVNVFV5TGpFNE15NHhNSUlCSWpBTkJna3Foa2lHCjl3MEJBUUVGQUFPQ0FROEFNSUlCQ2dLQ0FRRUF4RWkwVFhldmJYNFNvZ2VsRW16T0NQU2tYNHloOURCVGd6WFEKQkdJQTF4TDFwZ09mRkNMNzZYSlROSU4rYUNPT1BoVGp6dXoyR3dpR05pMHVBdnZyUGVrN0p0cEliUjg4YjRSQQpZUTRtMTllMU5zVjdwZ2pHL0JEQzVza1dycVpoZTR5ZTZoOXI2OXpKb1l5NEE4eFZLb1MvdElBZkdSejZvaS9uCndpY0ZzKzQyc29icm92MFdyUm5KbFV4eisyVHB2TFA1TW40eUExZHpGV0RLMTVCemVHa1YyYTVDeHBqcFBBTE4KVzUwVWlvSittbHBmTmwvYzZKWmFaZDR4S1NxclppU2dCY3BOQlhvWjJYVHpDOVNJTFF5RGZpZUpVNWxOcEIwSgpvSUphT0UvOTNseGp1bUdsSlRLSS9ucmpYM241UDFyaFFlWTNxV2p5S21ZNlFucjRqUUlEQVFBQm8xTXdVVEFkCkJnTlZIUTRFRmdRVU0yVTBMSTZtcGFaOTVkTnlIRGs1ZlZCck5ISXdId1lEVlIwakJCZ3dGb0FVTTJVMExJNm0KcGFaOTVkTnlIRGs1ZlZCck5ISXdEd1lEVlIwVEFRSC9CQVV3QXdFQi96QU5CZ2txaGtpRzl3MEJBUXNGQUFPQwpBUUVBZzZITWk4eTQrSENrOCtlb1FuamlmOHd4MytHVDZFNk02SWdRWWRvSFJjYXNYZ0JWLzd6OVRHQnpNeG1aCmdrL0Fnc08yQitLUFh3NmdQZU1GL1JLMjhGNlovK0FjYWMzdUtjT1N1WUJiL2lRKzI1cU9BazZaTStoSTVxMWQKUm1uVzBIQmpzNmg1bVlDODJrSVcrWStEYWN5bUx3OTF3S2ptTXlvMnh4OTBRb0IvWnBSVUxiNjVvWmlkcHZEawpOMStleFg4QmhIeE85S0lhMFFvcThVWFdLTjN4anZRb1pVanFieXY1VWFvcjBwbWpKT1NLKzJLMllRSk9FbUxaCkFDdEtzUDNpaU1UTlRXYUpxVjdWUVZaL3dRUVdsQ1h3VFp3WGlicXk0Z0kwb3JrcVNha0gzVFZMblVrRlFKU24KUi8waU1RRVFzQW5kajZBcVhlQml3ZG5aSGc9PQotLS0tLUVORCBDRVJUSUZJQ0FURS0tLS0tCg==  # noqa: E501
    server: https://10.5.1.180:16443
  name: k8s-cluster
contexts:
- context:
    cluster: k8s-cluster
    user: admin
  name: k8s
current-context: k8s
kind: Config
preferences: {}
users:
- name: admin
  user:
    token: FAKETOKEN
"""

kubeconfig_clientcertificate_yaml = """
apiVersion: v1
clusters:
- cluster:
    certificate-authority-data: LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCk1JSUREekNDQWZlZ0F3SUJBZ0lVSDh2MmtKZDE0TEs4VWIrM1RmUGVUY21pMWNrd0RRWUpLb1pJaHZjTkFRRUwKQlFBd0Z6RVZNQk1HQTFVRUF3d01NVEF1TVRVeUxqRTRNeTR4TUI0WERUSXpNRFF3TkRBMU1Ua3lOVm9YRFRNegpNRFF3TVRBMU1Ua3lOVm93RnpFVk1CTUdBMVVFQXd3TU1UQXVNVFV5TGpFNE15NHhNSUlCSWpBTkJna3Foa2lHCjl3MEJBUUVGQUFPQ0FROEFNSUlCQ2dLQ0FRRUF4RWkwVFhldmJYNFNvZ2VsRW16T0NQU2tYNHloOURCVGd6WFEKQkdJQTF4TDFwZ09mRkNMNzZYSlROSU4rYUNPT1BoVGp6dXoyR3dpR05pMHVBdnZyUGVrN0p0cEliUjg4YjRSQQpZUTRtMTllMU5zVjdwZ2pHL0JEQzVza1dycVpoZTR5ZTZoOXI2OXpKb1l5NEE4eFZLb1MvdElBZkdSejZvaS9uCndpY0ZzKzQyc29icm92MFdyUm5KbFV4eisyVHB2TFA1TW40eUExZHpGV0RLMTVCemVHa1YyYTVDeHBqcFBBTE4KVzUwVWlvSittbHBmTmwvYzZKWmFaZDR4S1NxclppU2dCY3BOQlhvWjJYVHpDOVNJTFF5RGZpZUpVNWxOcEIwSgpvSUphT0UvOTNseGp1bUdsSlRLSS9ucmpYM241UDFyaFFlWTNxV2p5S21ZNlFucjRqUUlEQVFBQm8xTXdVVEFkCkJnTlZIUTRFRmdRVU0yVTBMSTZtcGFaOTVkTnlIRGs1ZlZCck5ISXdId1lEVlIwakJCZ3dGb0FVTTJVMExJNm0KcGFaOTVkTnlIRGs1ZlZCck5ISXdEd1lEVlIwVEFRSC9CQVV3QXdFQi96QU5CZ2txaGtpRzl3MEJBUXNGQUFPQwpBUUVBZzZITWk4eTQrSENrOCtlb1FuamlmOHd4MytHVDZFNk02SWdRWWRvSFJjYXNYZ0JWLzd6OVRHQnpNeG1aCmdrL0Fnc08yQitLUFh3NmdQZU1GL1JLMjhGNlovK0FjYWMzdUtjT1N1WUJiL2lRKzI1cU9BazZaTStoSTVxMWQKUm1uVzBIQmpzNmg1bVlDODJrSVcrWStEYWN5bUx3OTF3S2ptTXlvMnh4OTBRb0IvWnBSVUxiNjVvWmlkcHZEawpOMStleFg4QmhIeE85S0lhMFFvcThVWFdLTjN4anZRb1pVanFieXY1VWFvcjBwbWpKT1NLKzJLMllRSk9FbUxaCkFDdEtzUDNpaU1UTlRXYUpxVjdWUVZaL3dRUVdsQ1h3VFp3WGlicXk0Z0kwb3JrcVNha0gzVFZMblVrRlFKU24KUi8waU1RRVFzQW5kajZBcVhlQml3ZG5aSGc9PQotLS0tLUVORCBDRVJUSUZJQ0FURS0tLS0tCg==  # noqa: E501
    server: https://10.5.1.180:16443
  name: k8s-cluster
contexts:
- context:
    cluster: k8s-cluster
    user: admin
  name: k8s
current-context: k8s
kind: Config
preferences: {}
users:
- name: admin
  user:
    client-certificate-data: LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCk1JSUN6RENDQWJTZ0F3SUJBZ0lVR09YQ3hJNWEybW5vd25wbUpaNU9zVzFHM3FZd0RRWUpLb1pJaHZjTkFRRUwKQlFBd0Z6RVZNQk1HQTFVRUF3d01NVEF1TVRVeUxqRTRNeTR4TUI0WERUSXpNVEF3TkRBeU1EQXlPRm9YRFRNegpNVEF3TVRBeU1EQXlPRm93S1RFT01Bd0dBMVVFQXd3RllXUnRhVzR4RnpBVkJnTlZCQW9NRG5ONWMzUmxiVHB0CllYTjBaWEp6TUlJQklqQU5CZ2txaGtpRzl3MEJBUUVGQUFPQ0FROEFNSUlCQ2dLQ0FRRUFuZS9YSEppaThraDcKRVA3blkrWEQxOTU1eERVdm5vRGxMNDl6eUEzOGpUNm1pNFZjSzNIRVpxSGpCZzdUeng0ZGJ2OVhNdzdEQjRxWApMRERydWZJa0wrL3BnWm0wT0ozVFpLdU02Z040ZG0vR2M5aHpBbVdoaVplL29jS3pXRmgyVGV0MGJFQ1pQVDNtCmZ5bmZuZ1ZKQzVSNXJpeTFER2t3bHNWQWhQQUxwa0JEb3l0Nkozc0t1QnlJOTB2NTNucTBUSnNkVDFXZzVlelUKZkV0SnZDQ0FOVnFPbThwSmFXRHlmNkF0emNCUytNRHJZdGVrNTlacFFad2VXeU1xQlhVaHdSSnJLNU9jcklTOAp1SlFFL2EwUDVrTmsyRUQwazFZcU4vZVlhWnZXY1RnMkdTK3NWL1luN05oWWlHVm1VMmg0OFRqOGpyRlZsd1ZYCnFaTlFCR3NTcFFJREFRQUJNQTBHQ1NxR1NJYjNEUUVCQ3dVQUE0SUJBUUJEL3gxdndZMXRmR0g0aEY1S1FobFQKdEZQOVFFYWxwam1TOUxtMFo3TDhLY1BlRkRiczRDaW4xbEE4VHdEVEJTTXlpWXZOZEFoR2NOZTJiVHl5eVR5Uwp5KzErT3l1clZrN0hsWG9McWhHczA5c2tTY3hzc1E0QnNKWThweHdYeXpaZUYyL3JMelpkc0x5dVN6VHNOMFo5Cm9CR21Bb2RZMnFHMHVENUZyMTEvS0tRQVdPQlE3M3NGMDhRZDJqVmpudXB1SHd2Y2o5OXByVFRoeExUNG9pc2MKL3QyU3JFdlJMOVlITW5tbnBOdEpZMjhFMUUxeFBUR1orcG8zNzcyUGxVN2ZwVXM4eksrVFlDeXFkaUtnSnJPZQpLR0xKMUVRY3A3YTRYSXIvVzZSRTA0MjB0RUVwNlN4UVJ3cDdJLzBOR0VSSXE4QjVVdjBFYVFtR2xYTzFGbTN4Ci0tLS0tRU5EIENFUlRJRklDQVRFLS0tLS0K
    client-key-data: LS0tLS1CRUdJTiBSU0EgUFJJVkFURSBLRVktLS0tLQpNSUlFb2dJQkFBS0NBUUVBbmUvWEhKaWk4a2g3RVA3blkrWEQxOTU1eERVdm5vRGxMNDl6eUEzOGpUNm1pNFZjCkszSEVacUhqQmc3VHp4NGRidjlYTXc3REI0cVhMRERydWZJa0wrL3BnWm0wT0ozVFpLdU02Z040ZG0vR2M5aHoKQW1XaGlaZS9vY0t6V0ZoMlRldDBiRUNaUFQzbWZ5bmZuZ1ZKQzVSNXJpeTFER2t3bHNWQWhQQUxwa0JEb3l0NgpKM3NLdUJ5STkwdjUzbnEwVEpzZFQxV2c1ZXpVZkV0SnZDQ0FOVnFPbThwSmFXRHlmNkF0emNCUytNRHJZdGVrCjU5WnBRWndlV3lNcUJYVWh3UkpySzVPY3JJUzh1SlFFL2EwUDVrTmsyRUQwazFZcU4vZVlhWnZXY1RnMkdTK3MKVi9ZbjdOaFlpR1ZtVTJoNDhUajhqckZWbHdWWHFaTlFCR3NTcFFJREFRQUJBb0lCQUU5amt4N0Z2d3JJMGt2Tgp4aVJhQjZMSUt5OHNpUDVFem0ra3pVOWZjSGJUYWtZeHlBM3lod1lNRkNFa2JPWHN2bURnSzBYNEFxTVUwRDZmCmJLNndmKzQweTR5ZzVZMmNEL25IbmZLM3dlTE85dE9lbHRrNm13T2Q2dTcxL3M3RzBOa0VKU2FSSmpZNW1sYUwKaHVOWXhzbnlYV1BuQnk3dzVVSzBibVVrZ01hVk51OW5JQ1pRTklyMzhQN2VxR1FJQzF3WTJCVjRSWXMzUkh6bAphMW5KeUlqTEJ3bFR4QURBdVJrMWlCNFNaMmdhRWhUNmx4cEhkRmRuVGFwQS9kdXJpY2FHaDBRZmtHL1I4R2VPCkoySHdKRzNhM2R4aHZpMXhpc2hjeUF6Ty9XUmtPSXh2SDNrL3crRjF4dXVKZUtrczVCSDRyYlNJanVsdzFPcWgKdVF2QjhyVUNnWUVBenRiUTdrOFQwUEU3NWxuRjVTTnlwZXNWZHN0TDIwdUtGYWpVSVhBbkZvNHI0R09XZWdMUQpSQUNnd3FwMWFjSnFNT1p6Q2hpd1M1M28vek1TakpGZllSaENqR0s3WVF5bEQ5WklWYzg3bnJEWnZtL2p5SE9pCkxTRHpSSmRDYnJWdmR0SXA2NzRUem5MRmlwSlR1Z3EzL3BQNjhsTm5VR2JLYURuMWZVbjBoc3NDZ1lFQXczbU4Kb09hODZ1aGI1Q3hGbkZvN2h6b0ZQN1A1aGNxbklldW9SS2pJUWpYMFhFdC8wdERiNS9LV0lIQTJzK0k4d2FDSAoyblJsRkZDN1ErSzhGc3JlVDVGTlo1S0cxY3BVNERNbUJzcDdEMU0rUmtkTExadE5rS3R3UjJna2g1OXNTOHVaCkowTEk4L0J4cDRYK0hwOFRSTTY5WHN0QXF4VnNHWUVzaWtDWExrOENnWUFDTm1BRHZJck11RmZZcmVzaytVMFgKb3owV2lUUWxnMWhWeFBtSDVnZzFBSTVObHlNYjZQM0xUR3ByeXFENDRhQjdKMnZobHNRRCt3dHI5MkxpYUFlcQpKVFZKQlNGVjkybW9rclV4WGNjWWVuSEp6SzZXRFU2Vnh2MXpKVjhMaWh0SUhSVmZ0U2ZIRklreVkwQk1CQ05WCnNNV0ZaQWo5M2l1YUU4eWhhM0lYSXdLQmdIaFMyVWhDMytVbFZITVdnVjdsK0NDY0tXRDJFdEUxVmoyK0JwMEUKM0FoTmwvWThEeG1nc015TStiWkwvSkFyNGNRNllZV3FBaEpJUTQxZEF2Und1ZmwyY3BRZmtOb0dxc283RWR3NgpSUmZBNE9OM3ZTSDhwL2syWG0zR0FENXZkc1VOTldBQ2J4b2hWb1NOS1VpR0dPRlE5U1psckkvakp1Qm9NQmVGCi9NbG5Bb0dBRk9nT3BhNTFTZVRxdUJhSXMzd3ZGaEVpbitiTE5meXNnWGVjMkdFQllsV1dYaThkL1p1Z3VtV0oKMXFaMVo0ODNlTUlQUU5RK2JVa1QxcVJoNlQ1a1pGV3lFMVVJWTR3RXRuM2ZDckhyQU5iZlhhQXIyOHVsUEEyQQpuYjlSZTRMcFpmVHZSVE02bVJJNGsrNHRLeGljL2FqR1QwNEFFekR6ckdJT25VVUVwVXM9Ci0tLS0tRU5EIFJTQSBQUklWQVRFIEtFWS0tLS0tCg==
"""

kubeconfig_unsupported_yaml = """
apiVersion: v1
clusters:
- cluster:
    certificate-authority-data: LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCk1JSUREekNDQWZlZ0F3SUJBZ0lVSDh2MmtKZDE0TEs4VWIrM1RmUGVUY21pMWNrd0RRWUpLb1pJaHZjTkFRRUwKQlFBd0Z6RVZNQk1HQTFVRUF3d01NVEF1TVRVeUxqRTRNeTR4TUI0WERUSXpNRFF3TkRBMU1Ua3lOVm9YRFRNegpNRFF3TVRBMU1Ua3lOVm93RnpFVk1CTUdBMVVFQXd3TU1UQXVNVFV5TGpFNE15NHhNSUlCSWpBTkJna3Foa2lHCjl3MEJBUUVGQUFPQ0FROEFNSUlCQ2dLQ0FRRUF4RWkwVFhldmJYNFNvZ2VsRW16T0NQU2tYNHloOURCVGd6WFEKQkdJQTF4TDFwZ09mRkNMNzZYSlROSU4rYUNPT1BoVGp6dXoyR3dpR05pMHVBdnZyUGVrN0p0cEliUjg4YjRSQQpZUTRtMTllMU5zVjdwZ2pHL0JEQzVza1dycVpoZTR5ZTZoOXI2OXpKb1l5NEE4eFZLb1MvdElBZkdSejZvaS9uCndpY0ZzKzQyc29icm92MFdyUm5KbFV4eisyVHB2TFA1TW40eUExZHpGV0RLMTVCemVHa1YyYTVDeHBqcFBBTE4KVzUwVWlvSittbHBmTmwvYzZKWmFaZDR4S1NxclppU2dCY3BOQlhvWjJYVHpDOVNJTFF5RGZpZUpVNWxOcEIwSgpvSUphT0UvOTNseGp1bUdsSlRLSS9ucmpYM241UDFyaFFlWTNxV2p5S21ZNlFucjRqUUlEQVFBQm8xTXdVVEFkCkJnTlZIUTRFRmdRVU0yVTBMSTZtcGFaOTVkTnlIRGs1ZlZCck5ISXdId1lEVlIwakJCZ3dGb0FVTTJVMExJNm0KcGFaOTVkTnlIRGs1ZlZCck5ISXdEd1lEVlIwVEFRSC9CQVV3QXdFQi96QU5CZ2txaGtpRzl3MEJBUXNGQUFPQwpBUUVBZzZITWk4eTQrSENrOCtlb1FuamlmOHd4MytHVDZFNk02SWdRWWRvSFJjYXNYZ0JWLzd6OVRHQnpNeG1aCmdrL0Fnc08yQitLUFh3NmdQZU1GL1JLMjhGNlovK0FjYWMzdUtjT1N1WUJiL2lRKzI1cU9BazZaTStoSTVxMWQKUm1uVzBIQmpzNmg1bVlDODJrSVcrWStEYWN5bUx3OTF3S2ptTXlvMnh4OTBRb0IvWnBSVUxiNjVvWmlkcHZEawpOMStleFg4QmhIeE85S0lhMFFvcThVWFdLTjN4anZRb1pVanFieXY1VWFvcjBwbWpKT1NLKzJLMllRSk9FbUxaCkFDdEtzUDNpaU1UTlRXYUpxVjdWUVZaL3dRUVdsQ1h3VFp3WGlicXk0Z0kwb3JrcVNha0gzVFZMblVrRlFKU24KUi8waU1RRVFzQW5kajZBcVhlQml3ZG5aSGc9PQotLS0tLUVORCBDRVJUSUZJQ0FURS0tLS0tCg==  # noqa: E501
    server: https://10.5.1.180:16443
  name: k8s-cluster
contexts:
- context:
    cluster: k8s-cluster
    user: admin
  name: k8s
current-context: k8s
kind: Config
preferences: {}
users:
- name: admin
  user:
    username: admin
    password: fake-password
"""


@pytest.fixture
def juju():
    juju = Mock()
    # Default: the application has no resources attached (used by
    # charm_refresh's missing-resource checks).
    juju.cli.return_value = json.dumps({"resources": []})
    yield juju


@pytest.fixture
def status():
    return jubilant.statustypes.Status._from_dict(
        {
            "model": {
                "name": "test-model",
                "controller": "test-controller",
                "cloud": "test-cloud",
                "region": "test-region",
                "version": "9723",
                "type": "caas",
                "model_status": {},
            },
            "machines": {},
            "applications": {},
        }
    )


@pytest.fixture
def jhelper(juju, status) -> jujulib.JujuHelper:
    jhelper = jujulib.JujuHelper.__new__(jujulib.JujuHelper)
    jhelper.controller = "test"
    jhelper._juju = juju
    juju.status.return_value = status
    jhelper.models = Mock(
        return_value=[
            {
                "short-name": "test-model",
                "name": "admin/test-model",
                "model-uuid": "1234",
            }
        ]
    )
    return jhelper


def test_init_with_none():
    with pytest.raises(ValueError):
        jujulib.JujuHelper(None)


def test_cli_json_success(jhelper):
    jhelper._juju.cli.return_value = json.dumps({"app": "bar"})
    result = jhelper.cli("status")
    assert result == {"app": "bar"}


def test_cli_json_decode_error(jhelper):
    jhelper._juju.cli.return_value = "{bad json}"
    with pytest.raises(jujulib.CmdFailedException):
        jhelper.cli("status")


def test_get_model_found(jhelper):
    assert jhelper.get_model("test-model")


def test_get_model_not_found(jhelper):
    with pytest.raises(jujulib.ModelNotFoundException):
        jhelper.get_model("nope")


def test_model_exists_true(jhelper):
    assert jhelper.model_exists("test-model")


def test_model_exists_false(jhelper):
    assert not jhelper.model_exists("nope")


def test_get_model_name_with_owner(jhelper):
    assert jhelper.get_model_name_with_owner("test-model") == "admin/test-model"


def test_get_machines(jhelper, status):
    assert jhelper.get_machines("test-model") == status.machines


def test_get_deployment_charm_base_selects_target_machine(jhelper, status):
    status.machines.update(
        {
            "5": Mock(base=jubilant.statustypes.FormattedBase("ubuntu", "24.04")),
            "6": Mock(base=jubilant.statustypes.FormattedBase("ubuntu", "26.04")),
        }
    )
    assert (
        jhelper.get_deployment_charm_base("test-model", "new-app", machine_ids=["6"])
        == "ubuntu@26.04"
    )
    with pytest.raises(jujulib.JujuException, match="Cannot choose one charm base"):
        jhelper.get_deployment_charm_base(
            "test-model", "new-app", machine_ids=["5", "6"]
        )


def test_get_deployment_charm_base_keeps_existing_application(jhelper, status):
    status.apps["app"] = Mock(
        base=jubilant.statustypes.FormattedBase("ubuntu", "24.04")
    )
    assert jhelper.get_deployment_charm_base("test-model", "app") == "ubuntu@24.04"


def test_get_deployment_charm_base_infers_existing_application_placement(
    jhelper, status
):
    status.apps["app"] = Mock(base=None, units={"app/0": Mock(machine="6")})
    status.machines.update(
        {
            "5": Mock(base=jubilant.statustypes.FormattedBase("ubuntu", "24.04")),
            "6": Mock(base=jubilant.statustypes.FormattedBase("ubuntu", "26.04")),
        }
    )

    assert jhelper.get_deployment_charm_base("test-model", "app") == "ubuntu@26.04"


def test_get_deployment_charm_base_rejects_unknown_existing_application_base(
    jhelper, status
):
    status.apps["app"] = Mock(base=None, units={"app/0": Mock(machine="6")})
    status.machines["6"] = Mock(base=None)

    with pytest.raises(
        jujulib.JujuException, match="Cannot determine the deployed charm base for app"
    ):
        jhelper.get_deployment_charm_base("test-model", "app")


def test_get_application_found(jhelper, status):
    status.apps["app"] = Mock()
    assert jhelper.get_application("app", "test-model") == status.apps["app"]


def test_get_application_not_found(jhelper):
    with pytest.raises(jujulib.ApplicationNotFoundException):
        jhelper.get_application("app", "test-model")


def test_get_application_names(jhelper, status):
    status.apps.update({"app1": 1, "app2": 1})
    names = jhelper.get_application_names("test-model")
    assert names == ["app1", "app2"]


def test_validate_unit_valid(jhelper):
    jhelper._validate_unit("app/0")


def test_validate_unit_invalid(jhelper):
    with pytest.raises(ValueError):
        jhelper._validate_unit("badunit")


def test_add_unit_single(jhelper):
    jhelper.get_application = Mock(
        side_effect=[
            Mock(units={"app/0": Mock(machine="0")}),
            Mock(units={"app/0": Mock(machine="0"), "app/1": Mock(machine="1")}),
        ]
    )
    result = jhelper.add_unit("test-model", "app", "1")
    assert "app/1" in result


def test_remove_unit(jhelper, juju):
    jhelper.remove_unit("app", "app/0", "test-model")
    juju.remove_unit.assert_called()


def test_run_cmd_on_machine_unit_payload_success(jhelper, juju):
    juju.exec = Mock(return_value=Mock(success=True, results={"result": "ok"}))

    result = jhelper.run_cmd_on_machine_unit_payload("app/0", "test-model", "ls")
    assert result.results["result"] == "ok"


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("timed out"),
        jubilant.CLIError(1, ["exec"], "", "controller unavailable"),
        ValueError("unit has no result"),
    ],
)
def test_run_cmd_on_machine_unit_payload_normalizes_exec_errors(jhelper, juju, error):
    juju.exec.side_effect = error

    with pytest.raises(jujulib.ExecFailedException):
        jhelper.run_cmd_on_machine_unit_payload("app/0", "test-model", "ls")


def test_run_action_success(jhelper, juju):
    juju.run = Mock(return_value=Mock(success=True, results={"app": "bar"}))

    result = jhelper.run_action("app/0", "test-model", "do-something")
    assert result["app"] == "bar"


def test_run_action_failure(jhelper, juju):
    juju.run = MagicMock(return_value=Mock(success=False, results={"app": "bar"}))

    with pytest.raises(jujulib.ActionFailedException):
        jhelper.run_action("app/0", "test-model", "do-something")


def test_run_action_failed_task(jhelper, juju):
    """A failing action surfaces as ActionFailedException, not TaskError."""
    juju.run = MagicMock(side_effect=jubilant.TaskError(MagicMock()))

    with pytest.raises(jujulib.ActionFailedException):
        jhelper.run_action("app/0", "test-model", "do-something")


def test_run_action_failure_keeps_task_results(jhelper, juju):
    """A failed action keeps the charm results for the caller to inspect."""
    juju.run = MagicMock(return_value=Mock(success=False, results={"valid": "false"}))

    with pytest.raises(jujulib.ActionFailedException) as excinfo:
        jhelper.run_action("app/0", "test-model", "do-something")

    assert excinfo.value.results == {"valid": "false"}


def test_run_action_failed_task_keeps_task_results(jhelper, juju):
    task = Mock(results={"valid": "false"})
    juju.run = MagicMock(side_effect=jubilant.TaskError(task))

    with pytest.raises(jujulib.ActionFailedException) as excinfo:
        jhelper.run_action("app/0", "test-model", "do-something")

    assert excinfo.value.results == {"valid": "false"}


def test_run_cmd_on_unit_payload_success(jhelper, juju):
    juju._cli = MagicMock(
        return_value=(json.dumps({"app/0": {"results": {"out": "ok"}}}), "")
    )
    result = jhelper.run_cmd_on_unit_payload("app/0", "test-model", "ls", "container")
    assert result["out"] == "ok"


def test_run_cmd_on_unit_payload_cli_error(jhelper, juju):
    juju._cli.side_effect = jubilant.CLIError(
        1, "ls container", json.dumps({"app/0": {"results": {"err": "fail"}}})
    )
    result = jhelper.run_cmd_on_unit_payload("app/0", "test-model", "ls", "container")
    assert result["err"] == "fail"


@pytest.mark.parametrize(
    "stdout",
    ["", "{}", json.dumps({"app/0": {}})],
)
def test_run_cmd_on_unit_payload_normalizes_invalid_result(jhelper, juju, stdout):
    juju._cli.return_value = (stdout, "")

    with pytest.raises(jujulib.ExecFailedException):
        jhelper.run_cmd_on_unit_payload("app/0", "test-model", "ls", "container")


def test_run_cmd_on_unit_payload_normalizes_invalid_cli_error(jhelper, juju):
    juju._cli.side_effect = jubilant.CLIError(1, ["exec"], "", "unit unavailable")

    with pytest.raises(jujulib.ExecFailedException, match="unit unavailable"):
        jhelper.run_cmd_on_unit_payload("app/0", "test-model", "ls", "container")


def test_set_model_config(jhelper, juju):
    jhelper.set_model_config("test-model", {"app": "bar"})
    juju.model_config.assert_called()


def test_remove_application(jhelper, juju):
    jhelper.remove_application("app", model="test-model")
    juju.remove_application.assert_called()


def test_add_machine(jhelper, juju):
    juju._cli.return_value = ("", "machine-1")
    result = jhelper.add_machine("name", "test-model")
    assert result == "machine-1"


def test_charm_refresh(jhelper, juju):
    jhelper.charm_refresh("app", "test-model")
    juju.refresh.assert_called_with(
        "app", channel=None, revision=None, base=None, trust=False
    )


def test_charm_refresh_with_channel(jhelper, juju):
    jhelper.charm_refresh("app", "test-model", channel="2024.1/stable")
    juju.refresh.assert_called_with(
        "app", channel="2024.1/stable", revision=None, base=None, trust=False
    )


def test_charm_refresh_with_revision(jhelper, juju):
    jhelper.charm_refresh("app", "test-model", revision=123)
    juju.refresh.assert_called_with(
        "app", channel=None, revision=123, base=None, trust=False
    )


def test_charm_refresh_with_channel_and_revision(jhelper, juju):
    jhelper.charm_refresh("app", "test-model", channel="2024.1/stable", revision=123)
    juju.refresh.assert_called_with(
        "app", channel="2024.1/stable", revision=123, base=None, trust=False
    )


def test_charm_refresh_with_base(jhelper, juju):
    jhelper.charm_refresh("app", "test-model", base="ubuntu@22.04")
    juju.refresh.assert_called_with(
        "app", channel=None, revision=None, base="ubuntu@22.04", trust=False
    )


def test_charm_refresh_with_trust_on_k8s_model(jhelper, juju):
    """On a k8s model, trust=True triggers juju.trust(scope=cluster) before refresh."""
    with patch.object(jhelper, "is_k8s_model", return_value=True):
        jhelper.charm_refresh("app", "test-model", trust=True)
    juju.trust.assert_called_once_with("app", scope="cluster")
    juju.refresh.assert_called_with(
        "app", channel=None, revision=None, base=None, trust=True
    )


def test_charm_refresh_with_trust_on_machine_model(jhelper, juju):
    """On a machine model with trust=True, juju.trust must NOT be called."""
    with patch.object(jhelper, "is_k8s_model", return_value=False):
        jhelper.charm_refresh("app", "test-model", trust=True)
    juju.trust.assert_not_called()
    juju.refresh.assert_called_with(
        "app", channel=None, revision=None, base=None, trust=True
    )


def test_charm_refresh_without_trust_does_not_call_juju_trust(jhelper, juju):
    """When trust=False (default), juju.trust must not be called."""
    jhelper.charm_refresh("app", "test-model")
    juju.trust.assert_not_called()


_MISSING_CONFIG_MSG = (
    'ERROR new resource "config-override" was missing, please provide it via --resource'
)
_MISSING_BOTH_MSG = (
    _MISSING_CONFIG_MSG + "\n" + 'ERROR new resource "policy-override" was missing, '
    "please provide it via --resource"
)


def _capture_resources(calls, captured, kwargs):
    calls.append(kwargs)
    for path in (kwargs.get("resources") or {}).values():
        captured[Path(path).name] = Path(path).read_text()


def test_charm_refresh_supplies_empty_resource_when_missing(jhelper, juju):
    """Target declares the resource, app has none attached: empty default."""
    juju.cli.return_value = json.dumps({"resources": []})
    calls = []
    captured = {}

    def _refresh(app, **kwargs):
        if len(calls) == 0:
            calls.append(kwargs)
            raise jubilant.CLIError(1, "refresh app", stderr=_MISSING_CONFIG_MSG)
        _capture_resources(calls, captured, kwargs)

    juju.refresh.side_effect = _refresh

    jhelper.charm_refresh("app", "test-model")

    assert "resources" not in calls[0]
    assert set(calls[1]["resources"]) == {"config-override"}
    assert captured == {"override.conf": ""}


def test_charm_refresh_supplies_all_missing_resources(jhelper, juju):
    """Both halves missing: both supplied empty, with the declared filenames."""
    juju.cli.return_value = json.dumps({"resources": []})
    calls = []
    captured = {}

    def _refresh(app, **kwargs):
        if len(calls) == 0:
            calls.append(kwargs)
            raise jubilant.CLIError(1, "refresh app", stderr=_MISSING_BOTH_MSG)
        _capture_resources(calls, captured, kwargs)

    juju.refresh.side_effect = _refresh

    jhelper.charm_refresh("app", "test-model")

    assert set(calls[1]["resources"]) == {"config-override", "policy-override"}
    assert captured == {"override.conf": "", "override.yaml": ""}


def test_charm_refresh_does_not_look_up_resources(jhelper, juju):
    """A refresh juju accepts needs no resource lookup.

    ``juju resources --format json`` prints nothing for a charm that
    declares no resources (certificate-authority in the CI job), so the
    lookup must never stand in the way of an app being refreshed.
    """
    jhelper.charm_refresh("app", "test-model")

    juju.cli.assert_not_called()
    assert "resources" not in juju.refresh.call_args.kwargs


def test_charm_refresh_never_supplies_attached_resource(jhelper, juju):
    """Sharp guard: an attached resource is never passed, even if demanded."""
    juju.cli.return_value = json.dumps(
        {"resources": [{"name": "config-override", "type": "file"}]}
    )
    juju.refresh.side_effect = jubilant.CLIError(
        1, "refresh app", stderr=_MISSING_CONFIG_MSG
    )

    with pytest.raises(jubilant.CLIError):
        jhelper.charm_refresh("app", "test-model")

    assert juju.refresh.call_count == 1
    assert "resources" not in juju.refresh.call_args.kwargs


def test_charm_refresh_without_override_resources(jhelper, juju):
    """Charm that declares neither: nothing passed."""
    juju.cli.return_value = json.dumps(
        {"resources": [{"name": "custom-theme", "type": "file"}]}
    )

    jhelper.charm_refresh("app", "test-model")

    assert "resources" not in juju.refresh.call_args.kwargs


def test_charm_refresh_foreign_missing_resource_not_supplied(jhelper, juju):
    """Unknown resource names are not guessed; the juju error surfaces."""
    juju.cli.return_value = json.dumps({"resources": []})
    juju.refresh.side_effect = jubilant.CLIError(
        1,
        "refresh app",
        stderr='ERROR new resource "custom-theme" was missing, '
        "please provide it via --resource",
    )

    with pytest.raises(jubilant.CLIError):
        jhelper.charm_refresh("app", "test-model")

    assert juju.refresh.call_count == 1
    assert "resources" not in juju.refresh.call_args.kwargs


def test_charm_refresh_other_error_does_not_look_up_resources(jhelper, juju):
    """Juju refusing over anything but an override resource: no lookup."""
    juju.refresh.side_effect = jubilant.CLIError(
        1, "refresh app", stderr="ERROR cannot refresh: no revision"
    )

    with pytest.raises(jubilant.CLIError):
        jhelper.charm_refresh("app", "test-model")

    juju.cli.assert_not_called()


def test_charm_refresh_lookup_failure_does_not_mask_juju_error(jhelper, juju):
    """Unusable resource listing: juju's error surfaces, nothing passed."""
    juju.cli.side_effect = json.JSONDecodeError("Expecting value", "", 0)
    juju.refresh.side_effect = jubilant.CLIError(
        1, "refresh app", stderr=_MISSING_CONFIG_MSG
    )

    with pytest.raises(jubilant.CLIError, match="was missing"):
        jhelper.charm_refresh("app", "test-model")

    assert juju.refresh.call_count == 1
    assert "resources" not in juju.refresh.call_args.kwargs


def test_charm_trust(jhelper, juju):
    """charm_trust calls juju.trust with scope=cluster."""
    jhelper.charm_trust("app", "test-model")
    juju.trust.assert_called_once_with("app", scope="cluster")


def test_is_k8s_model_caas(jhelper):
    """is_k8s_model returns True for caas model-type."""
    with patch.object(jhelper, "get_model", return_value={"model-type": "caas"}):
        assert jhelper.is_k8s_model("openstack") is True


def test_is_k8s_model_iaas(jhelper):
    """is_k8s_model returns False for iaas model-type."""
    with patch.object(jhelper, "get_model", return_value={"model-type": "iaas"}):
        assert jhelper.is_k8s_model("openstack-machines") is False


def test_get_spaces(jhelper):
    juju_mock = MagicMock()
    juju_mock.cli = MagicMock(return_value=json.dumps({"spaces": [{"name": "space1"}]}))

    class DummyContext:
        def __enter__(self):
            return juju_mock

        def __exit__(self, exc_type, exc_val, exc_tb):
            return False

    jhelper._model = MagicMock(return_value=DummyContext())
    result = jhelper.get_spaces("test-model")
    assert result == [{"name": "space1"}]


def test_add_space_success(jhelper, juju):
    jhelper.add_space("test-model", "space", ["10.0.0.0/24"])
    juju.cli.assert_called()


def test_add_space_fail(jhelper, juju):
    juju.cli.side_effect = jubilant.CLIError(1, "add-space space 10.0.0.0/24", "fail")

    with pytest.raises(jujulib.JujuException):
        jhelper.add_space("test-model", "space", ["10.0.0.0/24"])


def test_get_space_networks_success(jhelper, juju):
    juju.cli.return_value = json.dumps(
        {"space": {"subnets": [{"cidr": "10.0.0.0/24"}]}}
    )

    result = jhelper.get_space_networks("test-model", "space")
    import ipaddress

    assert result == [ipaddress.ip_network("10.0.0.0/24")]


def test_get_space_networks_not_found(jhelper, juju):
    juju.cli.side_effect = jubilant.CLIError(1, "get-space space", stderr="not found")
    with pytest.raises(jujulib.JujuException):
        jhelper.get_space_networks("test-model", "space")


def test_get_space_networks_invalid_cidr(jhelper, juju):
    juju.cli.return_value = json.dumps({"space": {"subnets": [{"cidr": "badcidr"}]}})

    with pytest.raises(jujulib.JujuException):
        jhelper.get_space_networks("test-model", "space")


def test_remove_saas_success(jhelper, juju):
    jhelper.remove_saas("test-model", "saas1")
    juju.cli.assert_called()


def test_remove_saas_fail(jhelper, juju):
    # Patch jubilant.CLIError for this test
    juju.cli.side_effect = jubilant.CLIError(1, "remove-saas", "fail")
    with pytest.raises(jujulib.JujuException):
        jhelper.remove_saas("test-model", "saas1")


def test_destroy_model_found(jhelper, juju):
    jhelper.destroy_model("test-model")
    juju.destroy_model.assert_called_with(
        "admin/test-model", destroy_storage=False, force=False
    )


def test_destroy_model_not_found(jhelper, juju):
    jhelper.destroy_model("model")
    juju.destroy_model.assert_not_called()


def test_integrate_success(jhelper, juju, status):
    status.apps.update({"foo": 1, "bar": 1})
    jhelper.integrate("test-model", "foo", "bar", "rel")
    juju.integrate.assert_called_with("foo:rel", "bar:rel")


def test_integrate_missing_requirer(jhelper, status):
    status.apps["foo"] = 1
    with pytest.raises(jujulib.ApplicationNotFoundException):
        jhelper.integrate("test-model", "foo", "bar", "rel")


def test_integrate_missing_provider(jhelper, status):
    status.apps["bar"] = 1
    with pytest.raises(jujulib.ApplicationNotFoundException):
        jhelper.integrate("test-model", "foo", "bar", "rel")


def test_are_integrated_true(jhelper):
    app = Mock()
    rel = Mock()
    rel.related_app = "bar"
    app.relations = {"rel": [rel]}
    jhelper.get_application = Mock(return_value=app)
    assert jhelper.are_integrated("model", "foo", "bar", "rel") is True


def test_are_integrated_false_no_relations(jhelper):
    app = Mock()
    app.relations = {"rel": []}
    jhelper.get_application = Mock(return_value=app)
    assert jhelper.are_integrated("model", "foo", "bar", "rel") is False


def test_are_integrated_false_no_relation_key(jhelper):
    app = Mock()
    app.relations = {}
    jhelper.get_application = Mock(return_value=app)
    assert jhelper.are_integrated("model", "foo", "bar", "rel") is False


def test_are_integrated_false_wrong_related_app(jhelper):
    app = Mock()
    rel = Mock()
    rel.related_app = "baz"
    app.relations = {"rel": [rel]}
    jhelper.get_application = Mock(return_value=app)
    assert jhelper.are_integrated("model", "foo", "bar", "rel") is False


def test_get_model_status_success(jhelper, status):
    assert jhelper.get_model_status("test-model") == status


def test_get_model_status_not_found(jhelper, juju):
    juju.status.side_effect = jubilant.CLIError(1, "status", stderr="not found")
    with pytest.raises(jujulib.ModelNotFoundException):
        jhelper.get_model_status("test-model")


def test_get_model_status_other_error(jhelper, juju):
    juju.status.side_effect = jubilant.CLIError(1, "status", stderr="other error")
    with pytest.raises(jujulib.JujuException):
        jhelper.get_model_status("test-model")


def test_get_machine_interfaces_success(jhelper, status):
    machine = Mock(network_interfaces=1)
    status.machines.update({"0": machine})
    assert jhelper.get_machine_interfaces("test-model", "0") == 1


def test_get_machine_interfaces_not_found(jhelper):
    with pytest.raises(jujulib.MachineNotFoundException):
        jhelper.get_machine_interfaces("test-model", "1")


def test_deploy_simple(jhelper, juju):
    jhelper.deploy("app", "charm", "test-model")
    juju.deploy.assert_called_with(
        "charm",
        app="app",
        channel=None,
        revision=None,
        config=None,
        num_units=1,
        base="ubuntu@26.04",
        to=None,
    )


def test_deploy_all_args(jhelper, juju):
    jhelper.deploy(
        "app",
        "charm",
        "test-model",
        num_units=2,
        channel="edge",
        revision=5,
        to=["0"],
        config={"foo": "bar"},
        base="ubuntu@22.04",
    )
    juju.deploy.assert_called_with(
        "charm",
        app="app",
        channel="edge",
        revision=5,
        config={"foo": "bar"},
        num_units=2,
        base="ubuntu@22.04",
        to=["0"],
    )


def test_get_unit_success(jhelper, status):
    unit = Mock()
    status.apps["app"] = Mock(units={"app/0": unit})
    assert jhelper.get_unit("app/0", "test-model") is unit


def test_get_unit_app_not_found(jhelper, status):
    with pytest.raises(jujulib.ApplicationNotFoundException):
        jhelper.get_unit("app/0", "test-model")


def test_get_unit_unit_not_found(jhelper, status):
    status.apps["app"] = Mock(units={})
    with pytest.raises(jujulib.UnitNotFoundException):
        jhelper.get_unit("app/0", "test-model")


def test_get_unit_from_machine_success(jhelper, status):
    unit = Mock(machine="1")
    status.apps["app"] = Mock(units={"app/0": unit})
    assert jhelper.get_unit_from_machine("app", "1", "test-model") == "app/0"


def test_get_unit_from_machine_app_not_found(jhelper, status):
    with pytest.raises(jujulib.ApplicationNotFoundException):
        jhelper.get_unit_from_machine("app", "1", "test-model")


def test_get_unit_from_machine_unit_not_found(jhelper, status):
    status.apps["app"] = Mock(units={"app/0": Mock(machine="2")})
    with pytest.raises(jujulib.UnitNotFoundException):
        jhelper.get_unit_from_machine("app", "1", "test-model")


def test__get_leader_unit_success(jhelper, status):
    leader_unit = Mock(leader=True)
    non_leader_unit = Mock(leader=False)
    status.apps["app"] = Mock(units={"app/0": non_leader_unit, "app/1": leader_unit})
    name, unit = jhelper._get_leader_unit("app", "test-model")
    assert name == "app/1"
    assert unit is leader_unit


def test__get_leader_unit_no_leader(jhelper, status):
    status.apps["app"] = Mock(units={"app/0": Mock(leader=False)})
    with pytest.raises(jujulib.LeaderNotFoundException):
        jhelper._get_leader_unit("app", "test-model")


def test__get_leader_unit_app_not_found(jhelper, status):
    with pytest.raises(jujulib.ApplicationNotFoundException):
        jhelper._get_leader_unit("app", "test-model")


def test_grant_secret_success(jhelper, juju):
    jhelper.grant_secret("test-model", "secret-id", "app")
    juju.cli.assert_called()


def test_grant_secret_fail(jhelper, juju):
    juju.cli.side_effect = jubilant.CLIError(1, "grant-secret", "fail")
    with pytest.raises(jujulib.JujuException):
        jhelper.grant_secret("test-model", "secret-id", "app")


def test_get_secret_success(jhelper, juju):
    juju.cli.return_value = json.dumps(
        {"43434kj": {"content": {"Data": "secret data"}}}
    )
    assert jhelper.get_secret("test-model", "secret-id") == "secret data"
    juju.cli.assert_called()


def test_get_secret_fail(jhelper, juju):
    juju.cli.side_effect = jubilant.CLIError(1, "get-secret", stderr="fail")
    with pytest.raises(jujulib.JujuException):
        jhelper.get_secret("test-model", "secret-id")


def test_get_secret_not_found(jhelper, juju):
    juju.cli.side_effect = jubilant.CLIError(1, "get-secret", stderr="not found")
    with pytest.raises(jujulib.JujuSecretNotFound):
        jhelper.get_secret("test-model", "secret-id")


def test_get_application_endpoints_includes_unrelated_endpoints(jhelper, juju):
    juju.cli.return_value = (
        '{"agent": {"endpoint-bindings": {"juju-info": "alpha", "cos-agent": "alpha"}},'
        '"legacy": {"endpoint-bindings": {"juju-info": "alpha"}}}'
    )

    assert jhelper.get_application_endpoints(["agent", "legacy"], "test-model") == {
        "agent": {"juju-info", "cos-agent"},
        "legacy": {"juju-info"},
    }
    juju.cli.assert_called_once_with(
        "show-application", "--format", "json", "agent", "legacy"
    )


def test_get_app_config_success(jhelper, juju):
    test_config = {"key": "value"}
    juju.config.return_value = test_config
    config = jhelper.get_app_config("test-app", "test-model")
    assert test_config == config
    juju.config.assert_called()


def test_get_app_config_not_found(jhelper, juju):
    juju.config.side_effect = jubilant.CLIError(1, "config", stderr="not found")
    with pytest.raises(jujulib.ApplicationNotFoundException):
        jhelper.get_app_config("test-app", "test-model")


def test_get_app_config_fail(jhelper, juju):
    juju.config.side_effect = jubilant.CLIError(1, "config", stderr="fail")
    with pytest.raises(jujulib.JujuException):
        jhelper.get_app_config("test-app", "test-model")


def test_jhelper_add_k8s_cloud(jhelper: jujulib.JujuHelper):
    kubeconfig = yaml.safe_load(kubeconfig_yaml)
    jhelper.add_k8s_cloud("k8s", "k8s-creds", kubeconfig)


def test_jhelper_add_k8s_cloud_with_client_certificate(jhelper: jujulib.JujuHelper):
    kubeconfig = yaml.safe_load(kubeconfig_clientcertificate_yaml)
    jhelper.add_k8s_cloud("k8s", "k8s-creds", kubeconfig)


def test_jhelper_add_k8s_cloud_unsupported_kubeconfig(jhelper: jujulib.JujuHelper):
    kubeconfig = yaml.safe_load(kubeconfig_unsupported_yaml)
    with pytest.raises(
        jujulib.UnsupportedKubeconfigException,
        match=(
            "Unsupported user credentials, only OAuth token and ClientCertificate are "
            "supported"
        ),
    ):
        jhelper.add_k8s_cloud("k8s", "k8s-creds", kubeconfig)


def test_jhelper_update_k8s_cloud(jhelper: jujulib.JujuHelper):
    """Test update_k8s_cloud generates correct cloud definition structure."""
    kubeconfig = yaml.safe_load(kubeconfig_yaml)

    with patch("tempfile.NamedTemporaryFile") as mock_tempfile:
        mock_file = MagicMock()
        mock_file.name = "/tmp/test.yaml"
        mock_tempfile.return_value.__enter__.return_value = mock_file

        jhelper.update_k8s_cloud("k8s", kubeconfig)

        # Verify cli was called with correct arguments
        jhelper._juju.cli.assert_called_once_with(
            "update-cloud",
            "--controller",
            "test",
            "k8s",
            "-f",
            "/tmp/test.yaml",
            include_model=False,
        )

        # Verify the cloud definition was written
        assert mock_file.write.called
        written_content = mock_file.write.call_args[0][0]
        cloud_def = yaml.safe_load(written_content)

        # Verify cloud structure
        assert "k8s" in cloud_def
        assert cloud_def["k8s"]["type"] == "kubernetes"
        assert cloud_def["k8s"]["auth-types"] == ["oauth2", "clientcertificate"]
        assert "ca_certificates" in cloud_def["k8s"]
        assert cloud_def["k8s"]["endpoint"] == "https://10.5.1.180:16443"
        assert cloud_def["k8s"]["host_cloud_region"] == "k8s/localhost"

        # Verify regions structure (dict, not list)
        assert isinstance(cloud_def["k8s"]["regions"], dict)
        assert "localhost" in cloud_def["k8s"]["regions"]
        assert (
            cloud_def["k8s"]["regions"]["localhost"]["endpoint"]
            == "https://10.5.1.180:16443"
        )


def test_get_available_charm_revisions(jhelper: jujulib.JujuHelper, juju):
    cmd_out = {
        "channels": {
            "legacy": {
                "edge": [
                    {
                        "revision": 121,
                        "architectures": ["amd64"],
                        "bases": [{"name": "ubuntu", "channel": "26.04"}],
                    },
                    {
                        "revision": 122,
                        "architectures": ["arm64"],
                        "bases": [{"name": "ubuntu", "channel": "26.04"}],
                    },
                ]
            }
        }
    }
    juju.cli.return_value = json.dumps(cmd_out)
    revisions = jhelper.get_available_charm_revisions("k8s", "legacy/edge")
    assert revisions == {"amd64": 121, "arm64": 122}


def test_get_all_channels_for_revision(juju, mocker):
    mocker.patch.object(jubilant, "Juju", return_value=juju)
    juju.cli.return_value = json.dumps(
        {
            "channels": {
                "1.36": {"edge": [{"revision": 200}]},
                "1.32": {"stable": [{"revision": 100}], "edge": [{"revision": 200}]},
            }
        }
    )
    assert jujulib.JujuHelper.get_charm_channels_for_revision("k8s", 200) == [
        "1.36/edge",
        "1.32/edge",
    ]
    assert jujulib.JujuHelper.get_charm_channels_for_revision("k8s", 300) == []


def test_revision_channel_lookup_failure(juju, mocker):
    mocker.patch.object(jubilant, "Juju", return_value=juju)
    juju.cli.side_effect = jubilant.CLIError(1, ["info"], "", "offline")
    with pytest.raises(jujulib.JujuException, match="Cannot look up channels"):
        jujulib.JujuHelper.get_charm_channels_for_revision("k8s", 200)


def test_get_available_charm_revisions_branch_channel(
    jhelper: jujulib.JujuHelper, juju
):
    """Branch channels (track/risk/branch) work when track/risk exists in channels."""
    cmd_out = {
        "channels": {
            "1.32": {
                "edge": [
                    {
                        "revision": 200,
                        "architectures": ["amd64"],
                        "bases": [{"name": "ubuntu", "channel": "26.04"}],
                    },
                ]
            }
        }
    }
    juju.cli.return_value = json.dumps(cmd_out)
    revisions = jhelper.get_available_charm_revisions(
        "k8s", "1.32/edge/hue-fix-kubelet-0405-1"
    )
    assert revisions == {"amd64": 200}


def test_get_available_charm_revisions_branch_channel_not_in_channels(
    jhelper: jujulib.JujuHelper, juju
):
    """Branch channels absent from the channels dict raise JujuException."""
    # juju info for a private/ephemeral branch channel may return an empty channels dict
    cmd_out = {"channels": {}}
    juju.cli.return_value = json.dumps(cmd_out)
    with pytest.raises(jujulib.JujuException):
        jhelper.get_available_charm_revisions("k8s", "1.32/edge/hue-fix-kubelet-0405-1")


def test_get_available_charm_revisions_no_matching_base(
    jhelper: jujulib.JujuHelper, juju
):
    """Raise JujuException when channel exists but no entry matches the base."""
    cmd_out = {
        "channels": {
            "legacy": {
                "edge": [
                    {
                        "revision": 121,
                        "architectures": ["amd64"],
                        "bases": [{"name": "ubuntu", "channel": "20.04"}],
                    },
                ]
            }
        }
    }
    juju.cli.return_value = json.dumps(cmd_out)
    with pytest.raises(jujulib.JujuException):
        jhelper.get_available_charm_revisions("k8s", "legacy/edge", "ubuntu@24.04")


def test_get_available_charm_revisions_malformed_channel(
    jhelper: jujulib.JujuHelper, juju
):
    """Abbreviated/malformed channels (no '/') raise JujuException, not IndexError."""
    with pytest.raises(jujulib.JujuException, match="Invalid channel format"):
        jhelper.get_available_charm_revisions("k8s", "edge")


def test_set_app_config(jhelper: jujulib.JujuHelper, juju):
    """set_app_config sends the values as YAML on stdin, not as arguments."""
    config = {"token": "s3cr3t", "key2": 42, "key3": True}

    jhelper.set_app_config("ubuntu-pro", "test-model", config)

    juju.config.assert_not_called()
    juju.cli.assert_called_once()
    args = juju.cli.call_args.args
    assert args == ("config", "ubuntu-pro", "--file", "-")
    assert not any("s3cr3t" in arg for arg in args)
    stdin = juju.cli.call_args.kwargs["stdin"]
    assert yaml.safe_load(stdin) == {"ubuntu-pro": config}


def test_set_app_config_empty_value(jhelper: jujulib.JujuHelper, juju):
    """An empty string is kept as a value, not dropped or turned into null."""
    jhelper.set_app_config("ubuntu-pro", "test-model", {"token": ""})

    stdin = juju.cli.call_args.kwargs["stdin"]
    assert yaml.safe_load(stdin) == {"ubuntu-pro": {"token": ""}}


def test_set_app_config_app_not_found(jhelper: jujulib.JujuHelper, juju):
    """set_app_config raises ApplicationNotFoundException for missing app."""
    juju.cli.side_effect = jubilant.CLIError(1, ["config"], "", "not found")
    with pytest.raises(jujulib.ApplicationNotFoundException):
        jhelper.set_app_config("missing-app", "test-model", {"key": "val"})


def test_set_app_config_juju_error(jhelper: jujulib.JujuHelper, juju):
    """set_app_config raises JujuException for other CLI errors."""
    juju.cli.side_effect = jubilant.CLIError(1, ["config"], "", "some error")
    with pytest.raises(jujulib.JujuException):
        jhelper.set_app_config("nova", "test-model", {"key": "val"})


class TestJujuStepHelper:
    def test_normalise_channel(self):
        jsh = jujulib.JujuStepHelper()
        assert jsh.normalise_channel("2023.2/edge") == "2023.2/edge"
        assert jsh.normalise_channel("edge") == "latest/edge"

    def test_channel_update_needed(self):
        jsh = jujulib.JujuStepHelper()
        assert jsh.channel_update_needed("2023.1/stable", "2023.2/stable")
        assert jsh.channel_update_needed("2023.1/stable", "2023.1/edge")
        assert jsh.channel_update_needed("latest/stable", "latest/edge")
        assert not jsh.channel_update_needed("2023.1/stable", "2023.1/stable")
        assert not jsh.channel_update_needed("2023.2/stable", "2023.1/stable")
        assert not jsh.channel_update_needed("latest/stable", "latest/stable")
        assert not jsh.channel_update_needed("foo/stable", "ba/stable")
        # branch channels (track/risk/branch) must not raise ValueError
        assert not jsh.channel_update_needed(
            "1.32/edge/hue-fix-kubelet-0405-1", "1.32/edge/hue-fix-kubelet-0405-1"
        )
        assert jsh.channel_update_needed(
            "1.32/edge/hue-fix-kubelet-0405-1", "1.33/stable"
        )
        # malformed channels (no '/') must not raise IndexError
        assert not jsh.channel_update_needed("malformed", "1.33/stable")
        assert not jsh.channel_update_needed("1.33/stable", "malformed")

    def test_find_subordinate_unit_for(self):
        jhelper = jujulib.JujuStepHelper()
        jhelper.jhelper = Mock()

        status = Mock()
        principal_unit = Mock()
        principal_unit.machine = "1"
        principal_unit.subordinates = {"sub/0": Mock()}

        principal_app = Mock()
        principal_app.units = {"app1/0": principal_unit}

        sub_app = Mock()
        sub_app.units = {"sub/0": Mock(machine="1")}

        status.apps = {"app1": principal_app, "sub": sub_app}
        jhelper.jhelper.get_model_status.return_value = status

        assert (
            jhelper.find_subordinate_unit_for("app1/0", "sub", "test-model") == "sub/0"
        )


class TestJujuActionHelper:
    def test_get_unit(self):
        mock_client = Mock()
        mock_client.cluster.get_node_info.return_value = {"machineid": "fakeid"}
        jhelper = Mock()

        jujulib.JujuActionHelper.get_unit(
            mock_client,
            jhelper,
            "test-model",
            "fake-node",
            "fake-app",
        )
        mock_client.cluster.get_node_info.assert_called_once_with("fake-node")
        jhelper.get_unit_from_machine.assert_called_once_with(
            "fake-app",
            "fakeid",
            "test-model",
        )

    @patch("sunbeam.core.juju.JujuActionHelper.get_unit")
    def test_run_action(self, mock_get_unit):
        mock_client = Mock()
        mock_jhelper = Mock()
        jujulib.JujuActionHelper.run_action(
            mock_client,
            mock_jhelper,
            "fake-model",
            "fake-node",
            "fake-app",
            "fake-action",
            {"p1": "v1", "p2": "v2"},
        )
        mock_get_unit.assert_called_once_with(
            mock_client,
            mock_jhelper,
            "fake-model",
            "fake-node",
            "fake-app",
        )

    @patch("sunbeam.core.juju.JujuActionHelper.get_unit")
    def test_run_action_unit_not_found_exception(self, mock_get_unit):
        mock_client = Mock()
        mock_jhelper = Mock()
        mock_get_unit.side_effect = jujulib.UnitNotFoundException
        with pytest.raises(jujulib.UnitNotFoundException):
            jujulib.JujuActionHelper.run_action(
                mock_client,
                mock_jhelper,
                "fake-model",
                "fake-node",
                "fake-app",
                "fake-action",
                {"p1": "v1", "p2": "v2"},
            )

    @patch("sunbeam.core.juju.JujuActionHelper.get_unit")
    def test_run_action_failed_exception(self, mock_get_unit):
        mock_client = Mock()
        mock_jhelper = Mock()
        mock_get_unit.side_effect = jujulib.ActionFailedException(Mock())
        with pytest.raises(jujulib.ActionFailedException):
            jujulib.JujuActionHelper.run_action(
                mock_client,
                mock_jhelper,
                "fake-model",
                "fake-node",
                "fake-app",
                "fake-action",
                {"p1": "v1", "p2": "v2"},
            )


def test_wait_until_desired_status_timeout(jhelper: jujulib.JujuHelper, juju):
    """Check wait_until_desired_status_for_apps behavior with nullable arguments."""
    juju.wait.side_effect = TimeoutError

    with pytest.raises(TimeoutError):
        jhelper.wait_until_desired_status("test-model", ["app1"])

    juju.wait.assert_called_once()


@pytest.mark.parametrize(
    "application_status, unit_list, expected_status, expected_agent_status, expected_workload_status_message, expected_result",
    [
        # Test case where all conditions are met
        (
            Mock(
                units={
                    "app1/0": Mock(
                        workload_status=Mock(current="active"),
                        juju_status=Mock(current="idle"),
                    ),
                    "app1/1": Mock(
                        workload_status=Mock(current="active"),
                        juju_status=Mock(current="idle"),
                    ),
                },
                subordinate_to=[],
                app_status=None,
                scale=2,
            ),
            [],
            {"active"},
            {"idle"},
            None,
            True,
        ),
        # Test case where workload status does not match
        (
            Mock(
                units={
                    "app1/0": Mock(
                        workload_status=Mock(current="blocked"),
                        juju_status=Mock(current="idle"),
                    ),
                },
                subordinate_to=[],
                app_status=None,
                scale=1,
            ),
            [],
            {"active"},
            {"idle"},
            None,
            False,
        ),
        # Test case where agent status does not match
        (
            Mock(
                units={
                    "app1/0": Mock(
                        workload_status=Mock(current="active"),
                        juju_status=Mock(status="executing"),
                    ),
                },
                subordinate_to=[],
                app_status=None,
                scale=1,
            ),
            [],
            {"active"},
            {"idle"},
            None,
            False,
        ),
        # Test case where workload status message does not match
        (
            Mock(
                units={
                    "app1/0": Mock(
                        workload_status=Mock(current="active", message="Error"),
                        juju_status=Mock(current="idle"),
                    ),
                },
                subordinate_to=[],
                app_status=None,
                scale=1,
            ),
            [],
            {"active"},
            {"idle"},
            {"Ready"},
            False,
        ),
        (
            Mock(
                units={},
                subordinate_to=["app0"],
                app_status=Mock(current="active"),
                scale=0,
            ),
            [],
            {"active"},
            None,
            None,
            True,
        ),
        # Test case where unit list is specified
        (
            Mock(
                units={
                    "app1/0": Mock(
                        workload_status=Mock(current="active"),
                        juju_status=Mock(current="idle"),
                    ),
                    "app1/1": Mock(
                        workload_status=Mock(current="blocked"),
                        juju_status=Mock(current="idle"),
                    ),
                },
                subordinate_to=[],
                app_status=None,
                scale=2,
            ),
            ["app1/0"],
            {"active"},
            {"idle"},
            None,
            True,
        ),
    ],
)
def test_is_desired_status_achieved(
    application_status,
    unit_list,
    expected_status,
    expected_agent_status,
    expected_workload_status_message,
    expected_result,
):
    result = jujulib.JujuHelper._is_desired_status_achieved(
        application_status,
        unit_list,
        expected_status,
        expected_agent_status,
        expected_workload_status_message,
    )
    assert result == expected_result


def test_is_desired_status_achieved_for_zero_scaled_application():
    """A caller may accept an app with no units when its scale is zero."""
    application_status = Mock(
        units={}, subordinate_to=[], app_status=Mock(current="unknown"), scale=0
    )

    assert not jujulib.JujuHelper._is_desired_status_achieved(
        application_status, [], {"active"}
    )
    assert jujulib.JujuHelper._is_desired_status_achieved(
        application_status,
        [],
        {"active"},
        allow_zero_scale=True,
    )
    subordinate_status = Mock(
        units={},
        subordinate_to=["parent"],
        app_status=Mock(current="blocked"),
        scale=0,
    )
    assert not jujulib.JujuHelper._is_desired_status_achieved(
        subordinate_status,
        [],
        {"active"},
        allow_zero_scale=True,
    )
    scaled_status = Mock(
        units={}, subordinate_to=[], app_status=Mock(current="unknown"), scale=1
    )
    assert not jujulib.JujuHelper._is_desired_status_achieved(
        scaled_status,
        [],
        {"active"},
        allow_zero_scale=True,
    )
    draining_status = Mock(
        units={
            "app1/0": Mock(
                workload_status=Mock(current="blocked"),
                juju_status=Mock(current="idle"),
            )
        },
        subordinate_to=[],
        app_status=Mock(current="unknown"),
        scale=0,
    )
    assert not jujulib.JujuHelper._is_desired_status_achieved(
        draining_status,
        [],
        {"active"},
        allow_zero_scale=True,
    )


def test_status_error_is_not_ready_at_zero_scale():
    app = jubilant.statustypes.AppStatus._from_dict({"status-error": "unavailable"})

    assert not jujulib.JujuHelper._is_desired_status_achieved(
        app, [], {"active"}, allow_zero_scale=True
    )


def test_is_desired_status_achieved_waits_for_last_zero_scale_unit():
    """An app scaling to zero is not settled while a unit is still active."""
    application_status = Mock(
        units={
            "app1/0": Mock(
                workload_status=Mock(current="active", message=""),
                juju_status=Mock(current="idle"),
            )
        },
        subordinate_to=[],
        app_status=Mock(current="active"),
        scale=0,
    )

    assert not jujulib.JujuHelper._is_desired_status_achieved(
        application_status,
        [],
        {"active"},
        allow_zero_scale=True,
    )


def test_is_desired_status_achieved_zero_scale_keeps_requested_units():
    """A caller waiting for a specific unit is not satisfied by zero scale."""
    application_status = Mock(
        units={}, subordinate_to=[], app_status=Mock(current="unknown"), scale=0
    )

    assert not jujulib.JujuHelper._is_desired_status_achieved(
        application_status,
        ["app1/0"],
        {"active"},
        allow_zero_scale=True,
    )


def test_wait_until_desired_status_zero_scale_ignored_on_machine_model(
    jhelper: jujulib.JujuHelper, juju, status
):
    """Machine models report scale 0 for applications that have units."""
    status = dataclasses.replace(
        status, model=dataclasses.replace(status.model, type="iaas")
    )
    status.apps["app1"] = Mock(
        units={
            "app1/0": Mock(
                workload_status=Mock(current="active", message=""),
                juju_status=Mock(current="idle"),
            )
        },
        subordinate_to=[],
        app_status=Mock(current="active"),
        scale=0,
    )
    ready_results = []

    def wait_for_status(ready, model, **kwargs):
        ready_results.append(ready(status))

    jhelper._wait = Mock(side_effect=wait_for_status)
    jhelper.wait_until_desired_status(
        "test-model",
        ["app1"],
        status=["active"],
        overlay={"app1": {"allow_zero_scale": True}},
    )

    assert ready_results == [True]


def test_wait_until_desired_status_zero_scale_overlay_reaches_status_callback(
    jhelper: jujulib.JujuHelper, juju, status
):
    """The per-app flag is passed through to the status check."""
    status.apps["app1"] = jubilant.statustypes.AppStatus._from_dict(
        {
            "charm": "mysql-router-k8s",
            "charm-origin": "charmhub",
            "charm-name": "mysql-router-k8s",
            "charm-rev": 1,
            "exposed": False,
        }
    )
    assert status.apps["app1"].scale == 0
    assert status.apps["app1"].units == {}
    ready_results = []

    def wait_for_status(ready, model, **kwargs):
        ready_results.append(ready(status))

    jhelper._wait = Mock(side_effect=wait_for_status)
    jhelper.wait_until_desired_status(
        "test-model",
        ["app1"],
        status=["active"],
        overlay={"app1": {"allow_zero_scale": True}},
    )

    assert ready_results == [True]
    jhelper._wait.assert_called_once()


def test_wait_until_active_zero_scale_overlay_reaches_status_callback(
    jhelper: jujulib.JujuHelper, status
):
    """wait_until_active forwards the per-app zero-scale setting."""
    status.apps["app1"] = jubilant.statustypes.AppStatus._from_dict(
        {
            "charm": "mysql-router-k8s",
            "charm-origin": "charmhub",
            "charm-name": "mysql-router-k8s",
            "charm-rev": 1,
            "exposed": False,
        }
    )
    assert status.apps["app1"].scale == 0
    assert status.apps["app1"].units == {}
    ready_results = []

    def wait_for_status(ready, model, **kwargs):
        ready_results.append(ready(status))

    jhelper._wait = Mock(side_effect=wait_for_status)
    jhelper.wait_until_active("test-model", apps=["app1"])
    jhelper.wait_until_active(
        "test-model",
        apps=["app1"],
        overlay={"app1": {"allow_zero_scale": True}},
    )

    assert ready_results == [False, True]


def test_wait_until_desired_status_overlay_overrides_status(
    jhelper: jujulib.JujuHelper, juju, status
):
    """Test overlay overrides status for a specific app."""
    status.apps["app1"] = Mock(
        units={
            "app1/0": Mock(
                workload_status=Mock(current="blocked"),
                juju_status=Mock(current="idle"),
            ),
        },
        subordinate_to=[],
        scale=1,
    )
    status.apps["app2"] = Mock(
        units={
            "app2/0": Mock(
                workload_status=Mock(current="active"),
                juju_status=Mock(current="idle"),
            ),
        },
        subordinate_to=[],
        scale=1,
    )

    # app1 is blocked, but overlay allows it; app2 must be active (global default)
    jhelper.wait_until_desired_status(
        "test-model",
        ["app1", "app2"],
        status=["active"],
        overlay={"app1": {"status": ["active", "blocked"]}},
    )

    juju.wait.assert_called_once()


def test_wait_until_desired_status_overlay_none_falls_back(
    jhelper: jujulib.JujuHelper, juju, status
):
    """Test overlay with None status falls back to global defaults."""
    status.apps["app1"] = Mock(
        units={
            "app1/0": Mock(
                workload_status=Mock(current="active"),
                juju_status=Mock(current="idle"),
            ),
        },
        subordinate_to=[],
        scale=1,
    )

    # overlay has status=None, so global default {"active"} should be used
    jhelper.wait_until_desired_status(
        "test-model",
        ["app1"],
        status=["active"],
        overlay={"app1": {"status": None}},
    )

    juju.wait.assert_called_once()


def test_wait_until_desired_status_no_overlay_uses_global(
    jhelper: jujulib.JujuHelper, juju, status
):
    """Test apps without overlay entries use global defaults."""
    status.apps["app1"] = Mock(
        units={
            "app1/0": Mock(
                workload_status=Mock(current="active"),
                juju_status=Mock(current="idle"),
            ),
        },
        subordinate_to=[],
        scale=1,
    )

    # overlay is provided but doesn't contain app1
    jhelper.wait_until_desired_status(
        "test-model",
        ["app1"],
        status=["active"],
        overlay={"other_app": {"status": ["blocked"]}},
    )

    juju.wait.assert_called_once()


def test_wait_until_desired_status_overlay_ignored_for_unknown_app(
    jhelper: jujulib.JujuHelper, juju, status, caplog
):
    """Test overlay keys not in apps list are ignored with a debug message."""
    status.apps["app1"] = Mock(
        units={
            "app1/0": Mock(
                workload_status=Mock(current="active"),
                juju_status=Mock(current="idle"),
            ),
        },
        subordinate_to=[],
        scale=1,
    )

    with caplog.at_level("DEBUG", logger="sunbeam.core.juju"):
        jhelper.wait_until_desired_status(
            "test-model",
            ["app1"],
            status=["active"],
            overlay={
                "app1": {"status": ["active"]},
                "unknown_app": {"status": ["blocked"]},
            },
        )

    assert "unknown_app" in caplog.text
    assert "will be ignored" in caplog.text
    juju.wait.assert_called_once()


def test_wait_until_desired_status_overlay_units(
    jhelper: jujulib.JujuHelper, juju, status
):
    """Test overlay with units override."""
    status.apps["app1"] = Mock(
        units={
            "app1/0": Mock(
                workload_status=Mock(current="active"),
                juju_status=Mock(current="idle"),
            ),
            "app1/1": Mock(
                workload_status=Mock(current="blocked"),
                juju_status=Mock(current="idle"),
            ),
        },
        subordinate_to=[],
        scale=2,
    )

    # Only check app1/0 via overlay units override; app1/1 is blocked but ignored
    jhelper.wait_until_desired_status(
        "test-model",
        ["app1"],
        status=["active"],
        overlay={"app1": {"units": ["app1/0"]}},
    )

    juju.wait.assert_called_once()


def test_get_relation_map(jhelper, status, juju):
    status.apps["app"] = Mock(units={"app/0": Mock(leader=True)})
    juju.exec = Mock(
        side_effect=[
            Mock(return_code=0, stdout="121"),
            Mock(return_code=0, stdout="traefik/0"),
        ]
    )

    relation_map = jhelper.get_relation_map("app", "certificates", "test-model")
    expected_map = {"121": "traefik/0"}
    assert relation_map == expected_map


def test_get_relation_map_no_leader(jhelper, status):
    status.apps["app"] = Mock(units={"app/0": Mock(leader=False)})

    with pytest.raises(jujulib.JujuException):
        jhelper.get_relation_map("app", "certificates", "test-model")


def test_get_relation_map_exec_fail(jhelper, status, juju):
    status.apps["app"] = Mock(units={"app/0": Mock(leader=True)})
    juju.exec = Mock(side_effect=jubilant.TaskError("exec failed"))

    with pytest.raises(jujulib.JujuException):
        jhelper.get_relation_map("app", "certificates", "test-model")


def test_get_relation_map_exec_returns_nonzero(jhelper, status, juju):
    status.apps["app"] = Mock(units={"app/0": Mock(leader=True)})
    juju.exec = Mock(
        side_effect=[
            Mock(return_code=1, stdout=""),
            Mock(return_code=0, stdout="traefik/0"),
        ]
    )

    with pytest.raises(jujulib.JujuException):
        jhelper.get_relation_map("app", "certificates", "test-model")


def test_get_relation_map_no_related_units(jhelper, status):
    status.apps["app"] = Mock(
        units={"app/0": Mock(leader=True), "app/1": Mock(leader=False)}
    )

    with pytest.raises(jujulib.JujuException):
        jhelper.get_relation_map("app", "certificates", "test-model")


# ---------------------------------------------------------------------------
# build_pre_status_overlay
# ---------------------------------------------------------------------------


def test_build_pre_status_overlay_empty_apps():
    result = jujulib.build_pre_status_overlay([], {})
    assert result == {}


def test_build_pre_status_overlay_prior_differs_from_active():
    result = jujulib.build_pre_status_overlay(["app1"], {"app1": "waiting"})
    assert set(result["app1"]["status"]) == {"waiting", "active"}


def test_build_pre_status_overlay_prior_is_active():
    result = jujulib.build_pre_status_overlay(["app1"], {"app1": "active"})
    assert result["app1"]["status"] == ["active"]


def test_build_pre_status_overlay_missing_pre_status_defaults_to_active():
    result = jujulib.build_pre_status_overlay(["app1"], {})
    assert result["app1"]["status"] == ["active"]


def test_build_pre_status_overlay_base_overlay_status_merged():
    base = {"app1": {"status": ["maintenance"]}}
    result = jujulib.build_pre_status_overlay(
        ["app1"], {"app1": "waiting"}, base_overlay=base
    )
    assert set(result["app1"]["status"]) == {"maintenance", "waiting", "active"}


def test_build_pre_status_overlay_traefik_blocked_before_refresh():
    """Pre-refresh 'blocked' is merged into the traefik special-case overlay.

    If traefik was blocked before the refresh (e.g. missing IPAddressPool),
    the wait should not time-out: 'blocked' must appear in the accepted
    statuses even though TRAEFIK_OVERLAY seeds the base with only
    ['active', 'maintenance'].
    """
    base = {
        "traefik-public": {
            "status": ["active", "maintenance"],
            "agent_status": ["idle", "executing"],
        }
    }
    result = jujulib.build_pre_status_overlay(
        ["traefik-public"], {"traefik-public": "blocked"}, base_overlay=base
    )
    assert set(result["traefik-public"]["status"]) == {
        "active",
        "maintenance",
        "blocked",
    }
    assert result["traefik-public"]["agent_status"] == ["idle", "executing"]


def test_build_pre_status_overlay_base_overlay_other_keys_preserved():
    base = {"app1": {"agent_status": ["idle"]}}
    result = jujulib.build_pre_status_overlay(
        ["app1"], {"app1": "waiting"}, base_overlay=base
    )
    assert result["app1"]["agent_status"] == ["idle"]
    assert set(result["app1"]["status"]) == {"waiting", "active"}


def test_build_pre_status_overlay_none_base_overlay():
    result = jujulib.build_pre_status_overlay(
        ["app1"], {"app1": "blocked"}, base_overlay=None
    )
    assert set(result["app1"]["status"]) == {"blocked", "active"}


def test_build_pre_status_overlay_multiple_apps():
    result = jujulib.build_pre_status_overlay(
        ["app1", "app2"],
        {"app1": "waiting", "app2": "active"},
    )
    assert set(result["app1"]["status"]) == {"waiting", "active"}
    assert result["app2"]["status"] == ["active"]


# ---------------------------------------------------------------------------
# JujuHelper.snapshot_workload_status
# ---------------------------------------------------------------------------


def test_snapshot_workload_status_returns_app_statuses(jhelper, status):
    app_mock = Mock()
    app_mock.app_status.current = "waiting"
    status.apps["app1"] = app_mock
    result = jhelper.snapshot_workload_status("test-model", ["app1"])
    assert result == {"app1": "waiting"}


def test_snapshot_workload_status_skips_missing_apps(jhelper):
    result = jhelper.snapshot_workload_status("test-model", ["missing-app"])
    assert result == {}


def test_snapshot_workload_status_empty_app_list(jhelper):
    result = jhelper.snapshot_workload_status("test-model", [])
    assert result == {}


def test_snapshot_workload_status_multiple_apps(jhelper, status):
    app1 = Mock()
    app1.app_status.current = "active"
    app2 = Mock()
    app2.app_status.current = "blocked"
    status.apps["app1"] = app1
    status.apps["app2"] = app2
    result = jhelper.snapshot_workload_status("test-model", ["app1", "app2"])
    assert result == {"app1": "active", "app2": "blocked"}


def test_snapshot_workload_status_mixed_present_and_absent(jhelper, status):
    app_mock = Mock()
    app_mock.app_status.current = "active"
    status.apps["present"] = app_mock
    result = jhelper.snapshot_workload_status("test-model", ["present", "absent"])
    assert result == {"present": "active"}


def _machine_app(charm: str, **extra) -> dict:
    """Minimal machine-model application status, as `juju status` reports it."""
    return {
        "charm": charm,
        "charm-origin": "charmhub",
        "charm-name": charm,
        "charm-rev": 1,
        "exposed": False,
        **extra,
    }


def _machine_status(subordinates_by_principal: dict) -> jubilant.statustypes.Status:
    """Build a status where sunbeam-machine units carry ubuntu-pro subordinates.

    :subordinates_by_principal: principal unit -> {sub unit: (status, message)}
    """
    units = {
        principal: {
            "machine": str(i),
            "subordinates": {
                name: {"workload-status": {"current": current, "message": message}}
                for name, (current, message) in subs.items()
            },
        }
        for i, (principal, subs) in enumerate(subordinates_by_principal.items())
    }
    return jubilant.statustypes.Status._from_dict(
        {
            "model": {
                "name": "test-model",
                "controller": "test-controller",
                "cloud": "localhost",
                "version": "3.6.29",
                "type": "iaas",
                "model-status": {},
            },
            "machines": {},
            "applications": {
                "sunbeam-machine": _machine_app("sunbeam-machine", units=units),
                "ubuntu-pro": _machine_app(
                    "ubuntu-pro", **{"subordinate-to": ["sunbeam-machine"]}
                ),
            },
        }
    )


DETACHED = ("blocked", "No token configured")


@pytest.mark.parametrize(
    "subordinates, expected",
    [
        (
            {
                "sunbeam-machine/0": {"ubuntu-pro/0": DETACHED},
                "sunbeam-machine/1": {"ubuntu-pro/1": DETACHED},
            },
            {},
        ),
        (
            {
                "sunbeam-machine/0": {"ubuntu-pro/0": DETACHED},
                "sunbeam-machine/1": {
                    "ubuntu-pro/1": ("active", "Attached (esm-infra)")
                },
            },
            {"ubuntu-pro/1": "active: Attached (esm-infra)"},
        ),
        (
            # Blocked for another reason, e.g. a failed attach before the hook ran
            {"sunbeam-machine/0": {"ubuntu-pro/0": ("blocked", "attach failed")}},
            {"ubuntu-pro/0": "blocked: attach failed"},
        ),
        (
            # Other subordinates on the same machine are ignored
            {
                "sunbeam-machine/0": {
                    "ubuntu-pro/0": DETACHED,
                    "openstack-hypervisor/0": ("active", ""),
                }
            },
            {},
        ),
        (
            # While related, every principal unit must have the subordinate
            {
                "sunbeam-machine/0": {"ubuntu-pro/0": DETACHED},
                "sunbeam-machine/1": {},
            },
            {"sunbeam-machine/1": "no ubuntu-pro unit"},
        ),
    ],
)
def test_pending_subordinate_units(subordinates, expected):
    status = _machine_status(subordinates)

    pending = jujulib.JujuHelper._pending_subordinate_units(
        status,
        "sunbeam-machine",
        "ubuntu-pro",
        ["blocked"],
        ["No token configured"],
    )

    assert pending == expected


def test_pending_subordinate_units_missing_principal():
    status = _machine_status({"sunbeam-machine/0": {"ubuntu-pro/0": DETACHED}})
    status.apps.pop("sunbeam-machine")

    with pytest.raises(jujulib.JujuException, match="'sunbeam-machine' not found"):
        jujulib.JujuHelper._pending_subordinate_units(
            status, "sunbeam-machine", "ubuntu-pro", ["blocked"]
        )


@pytest.mark.parametrize("change", ["unrelated", "removed"])
def test_pending_subordinate_units_without_units(change):
    """No subordinate units exist when it is unrelated or removed."""
    status = _machine_status({"sunbeam-machine/0": {}})
    if change == "unrelated":
        status.apps["ubuntu-pro"].subordinate_to.clear()
    else:
        status.apps.pop("ubuntu-pro")

    assert (
        jujulib.JujuHelper._pending_subordinate_units(
            status, "sunbeam-machine", "ubuntu-pro", ["blocked"]
        )
        == {}
    )


def test_wait_subordinate_units_status_ready(jhelper: jujulib.JujuHelper, juju):
    status = _machine_status({"sunbeam-machine/0": {"ubuntu-pro/0": DETACHED}})

    def _wait(ready, **kwargs):
        assert ready(status)

    juju.wait.side_effect = _wait

    jhelper.wait_subordinate_units_status(
        "test-model",
        "sunbeam-machine",
        "ubuntu-pro",
        ["blocked"],
        ["No token configured"],
        timeout=60,
    )

    juju.wait.assert_called_once()


def test_wait_subordinate_units_status_timeout(jhelper: jujulib.JujuHelper, juju):
    status = _machine_status(
        {
            "sunbeam-machine/0": {"ubuntu-pro/0": DETACHED},
            "sunbeam-machine/1": {"ubuntu-pro/1": ("active", "Attached (esm-infra)")},
        }
    )

    def _wait(ready, **kwargs):
        assert not ready(status)
        raise TimeoutError("jubilant timeout")

    juju.wait.side_effect = _wait

    with pytest.raises(TimeoutError) as exc:
        jhelper.wait_subordinate_units_status(
            "test-model",
            "sunbeam-machine",
            "ubuntu-pro",
            ["blocked"],
            ["No token configured"],
            timeout=60,
        )

    assert "ubuntu-pro/1 (active: Attached (esm-infra))" in str(exc.value)
    assert "ubuntu-pro/0" not in str(exc.value)


class TestDeploySubordinate:
    """Deploy goes through jubilant's real argument building."""

    @pytest.fixture
    def juju(self):
        juju = jubilant.Juju()
        juju.cli = MagicMock(return_value="")
        return juju

    @pytest.fixture
    def helper(self, juju):
        helper = jujulib.JujuHelper.__new__(jujulib.JujuHelper)
        helper.controller = "test"
        helper._juju = juju
        helper.models = Mock(
            return_value=[
                {"short-name": "infra", "name": "admin/infra", "model-uuid": "u1"}
            ]
        )
        return helper

    def test_subordinate_sends_no_units_or_placement(self, helper, juju):
        helper.deploy(
            "chrony-client",
            "chrony-client",
            "infra",
            channel="latest/stable",
            base="ubuntu@24.04",
            subordinate=True,
        )

        args = juju.cli.call_args.args
        assert args[:3] == ("deploy", "chrony-client", "chrony-client")
        assert "--num-units" not in args
        assert "-n" not in args
        assert "--to" not in args

    def test_principal_still_sends_units(self, helper, juju):
        helper.deploy("app", "charm", "infra", num_units=3, to=["0", "1", "2"])

        args = juju.cli.call_args.args
        assert args[args.index("--num-units") + 1] == "3"
        assert args[args.index("--to") + 1] == "0,1,2"

    @pytest.mark.parametrize(
        "kwargs", [{"num_units": 0}, {"num_units": 2}, {"to": ["0"]}]
    )
    def test_subordinate_rejects_units_or_placement(self, helper, juju, kwargs):
        with pytest.raises(ValueError):
            helper.deploy("sub", "sub", "infra", subordinate=True, **kwargs)
        juju.cli.assert_not_called()
