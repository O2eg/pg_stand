"""Applied configuration state and host-mounted PostgreSQL storage."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from docker.errors import ContainerError, DockerException, ImageNotFound
from docker.types import Mount

from pg_stand.credentials import credential_paths
from pg_stand.errors import DockerRuntimeError
from pg_stand.locking import serialized
from pg_stand.orchestration import canonical_hash
from pg_stand.runtime_common import (
    PGLOG,
    PGWAL,
    SSH_SOURCE_MOUNT,
    STORAGE_ROOT,
    TLS_SOURCE_MOUNT,
    NodeStoragePaths,
    effective_postgres_parameters,
    postgres_data_paths,
    postgres_parameter_file,
)

_SCALE = {
    "B": 1,
    "kB": 1024,
    "MB": 1024**2,
    "GB": 1024**3,
    "TB": 1024**4,
    "us": 1,
    "ms": 1000,
    "s": 10**6,
    "min": 60 * 10**6,
    "h": 3600 * 10**6,
    "d": 86400 * 10**6,
}


def _active_value_matches(row: dict[str, Any]) -> bool:
    """Compare PostgreSQL's native setting with its validated configuration text."""
    actual, expected = row["live"], row["setting"]
    if actual == expected:
        return True
    if actual is None or expected is None:
        return False
    kind = row["vartype"]
    if kind == "bool":
        choices = ("true", "yes", "on", "1") if actual == "on" else ("false", "no", "off", "0")
        return any(word.startswith(expected.strip().lower()) for word in choices)
    if kind == "enum":
        return actual.casefold() == expected.strip().casefold()
    if kind in {"integer", "real"}:
        number, suffix = re.fullmatch(r"(.*?)([a-zA-Z]*)", expected.strip()).groups()
        try:
            value = Decimal(number.strip())
            if suffix:
                base = re.fullmatch(r"([0-9]*)([a-zA-Z]+)", row["unit"] or "")
                if not base or base[2] not in _SCALE or suffix not in _SCALE:
                    return False
                value = value * _SCALE[suffix] / (int(base[1] or "1") * _SCALE[base[2]])
            if kind == "integer":
                value = value.to_integral_value()
            return Decimal(actual) == value
        except InvalidOperation:
            return False
    return False


