# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import Mock

import jubilant.statustypes as status_types
import pytest

from sunbeam.core.juju import ApplicationReadiness, JujuException, JujuHelper


def application(units, status="active", subordinate_to=(), message="", scale=0):
    return status_types.AppStatus(
        charm="test",
        charm_origin="charmhub",
        charm_name="test",
        charm_rev=1,
        exposed=False,
        units=units,
        app_status=status_types.StatusInfo(current=status, message=message),
        subordinate_to=list(subordinate_to),
        scale=scale,
    )


def unit(machine="0", agent="idle", workload="active", subordinates=None, message=""):
    return status_types.UnitStatus(
        machine=machine,
        juju_status=status_types.StatusInfo(current=agent),
        workload_status=status_types.StatusInfo(current=workload, message=message),
        subordinates=subordinates or {},
    )


def model(apps, model_type="iaas"):
    return status_types.Status(
        model=status_types.ModelStatus._from_dict(
            {
                "name": "test",
                "controller": "test",
                "cloud": "test",
                "region": "test",
                "type": model_type,
                "version": "3.6",
            }
        ),
        machines={},
        apps=apps,
    )


@pytest.fixture
def subordinate_status():
    """Three nodes with distinct collector attachments on each machine."""
    apps = {}
    number = 0
    for principal in ("k8s", "microceph", "sunbeam-machine"):
        units = {}
        for machine in range(3):
            units[f"{principal}/{machine}"] = unit(
                str(machine), subordinates={f"collector/{number}": unit()}
            )
            number += 1
        apps[principal] = application(units)
    apps["collector"] = application({}, subordinate_to=list(apps))
    return model(apps)


def test_subordinate_coverage_on_every_principal(subordinate_status):
    requirement = ApplicationReadiness(
        principals={"k8s": 3, "microceph": 3, "sunbeam-machine": 3}
    )
    assert requirement.pending(subordinate_status, "collector") == []
    # Eight other idle units must not hide a missing attachment on machine 2.
    subordinate_status.apps["microceph"].units["microceph/2"].subordinates.clear()
    assert any(
        "microceph/2" in message
        for message in requirement.pending(subordinate_status, "collector")
    )


@pytest.mark.parametrize("agent", ["executing", "error", "", "allocating"])
def test_one_unsettled_subordinate_blocks_readiness(subordinate_status, agent):
    parent = subordinate_status.apps["k8s"].units["k8s/1"]
    parent.subordinates["collector/1"] = unit(agent=agent)
    assert any(
        "collector/1: agent" in message
        for message in ApplicationReadiness().pending(subordinate_status, "collector")
    )


@pytest.mark.parametrize(
    "agent,ready", [("idle", True), ("executing", False), ("error", False)]
)
def test_hardware_observer_blocked_exception(agent, ready):
    status = model(
        {
            "machine": application(
                {
                    "machine/0": unit(
                        subordinates={
                            "hardware-observer/0": unit(agent=agent, workload="blocked")
                        }
                    )
                }
            ),
            "hardware-observer": application({}, "blocked", ["machine"]),
        }
    )
    requirement = ApplicationReadiness(
        status=["active", "blocked"], principals={"machine": 1}
    )
    assert (not requirement.pending(status, "hardware-observer")) is ready
    assert ApplicationReadiness().pending(status, "hardware-observer")


def test_missing_and_zero_units_are_explicit():
    status = model({"app": application({})})
    assert ApplicationReadiness().pending(status, "missing")
    assert ApplicationReadiness().pending(status, "app")
    assert ApplicationReadiness(units=0).pending(status, "app") == []
    assert ApplicationReadiness(units=1).pending(status, "app")


@pytest.mark.parametrize(
    "scale,observed,expected",
    [
        (3, 3, 3),
        (3, 2, 3),
        (0, 0, 1),
    ],
)
def test_kubernetes_readiness_requires_application_scale(scale, observed, expected):
    units = {f"app/{number}": unit() for number in range(observed)}
    status = model({"app": application(units, scale=scale)}, model_type="caas")
    pending = ApplicationReadiness().pending(status, "app")
    assert pending == (
        []
        if observed == expected
        else [f"app: expected {expected} units, observed {observed}"]
    )


