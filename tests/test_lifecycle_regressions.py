"""Contract checks for state, lifecycle failures, storage boundaries and output."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import ImageNotFound

from pg_stand.cli import main
from pg_stand.config import load_config
from pg_stand.credentials import clean_credentials
from pg_stand.database_credentials import generate_database_credentials, read_database_credentials
from pg_stand.errors import DockerRuntimeError, PreconditionError
from pg_stand.runtime import StandManager

CONFIGS = Path(__file__).resolve().parents[1] / "src/pg_stand/configs"


def manager(tmp_path, profile="single"):
    config = load_config(CONFIGS / (profile + ".yaml"), project_directory=tmp_path)
    client = MagicMock()
    client.containers.list.return_value = []
    return StandManager(config, client=client, output=lambda _: None)


@pytest.mark.parametrize("kind", ["unowned", "extra", "foreign", "symlink", "unknown-node"])
def test_clean_rejects_unmanaged_storage_before_stopping_any_node(tmp_path, kind):
    m = manager(tmp_path)
    root = m.config.storage_root
    if kind == "unowned":
        (root / "primary/data").mkdir(parents=True)
        (root / "primary/data/valuable").write_text("leave intact")
    elif kind == "symlink":
        root.parent.mkdir()
        (tmp_path / "other").mkdir()
        root.symlink_to(tmp_path / "other", target_is_directory=True)
    else:
        m._check_storage_owner(claim=True)
        if kind == "extra":
            (root / "stand.yaml").write_text("profile")
        elif kind == "foreign":
            (root / ".pg-stand-owner.json").write_text("{}")
        else:
            (root / "primary").mkdir()
            (root / "primary/notes.txt").write_text("notes")
    with patch.object(m, "_run_storage_helper") as helper, patch.object(m, "down") as down:
        with pytest.raises(DockerRuntimeError):
            m.cleanup(
                remove_containers=True, remove_storage=True, remove_images=False, remove_cache=False
            )
        helper.assert_not_called()
        down.assert_not_called()


def test_v2_storage_adoption_is_bound_to_instance(tmp_path):
    m = manager(tmp_path)
    m._record_applied_state()
    m._check_storage_owner()
    assert not (m.config.storage_root / ".pg-stand-owner.json").exists()
    m._check_storage_owner(claim=True)
    m._check_storage_owner()
    other = manager(tmp_path / "other")
    other.config.storage_root.mkdir(parents=True)
    other._applied_state_path().write_bytes(m._applied_state_path().read_bytes())
    with pytest.raises(DockerRuntimeError, match="unowned"):
        other._check_storage_owner(claim=True)


def test_credentials_cleanup_rejects_unrecognized_contents(tmp_path):
    notes = tmp_path / ".pg_stand/credentials/notes.txt"
    notes.parent.mkdir(parents=True)
    notes.write_text("not managed")
    with pytest.raises(DockerRuntimeError):
        clean_credentials(tmp_path)
    assert notes.read_text() == "not managed"


def test_storage_report_does_not_prepare_storage(tmp_path):
    m = manager(tmp_path)
    m.storage_usage()
    assert not m.config.storage_root.exists()
    m.client.containers.create.assert_not_called()
    m.client.containers.run.assert_not_called()
    m.client.images.build.assert_not_called()
    m.client.images.pull.assert_not_called()
    m._check_storage_owner(claim=True)
    m._ensure_host_storage_directories()
    with patch.object(m, "_run_storage_helper", return_value="version|19") as helper:
        m.storage_status()
        assert helper.call_args.kwargs["local_only"]
        assert {v["mode"] for v in helper.call_args.kwargs["volumes"].values()} == {"ro"}


def test_missing_cleanup_image_fails_before_teardown(tmp_path):
    m = manager(tmp_path)
    m._check_storage_owner(claim=True)
    m._ensure_host_storage_directories()
    m.client.images.get.side_effect = ImageNotFound("missing")
    with patch.object(m, "down") as down, pytest.raises(DockerRuntimeError, match="local image"):
        m.cleanup(
            remove_containers=True, remove_storage=True, remove_images=False, remove_cache=False
        )
    down.assert_not_called()
    m.client.images.build.assert_not_called()
    m.client.images.pull.assert_not_called()


def test_apply_cannot_execute_an_exactly_matching_blocked_plan(tmp_path):
    m = manager(tmp_path)
    m._record_applied_state()
    with (
        patch.object(m, "_assert_resource_conflicts", side_effect=DockerRuntimeError("busy")),
        patch.object(m, "down") as down,
    ):
        plan = m.plan(requested_mode="restart")
        with pytest.raises(PreconditionError, match="busy"):
            m.apply(mode="restart", plan_hash=plan["plan_hash"])
        down.assert_not_called()


def test_restart_checks_configuration_before_stop(tmp_path):
    m = manager(tmp_path)
    m._record_applied_state()
    m.config = replace(m.config, primary=replace(m.config.primary, memory_limit="2g"))
    with patch.object(m, "stop") as stop, pytest.raises(DockerRuntimeError, match="differs"):
        m.restart(timeout_seconds=30, stop_timeout_seconds=10)
    stop.assert_not_called()


@pytest.mark.parametrize("key", ["publication_name", "subscription_name", "slot_name"])
def test_replication_identity_changes_are_not_container_restarts(tmp_path, key):
    m = manager(tmp_path, "primary-standby-sync-logical")
    m._record_applied_state()
    topo = m.config.topology
    changed = replace(topo.logical_replication, **{key: "renamed"})
    m.config = replace(m.config, topology=replace(topo, logical_replication=changed))
    plan = m.plan()
    assert plan["required_action"] == "blocked" and key in plan["reason"]
    with patch.object(m, "down") as down, pytest.raises(PreconditionError):
        m.apply(mode="restart")
    down.assert_not_called()


def test_disabled_and_unrelated_subscriptions_never_ready(tmp_path):
    m = manager(tmp_path, "primary-standby-sync-logical")
    config = m.config.topology.logical_replication
    state = dict(
        enabled=True,
        publisher_matches=True,
        subscription_name=config.subscription_name,
        slot_name=config.slot_name,
        publications=[config.publication_name],
        worker_count=1,
        pending_tables=0,
    )
    assert m._logical_ready(state)
    for change in (
        dict(enabled=False),
        dict(worker_count=0),
        dict(slot_name="old"),
        dict(publications=["other"]),
        dict(pending_tables=1),
    ):
        assert not m._logical_ready({**state, **change})


def test_standby_failure_restores_synchronous_mode(tmp_path):
    m = manager(tmp_path, "primary-standby-sync")
    primary = MagicMock(status="running")
    with (
        patch.object(m, "_assert_current_stand_is_active"),
        patch.object(m, "_assert_existing_credentials"),
        patch.object(m, "_owned_container", side_effect=[primary, MagicMock()]),
        patch.object(m, "_find_owned_network", return_value=object()),
        patch.object(m, "_set_sync_names") as sync,
        patch.object(m, "_clean_node_storage", side_effect=DockerRuntimeError("interrupted")),
        pytest.raises(DockerRuntimeError, match="synchronous mode restored"),
    ):
        m.standby_reinit()
    assert [call.args[1] for call in sync.call_args_list] == ["", "FIRST 1 (pg_stand_sync)"]


def test_machine_watch_is_rejected_before_target_access(capsys):
    with patch("pg_stand.cli._manager") as build:
        assert main(["--machine", "replication", "watch"]) == 4
        build.assert_not_called()
    reply = json.loads(capsys.readouterr().out)
    assert reply["command"] == "replication watch"
    assert reply["error"]["code"] == "unsupported"


def test_machine_sql_preserves_text_and_redacts_passwords(tmp_path, capsys):
    folder = tmp_path / ".pg_stand/credentials/database"
    folder.mkdir(parents=True)
    generate_database_credentials(folder, superuser="postgres", replication_user="replicator")
    password = read_database_credentials(folder).applications[0].password
    args = ["--machine", "--project", str(tmp_path), "-c", str(CONFIGS / "single.yaml")]
    with patch("pg_stand.cli._manager") as build:
        build.return_value.sql.return_value = "123"
        assert main([*args, "sql", "select 123"]) == 0
        assert json.loads(capsys.readouterr().out)["result"] == {"stdout": "123"}
        build.return_value.up.side_effect = DockerRuntimeError(f"{password} password=fake-secret")
        assert main([*args, "up"]) == 6
        output = capsys.readouterr()
        assert password not in output.out + output.err
        assert "fake-secret" not in output.out + output.err


def test_role_error_does_not_echo_command_or_stderr(tmp_path):
    m = manager(tmp_path)
    container = MagicMock()
    container.exec_run.return_value = SimpleNamespace(exit_code=1, output=b"error with fake-secret")
    with (
        patch.object(m, "_superuser_password", return_value="fake-secret"),
        pytest.raises(DockerRuntimeError) as error,
    ):
        m._ensure_superuser_password(container)
    assert "fake-secret" not in str(error.value)
    assert "fake-secret" not in str(container.exec_run.call_args.args)


def test_log_reader_streams_utf8_multiline_records_in_order(tmp_path):
    m = manager(tmp_path)
    node = MagicMock(status="running")

    def chunks():
        for second in (5, 1, 3):
            line = (
                f"2026-01-01 10:00:0{second} UTC,u,db,1,h,s,0,tag,0,0,0,LOG,00000,"
                f'"строка {second}\nтекст"\n'
            )
            for byte in line.encode():
                yield bytes([byte]), None

    api = m.client.api
    api.exec_start.return_value = chunks()
    api.exec_inspect.return_value = {"ExitCode": 0}
    with patch.object(m, "_owned_container", return_value=node):
        records = m.log_records("primary", tail=2)
    assert [r["message"] for r in records] == ["строка 3\nтекст", "строка 5\nтекст"]
    assert api.exec_start.call_args.kwargs["stream"]
    assert api.exec_start.call_args.kwargs["demux"]


def test_legacy_cleanup_retains_owner_and_is_repeatable_without_image(tmp_path):
    m = manager(tmp_path)
    m._record_applied_state()
    m._node_storage("primary").root.mkdir()
    m.client.images.get.side_effect = ImageNotFound("missing")
    for _ in range(2):
        m.storage_clean()
        m._check_storage_owner()
    assert not m._applied_state_path().exists()
    assert (m.config.storage_root / ".pg-stand-owner.json").is_file()
    m.client.containers.create.assert_not_called()


def test_missing_credentials_prevent_restart_of_existing_nodes(tmp_path):
    m = manager(tmp_path)
    m._record_applied_state()
    m._ensure_host_storage_directories()
    assert m.plan()["required_action"] == "blocked"
    with patch.object(m, "stop") as stop, pytest.raises(DockerRuntimeError, match="credentials"):
        m.restart(timeout_seconds=10, stop_timeout_seconds=10)
    stop.assert_not_called()


def test_apply_hash_cannot_escalate_a_reviewed_reload_to_restart(tmp_path):
    m = manager(tmp_path)
    m._record_applied_state()
    m.config = replace(
        m.config,
        postgres=replace(
            m.config.postgres, parameters={**m.config.postgres.parameters, "work_mem": "6MB"}
        ),
    )
    with (
        patch.object(m, "_owned_container", return_value=MagicMock(status="running")),
        patch.object(m, "_parameter_contexts", return_value={"work_mem": "user"}),
        patch.object(m, "down") as down,
    ):
        reviewed = m.plan()
        assert reviewed["required_action"] == "reload"
        assert m.plan(requested_mode="reload")["plan_hash"] == reviewed["plan_hash"]
        assert m.plan(requested_mode="restart")["plan_hash"] != reviewed["plan_hash"]
        with pytest.raises(PreconditionError, match="stale"):
            m.apply(mode="restart", plan_hash=reviewed["plan_hash"])
        down.assert_not_called()


def test_partial_reload_restores_both_files_and_retains_previous_state(tmp_path):
    m = manager(tmp_path, "primary-standby-sync")
    m._record_applied_state()
    previous = m._read_applied_state()
    m.config = replace(
        m.config,
        postgres=replace(
            m.config.postgres, parameters={**m.config.postgres.parameters, "work_mem": "6MB"}
        ),
    )
    nodes = [MagicMock(status="running") for _ in range(2)]
    with (
        patch.object(m, "_assert_current_stand_is_active"),
        patch.object(m, "_owned_container", side_effect=nodes),
        patch.object(m, "_sync_parameter_file") as write,
        patch.object(m, "_parameter_issues", return_value=[]),
        patch.object(
            m, "_reload_node", side_effect=[None, DockerRuntimeError("second node"), None, None]
        ) as reload_node,
        pytest.raises(DockerRuntimeError, match="second node"),
    ):
        m._reload_parameters({"applied_state_hash": previous["config_hash"]}, 1)
    assert [c.args[0] for c in write.call_args_list] == ["primary", "standby", "standby", "primary"]
    for entry in write.call_args_list[-2:]:
        assert entry.kwargs["parameters"].get("work_mem") != "6MB"
    assert [c.args[0] for c in reload_node.call_args_list] == [*nodes, *reversed(nodes)]
    assert m._read_applied_state() == previous


def test_reload_checks_return_value_and_load_time(tmp_path):
    m = manager(tmp_path)
    with (
        patch.object(m, "_psql", side_effect=["before", "f"]),
        pytest.raises(DockerRuntimeError, match="rejected"),
    ):
        m._reload_node(MagicMock(), 1)
    with (
        patch.object(m, "_psql", side_effect=["before", "t", "before"]),
        pytest.raises(DockerRuntimeError, match="timed out"),
    ):
        m._reload_node(MagicMock(), 0)


def test_failed_readiness_cannot_publish_new_state(tmp_path):
    m = manager(tmp_path)
    with (
        patch.object(m, "_acquire_active_lock", return_value=False),
        patch.object(m, "_ensure_image"),
        patch.object(m, "_validate_startup_parameters"),
        patch.object(m, "_up_locked", return_value={}),
        patch.object(
            m,
            "health",
            return_value={
                "checks": [
                    {
                        "id": "node.primary.parameters",
                        "status": "degraded",
                        "summary": "bad setting",
                    }
                ]
            },
        ),
        pytest.raises(DockerRuntimeError, match="bad setting"),
    ):
        m.up()
    assert not m._applied_state_path().exists()


def test_no_password_in_container_metadata_or_logical_subscription(tmp_path):
    m = manager(tmp_path, "primary-standby-sync-logical")
    secret = "stand-password-should-never-be-in-connection-strings"
    assert "POSTGRES_PASSWORD" not in m._container_environment()
    with (
        patch.object(m, "_superuser_password", return_value=secret),
        patch.object(m, "_logical_subscription_exists", return_value=False),
        patch.object(m, "_exec") as command,
        patch.object(m, "_psql") as sql,
    ):
        m._create_or_refresh_subscription(MagicMock())
    assert secret not in str(command.call_args.args)
    assert secret not in str(sql.call_args)
    assert "passfile=" in sql.call_args.args[1] and "password=" not in sql.call_args.args[1]


def test_parser_failure_is_a_single_machine_envelope(capsys):
    assert main(["--machine", "--request-id", "parse-1", "logs", "--tail", "password=foo"]) == 2
    output = capsys.readouterr()
    reply = json.loads(output.out)
    assert reply["error"]["code"] == "validation_error"
    assert reply["request_id"] == "parse-1"
    assert not output.err and "foo" not in output.out


def test_quoted_passwords_are_redacted(tmp_path, capsys):
    with patch("pg_stand.cli._manager") as build:
        build.return_value.sql.return_value = (
            """password 'secr''et value' password="test value" postgresql://user:pw@db"""
        )
        assert (
            main(
                [
                    "--machine",
                    "--project",
                    str(tmp_path),
                    "-c",
                    str(CONFIGS / "single.yaml"),
                    "sql",
                    "select 1",
                ]
            )
            == 0
        )
    assert (
        json.loads(capsys.readouterr().out)["result"]["stdout"]
        == "password <redacted> password=<redacted> postgresql://user:<redacted>@db"
    )