class StateStorageMixin:
    def _storage_root(self) -> Path:
        project_directory = self.config.project_directory.resolve()
        storage_root = self.config.storage_root.resolve()
        if storage_root != project_directory / self.config.storage.root_directory:
            raise DockerRuntimeError("storage root must not traverse symlinks")
        if storage_root == project_directory or project_directory not in storage_root.parents:
            raise DockerRuntimeError(
                "storage root escaped the project directory; "
                "check symlinks and storage.root_directory"
            )
        return storage_root

    def _node_storage(self, node_name: str) -> NodeStoragePaths:
        storage_root = self._storage_root()
        requested_root = storage_root / node_name
        if requested_root.is_symlink():
            raise DockerRuntimeError(
                f"node storage directory must not be a symlink: {requested_root}"
            )
        root = requested_root.resolve()
        if root == storage_root or storage_root not in root.parents:
            raise DockerRuntimeError(f"node storage escaped the stand root: {requested_root}")
        children: dict[str, Path] = {}
        for name in ("data", "wal", "log"):
            requested = root / name
            if requested.is_symlink():
                raise DockerRuntimeError(
                    f"node storage directory must not be a symlink: {requested}"
                )
            resolved = requested.resolve()
            if resolved == root or root not in resolved.parents:
                raise DockerRuntimeError(f"node storage escaped its node root: {requested}")
            children[name] = resolved
        return NodeStoragePaths(
            root=root,
            data=children["data"],
            wal=children["wal"],
            log=children["log"],
        )

    def _check_storage_owner(self, *, claim: bool = False) -> None:
        """Only adopt empty storage or a matching, previously applied v2 stand."""
        root = self._storage_root()
        marker = root / ".pg-stand-owner.json"
        identity = {
            "instance_id": self.config.instance_id,
            "project": self.config.metadata.name,
            "storage": self.config.storage.root_directory,
        }
        names = set(self._configured_node_names())
        state_path = self._applied_state_path()
        if marker.is_symlink() or state_path.is_symlink():
            raise DockerRuntimeError("storage metadata must not be a symlink")
        if root.exists():
            unknown = {p.name for p in root.iterdir()} - names - {marker.name, state_path.name}
            if unknown:
                raise DockerRuntimeError(
                    f"unrecognized storage entries in {root}: {sorted(unknown)}"
                )
        for name in names:
            paths = self._node_storage(name)
            if paths.root.exists():
                for item in paths.root.iterdir():
                    if item.name not in {"data", "wal", "log"} or not item.is_dir():
                        raise DockerRuntimeError(f"unrecognized node storage entry: {item}")
        if marker.exists():
            try:
                owner = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise DockerRuntimeError("invalid storage ownership marker") from exc
            if owner != identity:
                raise DockerRuntimeError("storage belongs to another stand or project")
            return
        if root.exists() and any(root.iterdir()):
            state = self._read_applied_state() or {}
            document = state.get("document") or {}
            if not (
                state.get("state_version") == 2
                and isinstance(document, dict)
                and document.get("instance_id") == identity["instance_id"]
                and document.get("metadata") == {"name": identity["project"]}
                and document.get("storage") == {"root_directory": identity["storage"]}
            ):
                raise DockerRuntimeError(f"refusing to adopt unowned storage: {root}")
        if claim:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._publish_json(marker, identity, exclusive=True)

    def _has_storage_contents(self, node_name: str) -> bool:
        root = self._node_storage(node_name).root
        return root.is_dir() and any(root.iterdir())

    def _assert_credentials_unshared(self, *, clearing_current: bool) -> None:
        # Historical profiles can live anywhere below the project. Discover
        # their markers without entering PostgreSQL-owned data directories.
        current = self._storage_root()
        credentials = credential_paths(self.config.project_directory).root

        def inaccessible(error: OSError) -> None:
            raise DockerRuntimeError(
                f"cannot rule out retained storage under {error.filename}, keep credentials"
            ) from error

        for directory, children, files in os.walk(
            self.config.project_directory, onerror=inaccessible
        ):
            root = Path(directory)
            if root == credentials or (root == current and clearing_current):
                children.clear()
                continue
            if ".pg-stand-applied.json" in files or ".pg-stand-owner.json" in files:
                if ".pg-stand-applied.json" in files or any(
                    (root / node / "data").exists() for node in ("primary", "standby", "logical")
                ):
                    raise DockerRuntimeError(
                        f"retained storage at {root} may use these credentials. "
                        "Use --containers --storage to keep shared credentials"
                    )

    def _check_clean_target(self) -> None:
        self._assert_storage_unshared()
        self._check_storage_owner()
        if any(self._has_storage_contents(n) for n in self._configured_node_names()):
            try:
                self.client.images.get(self.config.postgres.image_name)
            except ImageNotFound as exc:
                raise DockerRuntimeError("storage cleanup requires a local image") from exc

    def _clean_node_storage(self, node_name: str) -> None:
        self._check_clean_target()
        paths = self._node_storage(node_name)
        if not self._has_storage_contents(node_name):
            return
        self.output(f"CLEAN node={node_name} storage={paths.root}")
        self._run_storage_helper(
            "cd /pg-stand-storage && rm -rf -- data wal log",
            volumes={str(paths.root): {"bind": STORAGE_ROOT, "mode": "rw"}},
            local_only=True,
        )

    def _applied_state_path(self) -> Path:
        path = self._storage_root() / ".pg-stand-applied.json"
        if path.is_symlink():
            raise DockerRuntimeError(f"applied configuration state must not be a symlink: {path}")
        return path

    def _configuration_signature(self, *, include_parameters: bool) -> str:
        document = self.config.configuration_document()
        document.pop("source", None)
        document.pop("project_directory", None)
        if not include_parameters:
            document["postgres"].pop("parameters", None)
        payload = json.dumps(document, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _identity_signature(self) -> str:
        document = {
            "project": self.config.metadata.name,
            "version": self.config.postgres.version,
            "database": self.config.postgres.database,
            "superuser": self.config.postgres.superuser,
            "initdb_args": self.config.postgres.initdb_args,
            "topology": self.config.topology.mode,
            "network": self.config.docker.network_name,
            "storage": self.config.storage.root_directory,
            "nodes": {name: node.container_name for name, node in self._configured_nodes()},
        }
        payload = json.dumps(document, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _read_applied_state(self) -> dict[str, Any] | None:
        path = self._applied_state_path()
        if not path.is_file():
            return None
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DockerRuntimeError(
                f"cannot read applied configuration state {path}: {exc}"
            ) from exc
        if not isinstance(state, dict):
            raise DockerRuntimeError(f"applied configuration state is invalid: {path}")
        return state

    def _applied_document(self) -> dict[str, Any]:
        document = self.config.public_document()
        for key in (
            "source",
            "project_directory",
            "resolved_storage_root",
            "config_hash",
        ):
            document.pop(key, None)
        return document

    def _record_applied_state(self) -> None:
        path = self._applied_state_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        state = {
            "state_version": 2,
            "config_hash": self.config.config_hash,
            "non_parameter_signature": self._configuration_signature(include_parameters=False),
            "identity_signature": self._identity_signature(),
            "parameters": dict(sorted(self.config.postgres.parameters.items())),
            "postgres_version": self.config.postgres.version,
            "document": self._applied_document(),
        }
        self._publish_json(path, state)

    @staticmethod
    def _publish_json(path: Path, state: dict[str, Any], *, exclusive: bool = False) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
        )
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            stream = os.fdopen(descriptor, "w", encoding="utf-8")
            descriptor = -1
            with stream:
                stream.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            if exclusive:
                os.link(temporary, path)
                temporary.unlink()
            else:
                temporary.replace(path)
        except BaseException:
            if descriptor >= 0:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)
            raise

    @staticmethod
    def _flatten_document(value: Any, prefix: str = "") -> dict[str, Any]:
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key in sorted(value):
                child = f"{prefix}.{key}" if prefix else key
                result.update(StateStorageMixin._flatten_document(value[key], child))
            return result
        if isinstance(value, list):
            result = {}
            for index, item in enumerate(value):
                result.update(StateStorageMixin._flatten_document(item, f"{prefix}[{index}]"))
            return result
        return {prefix: value}

    def plan(self, *, requested_mode: str | None = None) -> dict[str, Any]:
        """Describe the required apply action without changing Docker or PostgreSQL state."""
        self._ping()
        state = self._read_applied_state()
        result: dict[str, Any] = {
            "project": self.config.metadata.name,
            "requested_mode": requested_mode,
            "instance_id": self.config.instance_id,
            "required_action": "none",
            "can_apply": True,
            "configuration_changes": [],
            "parameter_changes": [],
            "desired_state_hash": self.config.config_hash,
            "applied_state_hash": state.get("config_hash") if state else None,
        }
        active = self._find_active_lock() is not None
        if active:
            try:
                self._assert_current_stand_is_active()
            except DockerRuntimeError as exc:
                result.update(required_action="blocked", can_apply=False, reason=str(exc))
                return self._finalize_plan(result)
        try:
            self._check_storage_owner()
            drift = self._assert_resource_conflicts()
            if drift:
                result["resource_drift"] = drift
            if state and self._has_storage_contents("primary"):
                self._assert_existing_credentials()
        except DockerRuntimeError as exc:
            result.update(required_action="blocked", can_apply=False, reason=str(exc))
            return self._finalize_plan(result)
        if state is None and drift:
            result.update(
                required_action="blocked",
                can_apply=False,
                reason="existing Docker resources differ and applied state is missing",
            )
            return self._finalize_plan(result)
        if state is None:
            result.update(
                {
                    "required_action": "up",
                    "can_apply": requested_mode is None,
                    "reason": "the stand has no applied configuration state",
                }
            )
            return self._finalize_plan(result)
        if state.get("config_hash") == self.config.config_hash:
            if drift:
                result.update(
                    required_action="restart",
                    can_apply=requested_mode in {None, "restart"},
                    reason="Docker resources differ: " + ", ".join(drift),
                )
                return self._finalize_plan(result)
            ready = active and self.health()["status"] == "healthy"
            if ready:
                result["reason"] = "the stand is ready and the configurations match"
            else:
                result.update(
                    required_action="up",
                    can_apply=requested_mode is None,
                    reason="the stand is not ready; run up first",
                )
            return self._finalize_plan(result)

        old_document = state.get("document")
        if isinstance(old_document, dict):
            old_values = self._flatten_document(old_document)
            new_values = self._flatten_document(self._applied_document())
            for path in sorted(set(old_values) | set(new_values)):
                if old_values.get(path) != new_values.get(path):
                    result["configuration_changes"].append(
                        {
                            "path": path,
                            "applied": old_values.get(path),
                            "desired": new_values.get(path),
                        }
                    )

        if state.get("identity_signature") != self._identity_signature():
            result.update(
                {
                    "required_action": "blocked",
                    "can_apply": False,
                    "reason": (
                        "stand identity fields changed; use the old configuration to run down "
                        "the stand before deploying the new identity"
                    ),
                }
            )
            return self._finalize_plan(result)

        # Renaming these objects requires an explicit migration. Recreating
        # containers around existing databases cannot rename a publication or slot.
        for change in result["configuration_changes"]:
            if change["path"] in {
                "topology.logical_replication.slot_name",
                "topology.logical_replication.subscription_name",
                "topology.logical_replication.publication_name",
                "topology.replication.username",
            }:
                result.update(
                    required_action="blocked",
                    can_apply=False,
                    reason=f"{change['path']} requires an explicit migration",
                )
                return self._finalize_plan(result)
        previous_parameters = state.get("parameters") or {}
        if not isinstance(previous_parameters, dict):
            result.update(
                {
                    "required_action": "restart",
                    "can_apply": requested_mode in {None, "restart"},
                    "reason": "the applied parameter state is unavailable",
                }
            )
            return self._finalize_plan(result)
        changed_names = {
            name
            for name in set(previous_parameters) | set(self.config.postgres.parameters)
            if previous_parameters.get(name) != self.config.postgres.parameters.get(name)
        }
        contexts: dict[str, str] = {}
        primary = self._owned_container(self.config.primary, "primary")
        if primary is not None:
            primary.reload()
            if primary.status == "running":
                try:
                    contexts = self._parameter_contexts(primary, changed_names)
                except DockerRuntimeError as exc:
                    result.update(required_action="blocked", can_apply=False, reason=str(exc))
                    return self._finalize_plan(result)
        internal = sorted(k for k, v in contexts.items() if v == "internal")
        if internal:
            result.update(
                required_action="blocked",
                can_apply=False,
                reason="read-only PostgreSQL parameters: " + ", ".join(internal),
            )
            return self._finalize_plan(result)
        for name in sorted(changed_names):
            context = contexts.get(name, "unknown")
            result["parameter_changes"].append(
                {
                    "name": name,
                    "applied": previous_parameters.get(name),
                    "desired": self.config.postgres.parameters.get(name),
                    "context": context,
                    "action": "restart" if context in {"postmaster", "unknown"} else "reload",
                }
            )

        non_parameter_changed = state.get(
            "non_parameter_signature"
        ) != self._configuration_signature(include_parameters=False)
        restart_parameter = any(
            item["context"] in {"postmaster", "unknown"} for item in result["parameter_changes"]
        )
        required = "restart" if non_parameter_changed or restart_parameter or drift else "reload"
        result["required_action"] = required
        result["can_apply"] = (
            requested_mode is None
            or requested_mode == required
            or (requested_mode == "restart" and required == "reload")
        )
        if requested_mode is not None and not result["can_apply"]:
            result["reason"] = f"requested {requested_mode}, use apply --{required}"
        elif non_parameter_changed or drift:
            result["reason"] = "container, topology, image, resource, or managed setting changed"
        else:
            result["reason"] = "PostgreSQL parameters changed"
        return self._finalize_plan(result)

    @staticmethod
    def _finalize_plan(result: dict[str, Any]) -> dict[str, Any]:
        identity = {
            key: result.get(key)
            for key in (
                "project",
                "instance_id",
                "required_action",
                "configuration_changes",
                "parameter_changes",
                "desired_state_hash",
                "applied_state_hash",
            )
        }
        if result.get("resource_drift"):
            identity["resource_drift"] = result["resource_drift"]
        requested = result["requested_mode"]
        if requested and requested != result["required_action"]:
            identity["requested_mode"] = requested
        result["plan_hash"] = canonical_hash(identity)
        return result

    def _assert_up_configuration_is_applied(self) -> None:
        state = self._read_applied_state()
        if state is not None and state.get("config_hash") != self.config.config_hash:
            raise DockerRuntimeError(
                "the YAML differs from the applied stand configuration; run apply --reload "
                "or apply --restart"
            )

    def _validate_startup_parameters(self) -> None:
        # Use the selected PostgreSQL binary in isolation, before stopping
        # anything. -C parses the entire file without starting a postmaster.
        script = """
directory=$(mktemp -d)
printf '%s' "$PG_STAND_PARAMETERS" > "$directory/postgresql.conf"
touch "$directory/postgresql.auto.conf"
exec postgres -D "$directory" -C max_connections
"""
        parameters = effective_postgres_parameters(self.config)
        try:
            image = self.client.images.get(self.config.postgres.image_name)
            probe = self.client.containers.create(
                image.id,
                command=[script],
                entrypoint=["/bin/sh", "-ceu"],
                user="postgres",
                network_disabled=True,
                environment={"PG_STAND_PARAMETERS": postgres_parameter_file(parameters)},
                labels=self._labels(node="parameter-check"),
            )
            try:
                probe.start()
                if probe.wait()["StatusCode"] != 0:
                    # Never include raw rejected values, SQL or Docker metadata.
                    output = probe.logs(stdout=False, stderr=True).decode("utf-8", errors="replace")
                    rejected = sorted(k for k in parameters if f'"{k}"' in output)
                    detail = ": " + ", ".join(rejected) if rejected else ""
                    raise DockerRuntimeError("PostgreSQL rejected startup parameters" + detail)
            finally:
                probe.remove(force=True, v=True)
        except DockerException as exc:
            raise DockerRuntimeError(
                f"cannot validate startup parameters ({type(exc).__name__})"
            ) from None

    def _restore_parameter_files(self, parameters: dict[str, str], cause: Exception) -> None:
        previous = replace(
            self.config, postgres=replace(self.config.postgres, parameters=parameters)
        )
        failed = []
        for name in self._configured_node_names():
            if self._node_storage(name).data.is_dir():
                try:
                    self._sync_parameter_file(
                        name, parameters=effective_postgres_parameters(previous)
                    )
                except Exception:
                    failed.append(name)
        if failed:
            raise DockerRuntimeError(
                "restart failed, cannot restore parameter files on: " + ", ".join(failed)
            ) from cause

    def _sync_parameter_file(
        self, node_name: str, *, parameters: dict[str, str] | None = None
    ) -> bool:
        paths = self._node_storage(node_name)
        pgdata, _ = postgres_data_paths(self.config.postgres.version)
        script = r"""
set -eu
# Recovery may run against empty storage, before initdb or basebackup.
[ -s "$PGDATA/PG_VERSION" ] || exit 0
target="$PGDATA/pg_stand_parameters.conf"
temporary=$(mktemp "$PGDATA/pg_stand_parameters.conf.XXXXXX")
trap 'rm -f "$temporary"' EXIT
include_line="include_if_exists = 'pg_stand_parameters.conf'"
changed=0
printf '%s' "$PG_STAND_PARAMETERS" > "$temporary"
chown postgres:postgres "$temporary"
chmod 0600 "$temporary"
if [ ! -f "$target" ] || ! cmp -s "$temporary" "$target"; then
  mv -f "$temporary" "$target"
  changed=1
else
  rm -f "$temporary"
fi
if ! grep -Fqx "$include_line" "$PGDATA/postgresql.conf"; then
  printf '%s\n' "$include_line" >> "$PGDATA/postgresql.conf"
  changed=1
fi
chown postgres:postgres "$target" "$PGDATA/postgresql.conf"
if [ "$changed" -eq 1 ]; then
  printf 'changed\n'
else
  printf 'unchanged\n'
fi
""".strip()
        result = self._run_storage_helper(
            script,
            volumes=self._storage_binds(paths),
            environment={
                "PGDATA": pgdata,
                "PG_STAND_PARAMETERS": postgres_parameter_file(
                    parameters
                    if parameters is not None
                    else effective_postgres_parameters(self.config)
                ),
            },
        )
        return result.strip() == "changed"

    def _parameter_issues(self, container: Any, *, staged: bool = False) -> list[str]:
        # pg_file_settings parses the on-disk values, including units. pg_settings
        # verifies which file won, and whether a restart is still outstanding.
        rows = json.loads(
            self._psql(
                container,
                """
            select coalesce(json_agg(row_to_json(q)), '[]'::json) from (
              select coalesce(f.name, s.name) as name, f.setting, f.applied,
                     f.error is not null as invalid, s.pending_restart,
                     s.setting as live, s.unit, s.vartype,
                     s.sourcefile = f.sourcefile as active
              from (
                select * from pg_catalog.pg_file_settings
                where sourcefile = current_setting('data_directory') || '/pg_stand_parameters.conf'
                   or error is not null
              ) f
              full join pg_catalog.pg_settings s on lower(s.name) = f.name
              where f.sourcefile is not null or f.error is not null or s.pending_restart
                 or s.sourcefile = current_setting('data_directory') || '/pg_stand_parameters.conf'
            ) q
        """,
            )
        )
        expected = effective_postgres_parameters(self.config)
        issues = set(expected)
        for row in rows:
            name = row["name"]
            if staged and row["applied"] is None and not row["invalid"]:
                # A removed setting can still be active until the reload.
                continue
            if (
                row["invalid"]
                or not row["applied"]
                or name not in expected
                or row["setting"] != expected[name]
                or (
                    not staged
                    and (
                        row["pending_restart"]
                        or not row["active"]
                        or not _active_value_matches(row)
                    )
                )
            ):
                issues.add(name or "<configuration file>")
            else:
                issues.discard(name)
        return sorted(issues)

    def _reload_node(self, container: Any, timeout: float) -> None:
        before = self._psql(container, "select pg_catalog.pg_conf_load_time()")
        if self._psql(container, "select pg_catalog.pg_reload_conf()") != "t":
            raise DockerRuntimeError(f"reload rejected by {container.name}")
        deadline = time.monotonic() + timeout
        while self._psql(container, "select pg_catalog.pg_conf_load_time()") == before:
            if time.monotonic() >= deadline:
                raise DockerRuntimeError(f"reload timed out on {container.name}")
            time.sleep(0.1)

    def _reload_parameters(self, plan: dict[str, Any], timeout: float) -> dict[str, Any]:
        self._assert_current_stand_is_active()
        state = self._read_applied_state()
        if not state or state["config_hash"] != plan["applied_state_hash"]:
            raise DockerRuntimeError("applied configuration changed before reload")
        previous = replace(
            self.config, postgres=replace(self.config.postgres, parameters=state["parameters"])
        )
        old_parameters = effective_postgres_parameters(previous)
        nodes = {}
        for name, node in self._configured_nodes():
            container = self._owned_container(node, name)
            if container is None or container.status != "running":
                raise DockerRuntimeError(f"{name} is not running")
            nodes[name] = container
        touched = []
        applied = []
        try:
            for name, container in nodes.items():
                touched.append(name)
                changed = self._sync_parameter_file(name)
                issues = self._parameter_issues(container, staged=True)
                if issues:
                    raise DockerRuntimeError(f"{name} rejected parameters: {', '.join(issues)}")
                applied.append({"node": name, "file_changed": changed, "reloaded": True})
            for container in nodes.values():
                self._reload_node(container, timeout)
            self._require_ready(candidate=True)
            self._record_applied_state()
        except BaseException as exc:
            failed = []
            for name in reversed(touched):
                try:
                    self._sync_parameter_file(name, parameters=old_parameters)
                    self._reload_node(nodes[name], timeout)
                except Exception:
                    failed.append(name)
            if failed:
                raise DockerRuntimeError(
                    "reload failed, check rollback on: " + ", ".join(failed)
                ) from exc
            raise
        return {
            "mode": "reload",
            "project": self.config.metadata.name,
            "changed_parameters": [v["name"] for v in plan["parameter_changes"]],
            "nodes": applied,
        }

    def _ensure_node_parameters(
        self,
        container: Any,
        node_name: str,
        timeout_seconds: float,
    ) -> bool:
        if not self._sync_parameter_file(node_name) and not self._parameter_issues(container):
            return False
        self.output(f"RESTART node={node_name} reason=postgres_parameters")
        container.restart(timeout=30)
        self._wait_for_postgres(container, timeout_seconds)
        return True

    def _configured_node_names(self) -> list[str]:
        result = ["primary"]
        if self.config.standby is not None:
            result.append("standby")
        if self.config.logical is not None:
            result.append("logical")
        return result

    def _storage_binds(self, paths: NodeStoragePaths) -> dict[str, dict[str, str]]:
        _, data_mount = postgres_data_paths(self.config.postgres.version)
        return {
            str(paths.data): {"bind": data_mount, "mode": "rw"},
            str(paths.wal): {"bind": PGWAL, "mode": "rw"},
            str(paths.log): {"bind": PGLOG, "mode": "rw"},
        }

    def _database_binds(self, paths: NodeStoragePaths) -> dict[str, dict[str, str]]:
        binds = self._storage_binds(paths)
        credentials = credential_paths(self.config.project_directory)
        binds[str(credentials.ssh)] = {"bind": SSH_SOURCE_MOUNT, "mode": "ro"}
        if self.config.postgres.tls.enabled:
            binds[str(credentials.tls)] = {
                "bind": TLS_SOURCE_MOUNT,
                "mode": "ro",
            }
        return binds

    def _ensure_host_storage_directories(self) -> None:
        storage_root = self._storage_root()
        storage_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        for node_name in self._configured_node_names():
            paths = self._node_storage(node_name)
            paths.root.mkdir(exist_ok=True, mode=0o700)
            paths.data.mkdir(exist_ok=True, mode=0o700)
            paths.wal.mkdir(exist_ok=True, mode=0o700)
            paths.log.mkdir(exist_ok=True, mode=0o750)

    def _run_storage_helper(
        self,
        script: str,
        *,
        volumes: dict[str, dict[str, str]],
        environment: dict[str, str] | None = None,
        local_only: bool = False,
    ) -> str:
        try:
            options = dict(
                command=[script],
                entrypoint=["/bin/sh", "-ceu"],
                detach=True,
                environment=environment or {},
                labels=self._labels(node="storage-helper"),
            )
            if local_only:
                # create() never falls back to pulling an image. Bind mounts fail
                # on missing paths instead of implicitly creating host directories.
                mounts = [
                    Mount(v["bind"], path, type="bind", read_only=v["mode"] == "ro")
                    for path, v in volumes.items()
                ]
                image = self.client.images.get(self.config.postgres.image_name)
                helper = self.client.containers.create(image.id, mounts=mounts, **options)
            else:
                helper = self.client.containers.run(
                    self.config.postgres.image_name, volumes=volumes, **options
                )
            try:
                if local_only:
                    helper.start()
                exit_code = int(helper.wait()["StatusCode"])
                output = helper.logs(stdout=exit_code == 0, stderr=exit_code != 0)
            finally:
                # v=True also removes the anonymous volume Docker creates for the image's
                # declared data directory whenever the helper does not mount that path.
                helper.remove(force=True, v=True)
        except (DockerException, ContainerError) as exc:
            raise DockerRuntimeError(f"storage helper failed: {exc}") from exc
        text = (
            output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
        ).strip()
        if exit_code != 0:
            raise DockerRuntimeError(f"storage helper failed: exit status {exit_code}: {text}")
        return text

    def _prepare_storage(self) -> None:
        self._check_storage_owner(claim=True)
        self._ensure_host_storage_directories()
        script = r"""
set -eu
install -d -m 0700 -o postgres -g postgres "$PGDATA_MOUNT" "$PGDATA" "$PGWAL"
install -d -m 0750 -o postgres -g postgres "$PGLOG"
if [ -s "$PGDATA/PG_VERSION" ]; then
  actual="$(cat "$PGDATA/PG_VERSION")"
  if [ "$actual" != "$POSTGRES_MAJOR" ]; then
    echo "data directory contains PostgreSQL $actual, expected $POSTGRES_MAJOR" >&2
    exit 3
  fi
else
  if find "$PGDATA" -mindepth 1 -maxdepth 1 -print -quit | grep -q .; then
    echo "data directory is not empty and has no PG_VERSION" >&2
    exit 4
  fi
  if find "$PGWAL" -mindepth 1 -maxdepth 1 -print -quit | grep -q .; then
    echo "WAL directory is not empty for a new cluster" >&2
    exit 4
  fi
fi
""".strip()
        for node_name in self._configured_node_names():
            paths = self._node_storage(node_name)
            pgdata, data_mount = postgres_data_paths(self.config.postgres.version)
            self._run_storage_helper(
                script,
                volumes=self._storage_binds(paths),
                environment={
                    "PGDATA": pgdata,
                    "PGDATA_MOUNT": data_mount,
                    "PGWAL": PGWAL,
                    "PGLOG": PGLOG,
                    "POSTGRES_MAJOR": str(self.config.postgres.version),
                },
            )

    def storage_status(self, *, ensure_image: bool = False) -> dict[str, Any]:
        self._ping()
        # Keep the legacy keyword for callers. Observation never builds or pulls.
        error = None
        try:
            self.client.images.get(self.config.postgres.image_name)
        except ImageNotFound:
            error = "local image is absent, storage size is unavailable"
        script = r"""
set -eu
version=""
if [ -s "$PGDATA/PG_VERSION" ]; then
  version="$(cat "$PGDATA/PG_VERSION")"
fi
printf 'version|%s\n' "$version"
for item in "data:$PGDATA_MOUNT" "wal:$PGWAL" "log:$PGLOG"; do
  name="${item%%:*}"
  path="${item#*:}"
  bytes="$(du -sb "$path" | cut -f1)"
  files="$(find "$path" -type f | wc -l)"
  printf '%s|%s|%s\n' "$name" "$bytes" "$files"
done
""".strip()
        result: dict[str, Any] = {
            "project": self.config.metadata.name,
            "project_directory": str(self.config.project_directory),
            "storage_root": str(self._storage_root()),
            "nodes": {},
        }
        if error:
            result["measurement_error"] = error
        for node_name in self._configured_node_names():
            paths = self._node_storage(node_name)
            pgdata, data_mount = postgres_data_paths(self.config.postgres.version)
            mounts = self._storage_binds(paths)
            if error or not all(Path(path).is_dir() for path in mounts):
                result["nodes"][node_name] = {
                    "postgres_version": None,
                    "directories": {
                        key: {"path": str(getattr(paths, key)), "bytes": None, "files": None}
                        for key in ("data", "wal", "log")
                    },
                }
                if not error and self._has_storage_contents(node_name):
                    result["measurement_error"] = "incomplete node storage"
                continue
            output = self._run_storage_helper(
                script,
                volumes={k: {**v, "mode": "ro"} for k, v in mounts.items()},
                local_only=True,
                environment={
                    "PGDATA": pgdata,
                    "PGDATA_MOUNT": data_mount,
                    "PGWAL": PGWAL,
                    "PGLOG": PGLOG,
                },
            )
            node_result: dict[str, Any] = {"postgres_version": None, "directories": {}}
            for line in output.splitlines():
                name, first, *rest = line.split("|")
                if name == "version":
                    node_result["postgres_version"] = first or None
                    continue
                host_path = getattr(paths, name)
                node_result["directories"][name] = {
                    "path": str(host_path),
                    "bytes": int(first),
                    "files": int(rest[0]),
                }
            result["nodes"][node_name] = node_result
        return result

    def storage_usage(self, *, ensure_image: bool = False) -> dict[str, Any]:
        result = self.storage_status(ensure_image=ensure_image)
        total_bytes = 0
        total_files = 0
        for node in result["nodes"].values():
            node_bytes = sum((item["bytes"] or 0) for item in node["directories"].values())
            node_files = sum((item["files"] or 0) for item in node["directories"].values())
            node["total_bytes"] = node_bytes
            node["total_files"] = node_files
            total_bytes += node_bytes
            total_files += node_files
        filesystem_path = self._storage_root()
        while not filesystem_path.exists() and filesystem_path != filesystem_path.parent:
            filesystem_path = filesystem_path.parent
        disk = shutil.disk_usage(filesystem_path)
        result["total_bytes"] = total_bytes
        result["total_files"] = total_files
        result["filesystem"] = {
            "total_bytes": disk.total,
            "used_bytes": disk.used,
            "free_bytes": disk.free,
            "stand_percent_of_filesystem": round(
                total_bytes / disk.total * 100.0 if disk.total else 0.0,
                4,
            ),
        }
        return result

    @serialized
    def storage_init(self) -> dict[str, Any]:
        self._ping()
        self._assert_storage_unshared()
        self._ensure_image()
        self._prepare_storage()
        return self.storage_status()

    @serialized
    def storage_clean(self, *, require_absent_containers: bool = True) -> dict[str, Any]:
        self._ping()
        self._check_clean_target()
        for node_name, node in self._configured_nodes():
            if self._owned_container(node, node_name, check_hash=False) is not None:
                raise DockerRuntimeError(
                    "cannot clean mounted storage while stand containers exist; run down first"
                )
        if self._applied_state_path().exists():
            # Preserve ownership evidence when clearing a legacy v2 stand.
            self._check_storage_owner(claim=True)
        for name in self._configured_node_names():
            self._clean_node_storage(name)
        self._applied_state_path().unlink(missing_ok=True)
        return self.storage_status()
