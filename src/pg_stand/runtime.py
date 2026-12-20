"""Docker SDK lifecycle facade and core container operations."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

import docker
from docker.errors import APIError, DockerException

from pg_stand.config import MANAGED_RESOURCE_SUFFIX, NodeConfig, StandConfig
from pg_stand.credentials import credential_paths, credentials_status, ensure_credentials
from pg_stand.database_credentials import (
    APPLICATION_ACCOUNTS,
    DEFAULT_REPLICATION_USER,
    DatabaseCredentials,
    read_database_credentials,
)
from pg_stand.errors import DockerRuntimeError, PreconditionError
from pg_stand.locking import serialized
from pg_stand.redaction import Redactor
from pg_stand.runtime_common import (
    ACTIVE_LOCK_NETWORK,
    CONFIG_HASH_LABEL,
    CREDENTIAL_ROOT_LABEL,
    DIAGNOSTIC_EXTENSIONS,
    DIAGNOSTIC_PRELOADS,
    INSTANCE_LABEL,
    MAJOR_LABEL,
    MANAGED_LABEL,
    NODE_LABEL,
    PGLOG,
    PGWAL,
    PROJECT_LABEL,
    RESOURCE_KIND_LABEL,
    STORAGE_ROOT_LABEL,
    NodeStoragePaths,
    _sql_identifier,
    _sql_literal,
    active_lock_name,
    diagnostic_postgres_settings,
    discover_active_stand,
    discover_stands,
    effective_postgres_parameters,
    logging_postgres_settings,
    logical_postgres_command,
    managed_dockerfile,
    postgres_data_paths,
    postgres_parameter_file,
    primary_postgres_command,
    standby_bootstrap_script,
    standby_postgres_command,
)
from pg_stand.runtime_docker import DockerResourceMixin
from pg_stand.runtime_nodes import NodeOperationsMixin
from pg_stand.runtime_observe import ObservationMixin
from pg_stand.runtime_replication import ReplicationMixin
from pg_stand.runtime_state import StateStorageMixin

__all__ = [
    "ACTIVE_LOCK_NETWORK",
    "CONFIG_HASH_LABEL",
    "INSTANCE_LABEL",
    "MANAGED_LABEL",
    "PGLOG",
    "PGWAL",
    "PROJECT_LABEL",
    "RESOURCE_KIND_LABEL",
    "StandManager",
    "diagnostic_postgres_settings",
    "discover_active_stand",
    "discover_stands",
    "effective_postgres_parameters",
    "logging_postgres_settings",
    "managed_dockerfile",
    "postgres_data_paths",
    "postgres_parameter_file",
    "primary_postgres_command",
    "standby_bootstrap_script",
    "standby_postgres_command",
]


class _StandManagerCore:
    def __init__(
        self,
        config: StandConfig,
        *,
        client: Any | None = None,
        output: Callable[[str], None] = print,
    ) -> None:
        self.config = config
        self.client = client or docker.from_env()
        self.output = output

    def _database_accounts(self) -> DatabaseCredentials:
        replication = self.config.topology.replication
        replication_username = (
            replication.username if replication is not None else DEFAULT_REPLICATION_USER
        )
        return read_database_credentials(
            credential_paths(self.config.project_directory).database,
            expected_superuser=self.config.postgres.superuser,
            expected_replication_user=replication_username,
        )

    def _superuser_password(self) -> str:
        return self._database_accounts().superuser_password

    def _replication_password(self) -> str:
        return self._database_accounts().replication_password

    def _labels(
        self,
        *,
        node: str | None = None,
        resource_kind: str | None = None,
    ) -> dict[str, str]:
        if resource_kind is None:
            resource_kind = "stand-node" if node in {"primary", "standby", "logical"} else "helper"
            if node is None:
                resource_kind = "network"
        labels = {
            **self.config.docker.labels,
            PROJECT_LABEL: self.config.metadata.name,
            INSTANCE_LABEL: self.config.instance_id,
            CONFIG_HASH_LABEL: self.config.config_hash,
            MAJOR_LABEL: str(self.config.postgres.version),
            MANAGED_LABEL: "true",
            RESOURCE_KIND_LABEL: resource_kind,
        }
        if node:
            labels[NODE_LABEL] = node
        if resource_kind == "active-lock":
            labels[STORAGE_ROOT_LABEL] = str(self.config.storage_root)
            labels[CREDENTIAL_ROOT_LABEL] = str(
                credential_paths(self.config.project_directory).root
            )
        return labels

    def _managed_filters(
        self,
        *,
        resource_kind: str,
        project: str | None,
    ) -> dict[str, list[str]]:
        labels = [
            f"{MANAGED_LABEL}=true",
            f"{RESOURCE_KIND_LABEL}={resource_kind}",
        ]
        if project is not None:
            labels.append(f"{PROJECT_LABEL}={project}")
            labels.append(f"{INSTANCE_LABEL}={self.config.instance_id}")
        return {"label": labels}

    def _find_owned_container(self, name: str) -> Any | None:
        if not name.endswith(MANAGED_RESOURCE_SUFFIX):
            raise DockerRuntimeError(
                f"refusing to inspect container without {MANAGED_RESOURCE_SUFFIX} suffix: {name}"
            )
        containers = self.client.containers.list(
            all=True,
            ignore_removed=True,
            filters=self._managed_filters(
                resource_kind="stand-node",
                project=self.config.metadata.name,
            ),
        )
        return next((container for container in containers if container.name == name), None)

    def _find_owned_helper(self, name: str) -> Any | None:
        if not name.endswith(MANAGED_RESOURCE_SUFFIX):
            raise DockerRuntimeError(
                f"refusing to inspect helper without {MANAGED_RESOURCE_SUFFIX} suffix: {name}"
            )
        containers = self.client.containers.list(
            all=True,
            ignore_removed=True,
            filters=self._managed_filters(
                resource_kind="helper",
                project=self.config.metadata.name,
            ),
        )
        return next((container for container in containers if container.name == name), None)

    def _find_owned_network(self, name: str) -> Any | None:
        if not name.endswith(MANAGED_RESOURCE_SUFFIX):
            raise DockerRuntimeError(
                f"refusing to inspect network without {MANAGED_RESOURCE_SUFFIX} suffix: {name}"
            )
        networks = self.client.networks.list(
            filters=self._managed_filters(
                resource_kind="network",
                project=self.config.metadata.name,
            )
        )
        return next((network for network in networks if network.name == name), None)

    def _find_active_lock(self) -> Any | None:
        networks = self.client.networks.list(
            filters=self._managed_filters(resource_kind="active-lock", project=None)
        )
        return next(
            (
                network
                for network in networks
                if network.name == active_lock_name(self.config.instance_id)
                or (
                    network.name == ACTIVE_LOCK_NETWORK
                    and (network.attrs.get("Labels") or {}).get(INSTANCE_LABEL)
                    == self.config.instance_id
                )
            ),
            None,
        )

    def _acquire_active_lock(self) -> bool:
        lock = self._find_active_lock()
        if lock is not None:
            labels = lock.attrs.get("Labels") or {}
            owner = labels.get(PROJECT_LABEL)
            if owner != self.config.metadata.name:
                raise DockerRuntimeError(
                    f"stand {owner or '<unknown>'} is already active; stop or remove it first"
                )
            self._assert_resource_labels(
                lock,
                "active stand lock",
                check_hash=False,
                expected_name=lock.name,
                expected_kind="active-lock",
            )
            return False
        try:
            self.client.networks.create(
                active_lock_name(self.config.instance_id),
                driver="bridge",
                labels=self._labels(resource_kind="active-lock"),
                check_duplicate=True,
            )
        except APIError as exc:
            raise DockerRuntimeError(
                "cannot acquire the project active-stand lock; another pg-stand process "
                f"may be starting a stand: {exc}"
            ) from exc
        return True

    def _checked_project_lock(self) -> Any | None:
        lock = self._find_active_lock()
        if lock is None:
            return None
        labels = lock.attrs.get("Labels") or {}
        if labels.get(PROJECT_LABEL) != self.config.metadata.name:
            return None
        self._assert_resource_labels(
            lock,
            "active stand lock",
            check_hash=False,
            expected_name=lock.name,
            expected_kind="active-lock",
        )
        return lock

    def _release_active_lock(self) -> None:
        lock = self._checked_project_lock()
        if lock is None:
            return
        self.output(f"RELEASE active_lock={lock.name}")
        lock.remove()

    def _has_running_owned_nodes(self) -> bool:
        containers = self.client.containers.list(
            all=False,
            filters=self._managed_filters(
                resource_kind="stand-node",
                project=self.config.metadata.name,
            ),
        )
        return bool(containers)

    def _configured_nodes(self) -> list[tuple[str, NodeConfig]]:
        result = [("primary", self.config.primary)]
        if self.config.standby is not None:
            result.append(("standby", self.config.standby))
        if self.config.logical is not None:
            result.append(("logical", self.config.logical))
        return result

    def _ping(self) -> None:
        try:
            if not self.client.ping():
                raise DockerRuntimeError("Docker daemon did not answer ping")
        except DockerException as exc:
            raise DockerRuntimeError(f"cannot connect to Docker daemon: {exc}") from exc

    def _ensure_network(self) -> Any:
        name = self.config.docker.network_name
        network = self._find_owned_network(name)
        if network is not None:
            self._assert_resource_labels(
                network,
                "network",
                check_hash=False,
                expected_name=name,
                expected_kind="network",
            )
            return network
        self.output(f"CREATE network={name}")
        return self.client.networks.create(
            name,
            driver="bridge",
            labels=self._labels(resource_kind="network"),
            check_duplicate=True,
        )

    def _assert_resource_labels(
        self,
        resource: Any,
        label: str,
        *,
        check_hash: bool = True,
        expected_name: str | None = None,
        expected_node: str | None = None,
        expected_kind: str | None = None,
    ) -> None:
        attrs = resource.attrs
        labels = attrs.get("Labels")
        if labels is None:
            labels = (attrs.get("Config") or {}).get("Labels")
        labels = labels or {}
        resource_name = getattr(resource, "name", "<unknown>")
        if expected_name is not None and (
            resource_name != expected_name or not expected_name.endswith(MANAGED_RESOURCE_SUFFIX)
        ):
            raise DockerRuntimeError(
                f"refusing to manage {label} with unexpected name {resource_name}"
            )
        if (
            labels.get(PROJECT_LABEL) != self.config.metadata.name
            or labels.get(INSTANCE_LABEL) != self.config.instance_id
            or labels.get(MANAGED_LABEL) != "true"
        ):
            raise DockerRuntimeError(
                f"existing {label} {getattr(resource, 'name', '<unknown>')} is not owned by "
                f"this pg-stand project instance {self.config.metadata.name}"
            )
        if expected_node is not None and labels.get(NODE_LABEL) != expected_node:
            raise DockerRuntimeError(
                f"existing {label} {resource_name} has an unexpected node ownership label"
            )
        if expected_kind is not None and labels.get(RESOURCE_KIND_LABEL) != expected_kind:
            raise DockerRuntimeError(
                f"existing {label} {resource_name} has an unexpected resource-kind label"
            )
        if expected_kind == "active-lock" and labels.get(STORAGE_ROOT_LABEL) not in (
            None,
            str(self._storage_root()),
        ):
            raise DockerRuntimeError(
                "active lease uses another storage root, use the original profile"
            )
        if check_hash and labels.get(CONFIG_HASH_LABEL) != self.config.config_hash:
            raise DockerRuntimeError(
                f"existing {label} was created from a different configuration; "
                "run down and then up to recreate containers"
            )

    def _container_environment(self) -> dict[str, str]:
        postgres = self.config.postgres
        pgdata, _ = postgres_data_paths(postgres.version)
        replication = self.config.topology.replication
        return {
            "POSTGRES_DB": postgres.database,
            "POSTGRES_USER": postgres.superuser,
            # initdb needs only a throwaway password. Once the final server is up
            # we set the real one via the local socket, outside Docker Config.Env.
            "POSTGRES_PASSWORD_FILE": "/proc/sys/kernel/random/uuid",
            "POSTGRES_INITDB_ARGS": f"{postgres.initdb_args} --waldir={PGWAL}",
            "PGDATA": pgdata,
            "PG_STAND_TLS_ENABLED": "1" if postgres.tls.enabled else "0",
            "PG_STAND_REPLICATION_USER": replication.username if replication else "",
        }

    def _ensure_database_container(
        self,
        *,
        node_name: str,
        node: NodeConfig,
        storage: NodeStoragePaths,
        network: Any,
        command: list[str],
    ) -> Any:
        container = self._owned_container(node, node_name)
        if container is not None:
            container.reload()
            self._require_matching_resources(self._container_drift(container, node_name, node))
            self._connect_external_networks(container)
            if container.status != "running":
                if container.status == "restarting":
                    container.stop(timeout=30)
                self._sync_parameter_file(node_name)
                self.output(f"START node={node_name} container={node.container_name}")
                container.start()
            return container
        if self._read_applied_state() and storage.data.is_dir():
            self._sync_parameter_file(node_name)
        self.output(f"CREATE node={node_name} container={node.container_name}")
        try:
            container = self.client.containers.run(
                self.config.postgres.image_name,
                command=command,
                name=node.container_name,
                detach=True,
                environment=self._container_environment(),
                volumes=self._database_binds(storage),
                ports=self._node_ports(node),
                network=network.name,
                labels=self._labels(node=node_name, resource_kind="stand-node"),
                hostname=node.container_name,
                shm_size=node.shm_size,
                nano_cpus=int(node.cpu_limit * 1_000_000_000),
                mem_limit=node.memory_limit,
                restart_policy={"Name": "unless-stopped"},
                # Without an init process the postmaster is PID 1 and adopts orphaned
                # children (docker exec/ssh pipelines). PostgreSQL 18 treats an unknown
                # child exiting with a non-zero status as a backend crash and restarts
                # the whole cluster (observed 2026-09-11 on pg-trace: exit code 141).
                init=True,
            )
            self._connect_external_networks(container)
            return container
        except APIError as exc:
            raise DockerRuntimeError(
                f"cannot create {node_name} container {node.container_name}: {exc}"
            ) from exc

    def _exec(
        self,
        container: Any,
        command: list[str],
        *,
        environment: dict[str, str] | None = None,
        check: bool = True,
    ) -> str:
        try:
            result = container.exec_run(command, environment=environment)
        except DockerException as exc:
            raise DockerRuntimeError(
                f"cannot execute {command[0]} in {container.name} ({type(exc).__name__})"
            ) from None
        output = (result.output or b"").decode("utf-8", errors="replace").strip()
        if check and result.exit_code != 0:
            message = f"{command[0]} failed in {container.name} with exit {result.exit_code}"
            if output and command[0] == "psql":
                message += ": " + Redactor(self.config.project_directory).text(
                    output.splitlines()[0]
                )
            raise DockerRuntimeError(message)
        return output

    def _psql(
        self,
        container: Any,
        sql: str,
        *,
        database: str = "postgres",
        synchronous_commit_off: bool = False,
    ) -> str:
        # Local socket connections use the managed local HBA entry. Never echo
        # credential-bearing statements in Docker command arguments or failures.
        options = ["-c synchronous_commit=off"] if synchronous_commit_off else []
        # Empty PGAPPNAME suppresses psql's client override of application_name.
        environment = {"PGAPPNAME": ""}
        command = [
            "psql",
            "-X",
            "--set",
            "ON_ERROR_STOP=1",
            "--tuples-only",
            "--no-align",
            "--username",
            self.config.postgres.superuser,
            "--dbname",
            database,
        ]
        if synchronous_commit_off and re.search(r"(?i)\bpassword\b", sql):
            options += [
                "-c log_statement=none",
                "-c log_min_error_statement=panic",
                "-c log_min_duration_statement=-1",
                "-c log_duration=off",
                "-c auto_explain.log_min_duration=-1",
                "-c track_activities=off",
                "-c pg_stat_statements.track=none",
                "-c debug_print_parse=off",
                "-c debug_print_rewritten=off",
                "-c debug_print_plan=off",
            ]
            if self.config.postgres.version >= 12:
                options.append("-c log_transaction_sample_rate=0")
            if self.config.postgres.version >= 13:
                options.append("-c log_min_duration_sample=-1")
            environment["PG_STAND_SQL"] = sql
            command = [
                "/bin/sh",
                "-ec",
                'printf "%s\\n" "$PG_STAND_SQL" | "$@"',
                "pg-stand-sql",
                *command,
            ]
        else:
            command.extend(["--command", sql])
        if options:
            environment["PGOPTIONS"] = " ".join(options)
        return self._exec(container, command, environment=environment)

    def _wait_for_postgres(self, container: Any, timeout_seconds: float) -> None:
        deadline = time.monotonic() + timeout_seconds
        last_output = ""
        while time.monotonic() < deadline:
            container.reload()
            if container.status in {"exited", "dead"}:
                logs = container.logs(tail=100).decode("utf-8", errors="replace")
                logs = Redactor(self.config.project_directory).text(logs)
                raise DockerRuntimeError(
                    f"container {container.name} stopped during startup\n{logs}"
                )
            result = container.exec_run(
                [
                    "/bin/sh",
                    "-ceu",
                    """process=$(cat /proc/1/comm)