def test_cleanup_preserves_credentials_used_by_stopped_profile(tmp_path):
    previous = manager(tmp_path, "primary-standby-sync")
    previous._record_applied_state()
    m = manager(tmp_path)
    with (
        patch.object(m, "down") as down,
        pytest.raises(DockerRuntimeError, match="retained storage"),
    ):
        m.cleanup(
            remove_containers=True,
            remove_storage=True,
            remove_images=False,
            remove_cache=False,
            remove_credentials=True,
        )
    down.assert_not_called()
    previous.storage_clean()
    m._assert_credentials_unshared(clearing_current=True)


def test_pgbouncer_wait_uses_health_tls_checks(tmp_path):
    m = manager(tmp_path)
    check = {"status": "unavailable", "summary": "TLS policy failed"}
    with (
        patch.object(m, "_node_pgbouncer_health_checks", return_value=[check]) as probe,
        pytest.raises(DockerRuntimeError, match="TLS policy failed"),
    ):
        m._wait_for_pgbouncers(MagicMock(), "primary", 0)
    probe.assert_called_once()


def test_restart_apply_resolves_image_before_teardown(tmp_path):
    m = manager(tmp_path)
    m._record_applied_state()
    m.config = replace(m.config, primary=replace(m.config.primary, memory_limit="2g"))
    with (
        patch.object(m, "_ensure_image", side_effect=DockerRuntimeError("image unavailable")),
        patch.object(m, "down") as down,
        pytest.raises(DockerRuntimeError, match="image unavailable"),
    ):
        m.apply(mode="restart", plan_hash=m.plan()["plan_hash"])
    down.assert_not_called()