@pytest.mark.parametrize("agent", ["executing", "error"])
def test_allowed_workload_status_does_not_relax_agent_status(agent):
    app = application(
        {
            "app/0": unit(
                agent=agent, workload="blocked", message="Awaiting operator input"
            )
        },
        "blocked",
        message="Awaiting operator input",
    )
    requirement = ApplicationReadiness(status=["active", "blocked"])
    assert requirement.pending(model({"app": app}), "app") == [
        f"app/0: agent {agent!r} ()"
    ]


def test_workload_status_checks_application_and_every_unit():
    app = application(
        {
            "app/0": unit(),
            "app/1": unit(workload="error", message="Unexpected failure"),
        },
        "blocked",
        message="Awaiting operator input",
    )
    requirement = ApplicationReadiness(status=["active", "blocked"])
    assert requirement.pending(model({"app": app}), "app") == [
        "app/1: workload 'error' (Unexpected failure)"
    ]
    app.units["app/1"] = unit(workload="blocked", message="Awaiting operator input")
    app = application(app.units, "error", message="Unexpected application failure")
    assert requirement.pending(model({"app": app}), "app") == [
        "app: workload 'error' (Unexpected application failure)"
    ]


@pytest.mark.parametrize("requirements", [{}, {"test": {}}])
def test_empty_scope_does_not_report_ready(requirements):
    with pytest.raises(ValueError, match="No application readiness targets"):
        JujuHelper.wait_until_models_ready(Mock(spec=JujuHelper), requirements, 60)


def test_placement_and_relation_coverage():
    status = model({"app": application({"app/0": unit()})})
    requirement = ApplicationReadiness(
        machines=["0", "1"], relations={"logging": {"collector"}}
    )
    pending = requirement.pending(status, "app")
    assert any("expected machines" in message for message in pending)
    assert any("expected 2 units" in message for message in pending)
    assert any(
        "logging: relation to collector missing" in message for message in pending
    )


@pytest.fixture
def clock(mocker):
    current = [0.0]
    mocker.patch("sunbeam.core.juju.time.monotonic", side_effect=lambda: current[0])
    mocker.patch(
        "sunbeam.core.juju.time.sleep",
        side_effect=lambda seconds: current.__setitem__(0, current[0] + seconds),
    )
    return current


def test_models_rechecked_until_all_pass_three_rounds(clock):
    ready = model({"app": application({"app/0": unit()})})
    busy = model({"app": application({"app/0": unit(agent="executing")})})
    helper = Mock(spec=JujuHelper)
    helper._readiness_status.side_effect = [
        ready,
        busy,
        busy,
        ready,
        ready,
        ready,
        ready,
        ready,
        ready,
        ready,
    ]
    progress = Mock()
    JujuHelper.wait_until_models_ready(
        helper,
        {
            "first": {"app": ApplicationReadiness()},
            "second": {"app": ApplicationReadiness()},
        },
        timeout=60,
        progress=progress,
    )
    assert [call.args[0] for call in helper._readiness_status.call_args_list] == [
        "first",
        "second",
    ] * 5
    assert clock[0] == 40
    updates = [call.args[0] for call in progress.call_args_list]
    assert "second/app/0: agent 'executing'" in updates[0]
    assert "first/app/0: agent 'executing'" in updates[1]
    assert updates[2:] == [
        "Confirming feature readiness (1/3)",
        "Confirming feature readiness (2/3)",
    ]


def test_membership_change_restarts_consecutive_successes(clock):
    first = model({"app": application({"app/0": unit()})})
    second = model({"app": application({"app/1": unit()})})
    helper = Mock(spec=JujuHelper)
    helper._readiness_status.side_effect = [first, second, second, second]
    JujuHelper.wait_until_models_ready(
        helper, {"test": {"app": ApplicationReadiness()}}, timeout=60
    )
    assert helper._readiness_status.call_count == 4