if [ "$process" = "docker-init" ]; then
  # Its first child is the entrypoint, which execs the final server. Later
  # children may include the temporary initdb server adopted by docker-init.
  for child in $(cat /proc/1/task/1/children); do
    process=$(cat "/proc/$child/comm")
    break
  done
fi
if [ "$process" != "postgres" ]; then
  echo "container main process is $process, waiting for final postgres process"
  exit 1
fi
exec pg_isready --username "$1" --dbname postgres
""",
                    "pg-stand-readiness",
                    self.config.postgres.superuser,
                ]
            )
            last_output = (result.output or b"").decode("utf-8", errors="replace").strip()
            if result.exit_code == 0:
                return
            time.sleep(1.0)
        raise DockerRuntimeError(
            f"PostgreSQL in {container.name} was unavailable after {timeout_seconds}s: "
            f"{last_output}"
        )

    def _pgbouncer_probe(self, container: Any, port: int, *, plaintext: bool = False) -> Any:
        environment = {
            "PGSSLMODE": "disable",
            "PGPASSWORD": self._superuser_password(),
        }
        if self.config.postgres.tls.enabled and not plaintext:
            environment = {
                "PGSSLMODE": "verify-ca",
                "PGSSLROOTCERT": "/pg-stand-tls/ca.crt",
                "PGSSLCERT": "/pg-stand-tls/postgres.crt",
                "PGSSLKEY": "/pg-stand-tls/postgres.key",
            }
        return container.exec_run(
            [
                "psql",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--username",
                self.config.postgres.superuser,
                "--dbname",
                self.config.postgres.database,
                "--tuples-only",
                "--no-align",
                "--set",
                "ON_ERROR_STOP=1",
                "--command",
                "select current_database() || '|' || current_user",
            ],
            environment=environment,
        )

    def _wait_for_pgbouncers(self, container: Any, node_name: str, timeout_seconds: float) -> None:
        deadline = time.monotonic() + timeout_seconds
        while True:
            checks = self._node_pgbouncer_health_checks(container, node_name)
            failures = [item["summary"] for item in checks if item["status"] != "healthy"]
            if not failures:
                return
            if time.monotonic() >= deadline:
                raise DockerRuntimeError(
                    f"PgBouncer in {container.name} was unavailable after {timeout_seconds}s: "
                    + ", ".join(failures)
                )
            time.sleep(1.0)

    def _ensure_diagnostic_extensions(self, container: Any) -> None:
        self._exec(
            container,
            [
                "/bin/sh",
                "-ceu",
                'test -f "$(pg_config --pkglibdir)/auto_explain.so"',
            ],
        )
        available = set(
            self._psql(
                container,
                "select name from pg_catalog.pg_available_extensions "
                "where name = any (array["
                + ",".join(_sql_literal(name) for name in DIAGNOSTIC_EXTENSIONS)
                + "]) order by name",
                database=self.config.postgres.database,
                synchronous_commit_off=True,
            ).splitlines()
        )
        missing = sorted(set(DIAGNOSTIC_EXTENSIONS) - available)
        if missing:
            raise DockerRuntimeError(
                f"image {self.config.postgres.image_name} lacks diagnostic extensions: "
                + ", ".join(missing)
            )
        # Include postgres and template1, so databases created later inherit the
        # same diagnostic support. Keep template0 pristine and non-connectable
        # databases untouched.
        databases = self._diagnostic_databases(container)
        for database in databases:
            for extension in DIAGNOSTIC_EXTENSIONS:
                self._psql(
                    container,
                    f"create extension if not exists {_sql_identifier(extension)}",
                    database=database,
                    synchronous_commit_off=True,
                )
        preload_value = self._psql(
            container,
            "show shared_preload_libraries",
            database=self.config.postgres.database,
        )
        actual_preloads = [item.strip() for item in preload_value.split(",") if item.strip()]
        if actual_preloads != list(DIAGNOSTIC_PRELOADS):
            raise DockerRuntimeError(
                "unexpected shared_preload_libraries order: " + ",".join(actual_preloads)
            )

    def _diagnostic_databases(self, container: Any) -> list[str]:
        value = self._psql(
            container,
            "select coalesce(json_agg(datname order by datname), '[]'::json)::text "
            "from pg_catalog.pg_database where datallowconn and datname <> 'template0'",
            database=self.config.postgres.database,
            synchronous_commit_off=True,
        )
        return json.loads(value)

    def _ensure_superuser_password(self, container: Any) -> None:
        self._psql(
            container,
            f"alter role {_sql_identifier(self.config.postgres.superuser)} "
            f"with password {_sql_literal(self._superuser_password())}",
            synchronous_commit_off=True,
        )

    def _ensure_application_databases(self, container: Any) -> None:
        credentials = self._database_accounts()
        for account in credentials.applications:
            role = _sql_identifier(account.owner)
            role_name = _sql_literal(account.owner)
            password = _sql_literal(account.password)
            self._psql(
                container,
                f"""