@pytest.mark.parametrize("operation", ["standby", "logical", "node"])
def test_failed_credential_check_prevents_node_recovery(tmp_path, operation):
    m = manager(tmp_path, "primary-standby-sync-logical")
    m._record_applied_state()
    with (
        patch.object(m, "_assert_current_stand_is_active"),
        patch.object(m, "_owned_container") as owned,
        pytest.raises(DockerRuntimeError, match="credentials"),
    ):
        if operation == "standby":
            m.standby_reinit()
        elif operation == "logical":
            m.logical_sync(full=True)
        else:
            m.node_restart("primary")
    owned.assert_not_called()


def test_bounded_events_close_docker_stream(tmp_path):
    m = manager(tmp_path)
    stream = MagicMock()
    attrs = m._labels(node="primary")
    attrs["name"] = m.config.primary.container_name
    event = {"Actor": {"Attributes": attrs}, "Action": "start"}
    stream.__iter__.return_value = iter([event, event])
    m.client.events.return_value = stream
    assert len(list(m.docker_events(since_epoch=0, until_epoch=10, count=1))) == 1
    stream.close.assert_called_once()


@pytest.mark.parametrize("data", [b"on: true\n", b"\xff", b"labels: {test: do-not-show\n"])
def test_machine_invalid_yaml_has_one_safe_envelope(tmp_path, capsys, data):
    config = tmp_path / "invalid.yaml"
    config.write_bytes(data)
    assert main(["--machine", "-c", str(config), "validate"]) == 2
    output = capsys.readouterr()
    assert not output.err and "do-not-show" not in output.out
    assert json.loads(output.out)["error"]["code"] == "validation_error"