def test_failed_sample_restarts_consecutive_successes(clock):
    ready = model({"app": application({"app/0": unit()})})
    helper = Mock(spec=JujuHelper)
    helper._readiness_status.side_effect = [
        ready,
        JujuException("unavailable"),
        ready,
        ready,
        ready,
    ]
    JujuHelper.wait_until_models_ready(
        helper, {"test": {"app": ApplicationReadiness()}}, timeout=60
    )
    assert helper._readiness_status.call_count == 5


def test_timeout_is_shared_and_reports_pending_unit(clock):
    helper = Mock(spec=JujuHelper)
    helper._readiness_status.return_value = model(
        {"app": application({"app/0": unit(agent="executing")})}
    )
    with pytest.raises(TimeoutError, match="first/app/0: agent 'executing'"):
        JujuHelper.wait_until_models_ready(
            helper,
            {
                "first": {"app": ApplicationReadiness()},
                "second": {"app": ApplicationReadiness()},
            },
            timeout=25,
        )
    assert clock[0] == 25
    assert helper._readiness_status.call_count == 6


def test_consumed_offer_is_checked_by_url_and_local_relation():
    collector = application({"collector/0": unit()})
    collector.relations["export"] = [
        status_types.AppStatusRelation(related_app="alias")
    ]
    observed = model({"collector": collector})
    observed.app_endpoints["alias"] = status_types.RemoteAppStatus(
        url="remote:owner/cos.prometheus"
    )
    requirement = ApplicationReadiness(
        offer_relations={"export": "remote:owner/cos.prometheus"}
    )
    assert requirement.pending(observed, "collector") == []
    observed.app_endpoints["alias"] = status_types.RemoteAppStatus(
        url="other:owner/cos.prometheus"
    )
    assert requirement.pending(observed, "collector")


def test_zero_unit_application_still_needs_same_controller_offer_relation():
    collector = application({}, status="unknown")
    observed = model({"collector": collector})
    observed.app_endpoints["alias"] = status_types.RemoteAppStatus(
        url="test:owner/cos.prometheus"
    )
    requirement = ApplicationReadiness(
        units=0, offer_relations={"export": "owner/cos.prometheus"}
    )
    assert requirement.pending(observed, "collector") == [
        "collector:export: relation to the configured offer missing"
    ]
    collector.relations["export"] = [
        status_types.AppStatusRelation(related_app="alias")
    ]
    assert requirement.pending(observed, "collector") == []


def test_zero_unit_principal_and_missing_principal_are_distinct():
    workload = application(
        {
            "microovn-arm64/0": unit(subordinates={"collector/0": unit()}),
        }
    )
    observed = model(
        {
            "microovn": application({}, status="unknown"),
            "microovn-arm64": workload,
            "collector": application({}, subordinate_to=["microovn", "microovn-arm64"]),
        }
    )
    requirement = ApplicationReadiness(principals={"microovn": 0, "microovn-arm64": 1})
    assert requirement.pending(observed, "collector") == []
    del observed.apps["microovn-arm64"]
    assert requirement.pending(observed, "collector")


def test_wait_bounds_each_status_request_by_remaining_budget(clock):
    helper = Mock(spec=JujuHelper)

    def time_out(model, timeout):
        clock[0] += timeout
        raise JujuException("status request timed out")

    helper._readiness_status.side_effect = time_out
    with pytest.raises(TimeoutError, match="first: status unavailable"):
        JujuHelper.wait_until_models_ready(
            helper,
            {
                "first": {"app": ApplicationReadiness()},
                "second": {"app": ApplicationReadiness()},
            },
            timeout=7,
        )
    helper._readiness_status.assert_called_once_with("first", 7)
    assert clock[0] == 7