DO $pg_stand$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = {role_name}) THEN
    ALTER ROLE {role} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
      PASSWORD {password};
  ELSE
    CREATE ROLE {role} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
      PASSWORD {password};
  END IF;
END
$pg_stand$;
""",
                synchronous_commit_off=True,
            )
            exists = self._psql(
                container,
                "select count(*) from pg_catalog.pg_database where datname = "
                + _sql_literal(account.database),
                synchronous_commit_off=True,
            ).strip()
            if exists == "0":
                self._psql(
                    container,
                    f"create database {_sql_identifier(account.database)} owner {role}",
                    synchronous_commit_off=True,
                )
            else:
                self._psql(
                    container,
                    f"alter database {_sql_identifier(account.database)} owner to {role}",
                    synchronous_commit_off=True,
                )

    @serialized
    def up(self, *, timeout_seconds: float = 180.0) -> dict[str, Any]:
        self._ping()
        self._assert_up_configuration_is_applied()
        return self._activate(timeout_seconds=timeout_seconds)

    def _activate(self, *, timeout_seconds: float, image_ready: bool = False) -> dict[str, Any]:
        acquired_lock = self._acquire_active_lock()
        try:
            self._require_matching_resources(self._assert_resource_conflicts())
            self._check_storage_owner()
            if self._read_applied_state() or self._has_running_owned_nodes():
                self._assert_existing_credentials()
            if not image_ready:
                self._ensure_image()
                self._validate_startup_parameters()
            result = self._up_locked(timeout_seconds=timeout_seconds)
            self._require_ready(candidate=True)
            self._record_applied_state()
            self.output(f"READY project={self.config.metadata.name}")
            return result
        except Exception:
            if acquired_lock and not self._has_running_owned_nodes():
                self._release_active_lock()
            raise

    def _postgres_command(self, name: str) -> list[str]:
        build_command = {
            "primary": primary_postgres_command,
            "standby": standby_postgres_command,
            "logical": logical_postgres_command,
        }[name]
        return build_command(self.config)

    def _start_node(self, name: str, node: NodeConfig, network: Any, timeout: float) -> Any:
        container = self._ensure_database_container(
            node_name=name,
            node=node,
            storage=self._node_storage(name),
            network=network,
            command=self._postgres_command(name),
        )
        self._wait_for_postgres(container, timeout)
        if name != "standby":
            self._ensure_superuser_password(container)
            self._ensure_application_databases(container)
        self._ensure_node_parameters(container, name, timeout)
        if name == "standby":
            self._wait_for_recovery(container, timeout)
        else:
            self._ensure_diagnostic_extensions(container)
        self._wait_for_pgbouncers(container, name, timeout)
        return container

    def _assert_existing_credentials(self) -> None:
        credential_state = credentials_status(self.config.project_directory)
        credentials_ready = all(
            credential_state[name]["state"] == "ready" for name in ("ssh", "tls", "database")
        )
        if not credentials_ready:
            raise DockerRuntimeError(
                "credentials are missing or incomplete for an existing stand; "
                "restore .pg_stand/credentials or recreate the stand with cleared data"
            )
        self._database_accounts()

    def _check_node_operation(self) -> None:
        self._ping()
        self._assert_current_stand_is_active()
        self._assert_up_configuration_is_applied()
        self._check_storage_owner()
        self._assert_existing_credentials()
        self._require_matching_resources(self._assert_resource_conflicts())

    def _up_locked(self, *, timeout_seconds: float) -> dict[str, Any]:
        replication = self.config.topology.replication
        ensure_credentials(
            self.config.project_directory,
            superuser=self.config.postgres.superuser,
            replication_username=(
                replication.username if replication is not None else DEFAULT_REPLICATION_USER
            ),
            output=self.output,
        )
        self._prepare_storage()
        network = self._ensure_network()
        primary = self._start_node("primary", self.config.primary, network, timeout_seconds)
        result: dict[str, Any] = {
            "project": self.config.metadata.name,
            "postgres_version": self.config.postgres.version,
            "image": self.config.postgres.image_name,
            "topology": self.config.topology.mode,
            "databases": [
                {"database": database, "owner": owner} for database, owner in APPLICATION_ACCOUNTS
            ],
            "primary": asdict(self.config.primary),
        }
        if not self.config.is_replicated:
            return result

        self._configure_replication_access(primary)
        standby = self.config.standby
        if standby is None:
            raise DockerRuntimeError("physical standby configuration is incomplete")
        standby_storage = self._node_storage("standby")
        self._prepare_standby_data(primary, standby_storage, network)
        self._start_node("standby", standby, network, timeout_seconds)
        replication_state = self._apply_replication_mode(primary, timeout_seconds)
        result["standby"] = asdict(standby)
        result["replication"] = replication_state
        if self.config.has_logical_replica:
            logical = self.config.logical
            if logical is None:
                raise DockerRuntimeError("logical replica configuration is incomplete")
            logical_container = self._start_node("logical", logical, network, timeout_seconds)
            logical_state = self._configure_logical_replication(
                primary,
                logical_container,
                timeout_seconds,
            )
            result["logical"] = asdict(logical)
            result["logical_replication"] = logical_state
        return result

    def _owned_container(
        self,
        node: NodeConfig,
        node_name: str,
        *,
        check_hash: bool = False,
    ) -> Any | None:
        container = self._find_owned_container(node.container_name)
        if container is None:
            return None
        self._assert_resource_labels(
            container,
            f"{node_name} container",
            check_hash=check_hash,
            expected_name=node.container_name,
            expected_node=node_name,
            expected_kind="stand-node",
        )
        return container

    def _assert_current_stand_is_active(self) -> None:
        lock = self._find_active_lock()
        if lock is None:
            raise DockerRuntimeError("no active pg-stand stand; run up first")
        labels = lock.attrs.get("Labels") or {}
        if labels.get(PROJECT_LABEL) != self.config.metadata.name:
            raise DockerRuntimeError(
                f"stand {labels.get(PROJECT_LABEL) or '<unknown>'} is active instead of "
                f"{self.config.metadata.name}"
            )
        self._assert_resource_labels(
            lock,
            "active stand lock",
            check_hash=False,
            expected_name=lock.name,
            expected_kind="active-lock",
        )

    def _parameter_contexts(self, container: Any, names: set[str]) -> dict[str, str]:
        if not names:
            return {}
        values = ",".join(_sql_literal(name) for name in sorted(names))
        output = self._psql(
            container,
            "select lower(name) || '|' || context from pg_catalog.pg_settings "
            f"where lower(name) in ({values}) order by name",
        )
        contexts = dict(line.split("|", 1) for line in output.splitlines() if "|" in line)
        missing = sorted(names - contexts.keys())
        if missing:
            raise DockerRuntimeError(
                "PostgreSQL parameters are unavailable on this major: " + ", ".join(missing)
            )
        return contexts

    @serialized
    def apply(
        self,
        *,
        mode: str,
        timeout_seconds: float = 180.0,
        stop_timeout_seconds: int = 30,
        plan_hash: str | None = None,
    ) -> dict[str, Any]:
        if mode not in {"reload", "restart"}:
            raise DockerRuntimeError(f"unknown apply mode: {mode}")
        plan = self.plan(requested_mode=mode)
        if plan_hash is not None and plan["plan_hash"] != plan_hash:
            raise PreconditionError("stale plan: review the current stand plan")
        if plan["required_action"] == "blocked":
            raise PreconditionError(plan["reason"])
        if not plan["can_apply"]:
            raise DockerRuntimeError(plan["reason"])
        if mode == "restart":
            result = self._replace_containers(timeout_seconds, stop_timeout_seconds)
            return {"mode": mode, "project": self.config.metadata.name, "stand": result}
        return self._reload_parameters(plan, timeout_seconds)

    @serialized
    def restart(self, *, timeout_seconds: float, stop_timeout_seconds: int) -> dict[str, Any]:
        self._assert_up_configuration_is_applied()
        self._check_storage_owner()
        self._require_matching_resources(self._assert_resource_conflicts())
        if self._read_applied_state() or self._has_running_owned_nodes():
            self._assert_existing_credentials()
        self._ensure_image()
        self._validate_startup_parameters()
        self.stop(timeout_seconds=stop_timeout_seconds)
        return self._activate(timeout_seconds=timeout_seconds, image_ready=True)

    @serialized
    def stop(self, *, timeout_seconds: int = 30) -> None:
        self._ping()
        self._checked_project_lock()
        for node_name, node in self._configured_nodes():
            container = self._owned_container(node, node_name, check_hash=False)
            if container is None:
                continue
            container.reload()
            if container.status not in {"created", "exited", "dead"}:
                self.output(f"STOP node={node_name} container={node.container_name}")
                container.stop(timeout=timeout_seconds)
        self._release_active_lock()

    @serialized
    def down(
        self,
        *,
        clear_data: bool = False,
        timeout_seconds: int = 30,
        release_lock: bool = True,
    ) -> None:
        self._ping()
        self._checked_project_lock()
        if clear_data:
            self._check_clean_target()
            self._acquire_active_lock()
        helper_name = f"{self.config.metadata.name}-standby-bootstrap{MANAGED_RESOURCE_SUFFIX}"
        self._remove_stale_helper(helper_name, check_hash=False)
        nodes = list(reversed(self._configured_nodes()))
        for node_name, node in nodes:
            container = self._owned_container(node, node_name, check_hash=False)
            if container is None:
                continue
            container.reload()
            if container.status not in {"created", "exited", "dead"}:
                self.output(f"STOP node={node_name} container={node.container_name}")
                container.stop(timeout=timeout_seconds)
            self.output(f"REMOVE node={node_name} container={node.container_name}")
            container.remove(force=False, v=True)
        network = self._find_owned_network(self.config.docker.network_name)
        if network is not None:
            self._assert_resource_labels(
                network,
                "network",
                check_hash=False,
                expected_name=self.config.docker.network_name,
                expected_kind="network",
            )
            self.output(f"REMOVE network={network.name}")
            network.remove()
        if clear_data:
            self.storage_clean(require_absent_containers=True)
        if release_lock:
            self._release_active_lock()

    @serialized
    def recreate(
        self,
        *,
        clear_data: bool = False,
        timeout_seconds: float = 180.0,
        stop_timeout_seconds: int = 30,
    ) -> dict[str, Any]:
        if not clear_data:
            self._assert_up_configuration_is_applied()
            self._check_storage_owner()
            if self._read_applied_state():
                self._assert_existing_credentials()
        self._assert_resource_conflicts()
        return self._replace_containers(
            timeout_seconds, stop_timeout_seconds, clear_data=clear_data
        )

    def _replace_containers(
        self, timeout_seconds: float, stop_timeout_seconds: int, *, clear_data: bool = False
    ) -> dict[str, Any]:
        # Resolve the configured image before interrupting the running stand.
        if clear_data:
            self._check_clean_target()
        self._ensure_image()
        self._validate_startup_parameters()
        state = self._read_applied_state() if not clear_data else None
        self.down(clear_data=clear_data, timeout_seconds=stop_timeout_seconds)
        try:
            return self._activate(timeout_seconds=timeout_seconds, image_ready=True)
        except Exception as exc:
            if state is not None and isinstance(state.get("parameters"), dict):
                self._restore_parameter_files(state["parameters"], exc)
            raise


class StandManager(
    DockerResourceMixin,
    ReplicationMixin,
    ObservationMixin,
    NodeOperationsMixin,
    StateStorageMixin,
    _StandManagerCore,
):
    """Public stand manager composed from focused runtime operation mixins."""