@pytest.mark.parametrize("value", ["nonsense", "1000000000d", "0001-01-01T00:00:00+05:00"])
def test_invalid_time_is_machine_validation_error(value, capsys):
    with patch("pg_stand.cli._manager") as build:
        assert (
            main(
                [
                    "--machine",
                    "-c",
                    str(CONFIGS / "single.yaml"),
                    "logs",
                    "primary",
                    "--since",
                    value,
                ]
            )
            == 2
        )
        build.assert_not_called()
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "validation_error"


@pytest.mark.parametrize("major", [10, 11, 12, 13, 18, 19])
def test_internal_password_options_are_version_aware(tmp_path, major):
    m = manager(tmp_path)
    m.config = replace(m.config, postgres=replace(m.config.postgres, version=major))
    with patch.object(m, "_exec") as command:
        m._psql(None, "alter role postgres password 'test'", synchronous_commit_off=True)
    flags = command.call_args.kwargs["environment"]["PGOPTIONS"]
    assert "pg_stat_statements.track=none" in flags
    assert "track_activities=off" in flags
    assert ("log_transaction_sample_rate=0" in flags) == (major >= 12)
    assert ("log_min_duration_sample=-1" in flags) == (major >= 13)


def test_bootstrap_secret_is_private_and_recovers_after_interruption(tmp_path):
    m = manager(tmp_path)
    with m._bootstrap_passfile("test") as name:
        secret = Path(name)
        assert secret.parent == tmp_path / ".pg_stand"
        assert secret.stat().st_mode & 0o777 == 0o600
        assert secret.read_text() == "test\n"
    assert not secret.exists()
    secret.write_text("stale")
    with m._bootstrap_passfile("next"):
        assert not secret.exists()