def test_final_round_must_finish_within_deadline(clock):
    helper = Mock(spec=JujuHelper)
    ready = model({"app": application({"app/0": unit()})})

    def sample(model, timeout):
        if helper._readiness_status.call_count == 3:
            clock[0] += timeout
        return ready

    helper._readiness_status.side_effect = sample
    with pytest.raises(TimeoutError, match="budget exhausted during the final round"):
        JujuHelper.wait_until_models_ready(
            helper, {"test": {"app": ApplicationReadiness()}}, timeout=25
        )
    assert clock[0] == 25
    assert helper._readiness_status.call_count == 3


def test_readiness_status_runs_one_bounded_juju_command(mocker, clock):
    import subprocess

    helper = JujuHelper(Mock())
    helper.controller = "controller"
    run = mocker.patch(
        "sunbeam.core.juju.subprocess.run",
        side_effect=subprocess.TimeoutExpired("juju status", 5),
    )
    with pytest.raises(JujuException, match="status request timed out"):
        helper._readiness_status("owner/openstack", 5)
    run.assert_called_once_with(
        [
            helper._juju.cli_binary,
            "status",
            "--model",
            "controller:owner/openstack",
            "--format",
            "json",
        ],
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=5,
    )


def test_offer_endpoint_is_checked_even_when_offer_has_the_right_url():
    collector = application({"collector/0": unit()})
    collector.relations["export"] = [
        status_types.AppStatusRelation(related_app="alias")
    ]
    observed = model({"collector": collector})
    observed.app_endpoints["alias"] = status_types.RemoteAppStatus(
        url="remote.example:owner/cos.prometheus",
        relations={"other-endpoint": ["collector"]},
    )
    requirement = ApplicationReadiness(
        offer_relations={"export": "remote.example:owner/cos.prometheus:receive"}
    )
    assert requirement.pending(observed, "collector")
    observed.app_endpoints["alias"].relations["receive"] = ["collector"]
    assert requirement.pending(observed, "collector") == []
    collector.relations.clear()
    assert requirement.pending(observed, "collector")


def test_status_lookup_qualifies_model_for_a_non_owner_user(mocker, clock):
    helper = JujuHelper(Mock())
    helper.controller = "my-controller"

    def juju(args, timeout):
        if args[0] == "models":
            clock[0] += 2
            return {"models": [{"short-name": "openstack", "name": "admin/openstack"}]}
        return {
            "model": {
                "name": "openstack",
                "controller": "my-controller",
                "cloud": "k8s",
                "region": "local",
                "type": "caas",
                "version": "3.6.31",
            },
            "applications": {},
            "machines": {},
        }

    cli = mocker.patch.object(helper, "_readiness_cli", side_effect=juju)
    helper._readiness_status("openstack", 5)
    helper._readiness_status("openstack", 5)

    assert [call.args for call in cli.call_args_list] == [
        (["models", "--all", "--controller", "my-controller"], 5),
        (["status", "--model", "my-controller:admin/openstack"], 3),
        (["status", "--model", "my-controller:admin/openstack"], 5),
    ]


def test_duplicate_placements_expect_one_unit_per_machine():
    status = model({"app": application({"app/0": unit("0"), "app/1": unit("1")})})
    requirement = ApplicationReadiness(machines=["0", "0", "1"])
    assert requirement.pending(status, "app") == []


@pytest.mark.parametrize(
    "section", ["machines", "applications", "application-endpoints"]
)
def test_malformed_status_is_reported_as_unavailable(mocker, clock, section):
    helper = JujuHelper(Mock())
    payload = {
        "model": {
            "name": "openstack",
            "controller": "test",
            "cloud": "k8s",
            "type": "caas",
            "version": "3.6.31",
        },
        "applications": {},
        "machines": {},
        "application-endpoints": {},
    }
    # Core sections can be null in an incomplete snapshot. A malformed
    # nonempty remote-application section also fails inside Jubilant.
    payload[section] = ["invalid"] if section == "application-endpoints" else None
    cli = mocker.patch.object(helper, "_readiness_cli", return_value=payload)

    with pytest.raises(TimeoutError, match="admin/openstack: status unavailable"):
        helper.wait_until_models_ready(
            {"admin/openstack": {"app": ApplicationReadiness()}}, timeout=15
        )
    assert cli.call_count == 2