def test_stopped_profile_in_unrelated_custom_root_protects_credentials(tmp_path):
    m = manager(tmp_path)
    other = manager(tmp_path)
    other.config = replace(
        other.config, storage=replace(other.config.storage, root_directory="a/b/c")
    )
    other._record_applied_state()
    m.config = replace(m.config, storage=replace(m.config.storage, root_directory="other/path"))
    with pytest.raises(DockerRuntimeError, match="retained storage"):
        m._assert_credentials_unshared(clearing_current=True)


def test_drift_in_live_resources_is_not_hidden_by_saved_hash(tmp_path):
    m = manager(tmp_path)
    m._record_applied_state()
    node = m.config.primary
    mounts = [
        {"Type": "bind", "Source": k, "Destination": v["bind"], "RW": v["mode"] == "rw"}
        for k, v in m._database_binds(m._node_storage("primary")).items()
    ]
    ports = {
        svc: [{"HostIp": host, "HostPort": str(port)}]
        for svc, (host, port) in m._node_ports(node).items()
    }
    attrs = {
        "Config": {
            "Image": m.config.postgres.image_name,
            "Labels": m._labels(node="primary"),
            "Cmd": m._postgres_command("primary"),
        },
        "Mounts": mounts,
        "NetworkSettings": {"Ports": ports},
        "HostConfig": {"Memory": 1024**3, "NanoCpus": 10**9, "ShmSize": 512 * 1024**2},
    }
    container = SimpleNamespace(name=node.container_name, status="running", attrs=attrs)
    m.client.containers.list.return_value = [container]
    assert not m._container_drift(container, "primary", node)
    ports["5432/tcp"][0]["HostPort"] = "65003"
    assert m.plan()["required_action"] == "restart"
    with pytest.raises(DockerRuntimeError, match="configuration differs"):
        m.restart(timeout_seconds=1, stop_timeout_seconds=1)
    mounts[0]["Source"] = str(tmp_path / "elsewhere")
    assert m.plan()["required_action"] == "blocked"


def test_read_only_storage_observer_does_not_block_plan(tmp_path):
    m = manager(tmp_path)
    mount = {"Source": str(m.config.storage_root), "Type": "bind", "RW": False}
    attrs = {"Config": {"Labels": m._labels(node="storage-helper")}, "Mounts": [mount]}
    m.client.containers.list.return_value = [
        SimpleNamespace(name="helper", status="exited", attrs=attrs)
    ]
    assert m.plan()["required_action"] == "up"
    mount["RW"] = True
    assert m.plan()["required_action"] == "blocked"


def test_doctor_rejects_lost_credentials_on_existing_stand(tmp_path):
    m = manager(tmp_path)
    m._record_applied_state()
    m._ensure_host_storage_directories()
    with (
        patch.object(m, "image_inspect", return_value={}),
        patch.object(m, "_owned_container", return_value=None),
    ):
        checks = m.doctor()["checks"]
    status = {c["id"]: c["status"] for c in checks}
    for kind in ("ssh", "tls", "database"):
        assert status[f"credentials.{kind}"] == "unavailable"
    assert m.plan()["required_action"] == "blocked"


@pytest.mark.parametrize(
    ("setting", "unit", "live"),
    [
        ("4MB", "kB", "4096"),
        ("256MB", "8kB", "32768"),
        ("1min", "ms", "60000"),
        ("1s", "us", "1000000"),
    ],
)
def test_parameter_probe_compares_actual_native_units(tmp_path, setting, unit, live):
    m = manager(tmp_path)
    row = dict(
        name="work_mem",
        setting=setting,
        unit=unit,
        live=live,
        vartype="integer",
        invalid=False,
        applied=True,
        active=True,
        pending_restart=False,
    )
    with (
        patch(
            "pg_stand.runtime_state.effective_postgres_parameters",
            return_value={"work_mem": setting},
        ),
        patch.object(m, "_psql", side_effect=lambda *a: json.dumps([row])),
    ):
        assert m._parameter_issues(None) == []
        row["live"] = str(int(live) + 1)
        assert m._parameter_issues(None) == ["work_mem"]
        assert m._parameter_issues(None, staged=True) == []


@pytest.mark.parametrize(
    "defect", ["publication", "subscription", "publisher", "slot", "plugin", "database"]
)
def test_full_sync_refuses_drift_before_dropping_subscription(tmp_path, defect):
    m = manager(tmp_path, "primary-standby-sync-logical")
    config = m.config.topology.logical_replication
    state = {
        "subscription_name": config.subscription_name if defect != "subscription" else None,
        "slot_name": config.slot_name,
        "publications": [config.publication_name],
        "publisher_matches": defect != "publisher",
    }
    slot = {
        "slot_name": config.slot_name,
        "slot_type": "logical",
        "plugin": "other" if defect == "plugin" else "pgoutput",
        "database": "other" if defect == "database" else m.config.postgres.database,
    }
    with (
        patch.object(m, "_publication_ready", return_value=defect != "publication"),
        patch.object(m, "_logical_replication_state", return_value=state),
        patch.object(m, "_replication_slots", return_value=[] if defect == "slot" else [slot]),
        patch.object(m, "_psql") as sql,
        pytest.raises(DockerRuntimeError),
    ):
        m._drop_logical_subscription(None, None)
    sql.assert_not_called()


def test_partial_log_output_without_stderr_is_an_error(tmp_path):
    m = manager(tmp_path)
    api = m.client.api
    api.exec_start.return_value = iter([(b"partial\n", None)])
    api.exec_inspect.return_value = {"ExitCode": 7}
    with pytest.raises(DockerRuntimeError, match="status 7"):
        list(m._log_lines(MagicMock(), "", {}))


def test_large_csv_fields_do_not_hide_recent_records(tmp_path):
    import csv

    m = manager(tmp_path)
    previous = csv.field_size_limit()
    records = [
        f"2026-01-01 10:00:0{i} UTC,u,db,1,h,s,0,tag,0,0,0,LOG,00000,{v}\n"
        for i, v in enumerate(["x" * 131073, "latest"])
    ]
    with (
        patch.object(m, "_log_container"),
        patch.object(m, "_log_lines", return_value=iter(records)),
    ):
        assert m.log_records("primary", tail=1)[0]["message"] == "latest"
    assert csv.field_size_limit() == previous


def test_follow_drains_previous_file_and_switches_at_rotation(tmp_path, capsys):
    import os
    import subprocess

    m = manager(tmp_path)
    file1 = tmp_path / "postgresql-01.csv"
    file2 = tmp_path / "postgresql-02.csv"
    current = tmp_path / "current_logfiles"
    file1.write_text("before\nfirst\n")
    current.write_text(f"csvlog {file1}\n")

    def read(container, script, environment):
        env = {**os.environ, **environment, "PGDATA": str(tmp_path)}
        yield from subprocess.check_output(
            ["/bin/sh", "-ceu", script], env=env, text=True
        ).splitlines(keepends=True)

    def rotate(interval):
        if file2.exists():
            raise KeyboardInterrupt
        with file1.open("a") as out:
            out.write("last\n")
        file2.write_text("new\n")
        current.write_text(f"csvlog {file2}\n")

    with (
        patch.object(m, "_log_container"),
        patch.object(m, "_log_lines", side_effect=read),
        patch("pg_stand.runtime_nodes.PGLOG", str(tmp_path)),
        patch("pg_stand.runtime_nodes.time.sleep", side_effect=rotate),
        pytest.raises(KeyboardInterrupt),
    ):
        m.logs("primary", follow=True, tail=1)
    assert capsys.readouterr().out == "first\nlast\nnew\n"


def test_invalid_startup_leaves_original_container_and_cleans_probe(tmp_path):
    m = manager(tmp_path)
    m.config = replace(
        m.config, postgres=replace(m.config.postgres, parameters={"work_mem": "1kB"})
    )
    probe = m.client.containers.create.return_value
    probe.wait.return_value = {"StatusCode": 1}
    probe.logs.return_value = b'parameter "work_mem" rejected: sensitive input'
    with (
        patch.object(m, "_ensure_image"),
        patch.object(m, "down") as down,
        pytest.raises(DockerRuntimeError, match="work_mem") as caught,
    ):
        m._replace_containers(30, 10)
    down.assert_not_called()
    probe.remove.assert_called_once_with(force=True, v=True)
    assert "sensitive input" not in str(caught.value)


@pytest.mark.parametrize("operation", ["up", "restart", "stop", "down"])
def test_storage_path_change_never_touches_running_stand(tmp_path, operation):
    from pg_stand.runtime_common import active_lock_name

    m = manager(tmp_path)
    lease = SimpleNamespace(
        name=active_lock_name(m.config.instance_id),
        attrs={"Labels": m._labels(resource_kind="active-lock")},
    )
    m.client.networks.list.return_value = [lease]
    m.config = replace(m.config, storage=replace(m.config.storage, root_directory="moved"))
    assert m.plan()["required_action"] == "blocked"
    with (
        patch.object(m, "_owned_container") as owned,
        pytest.raises(DockerRuntimeError, match="storage root"),
    ):
        if operation == "restart":
            m.restart(timeout_seconds=10, stop_timeout_seconds=1)
        else:
            getattr(m, operation)()
    owned.assert_not_called()
    assert not m.config.storage_root.exists()


def test_physical_replication_password_uses_protected_sql(tmp_path):
    m = manager(tmp_path, "primary-standby-sync")
    with (
        patch.object(m, "_replication_password", return_value="secret-token"),
        patch.object(m, "_exec") as command,
    ):
        m._configure_replication_access(None)
    assert "secret-token" not in str(command.call_args.args)
    environment = command.call_args.kwargs["environment"]
    assert "secret-token" in environment["PG_STAND_SQL"]
    assert "pg_stat_statements.track=none" in environment["PGOPTIONS"]
