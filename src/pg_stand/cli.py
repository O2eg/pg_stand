"""Command-line interface for pg-stand."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import docker
import yaml

from pg_stand.assets import initialize_project
from pg_stand.cli_parser import _parser
from pg_stand.config import StandConfig, load_config
from pg_stand.errors import ConfigError, DockerRuntimeError, PgStandError, PreconditionError
from pg_stand.orchestration import EXIT_CODES, MACHINE_UNSUPPORTED, envelope, static_capabilities
from pg_stand.redaction import Redactor
from pg_stand.runtime import StandManager, discover_active_stand, discover_stands

_DURATION_RE = re.compile(r"^(?P<value>[0-9]+(?:\.[0-9]+)?)(?P<unit>[smhd])$")


def _emit(value: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, indent=2, sort_keys=True))
    else:
        print(yaml.safe_dump(value, sort_keys=False, allow_unicode=True).rstrip())


def _emit_stream(value: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, sort_keys=True), flush=True)
    else:
        print("---")
        print(yaml.safe_dump(value, sort_keys=False, allow_unicode=True).rstrip(), flush=True)


def _moment(value: str, *, now: datetime | None = None) -> datetime:
    reference = now or datetime.now(timezone.utc)
    match = _DURATION_RE.fullmatch(value.strip().lower())
    try:
        if match:
            factors = {"s": 1, "m": 60, "h": 3600, "d": 86400}
            seconds = float(match.group("value")) * factors[match.group("unit")]
            return reference - timedelta(seconds=seconds)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ConfigError(
            "invalid time, use an ISO-8601 timestamp or duration such as 30m"
        ) from None


def _health_options(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "max_physical_lag_bytes": args.max_physical_lag_bytes,
        "max_physical_lag_seconds": args.max_physical_lag_seconds,
        "max_logical_lag_seconds": args.max_logical_lag_seconds,
        "min_free_bytes": args.min_free_bytes,
    }


def _manager(config: StandConfig) -> StandManager:
    return StandManager(config, output=lambda message: print(message, file=sys.stderr))


def _postgres_parameters_override(value: str | None) -> dict[str, Any] | None:
    if value is None:
        return None
    try:
        if value == "-":
            document = json.load(sys.stdin)
        else:
            document = json.loads(Path(value).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read PostgreSQL parameters JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ConfigError("PostgreSQL parameters JSON must be an object")
    configurator_artifact = "postgresql_conf" in document
    if configurator_artifact:
        document = document["postgresql_conf"]
    elif isinstance(document.get("postgresql"), dict) and "parameters" in document["postgresql"]:
        document = document["postgresql"]["parameters"]
    if not isinstance(document, dict):
        raise ConfigError("PostgreSQL parameters JSON must resolve to a parameter object")
    if configurator_artifact:
        document = {
            name: _decode_postgresql_conf_value(parameter_value)
            for name, parameter_value in document.items()
        }
    return document


def _decode_postgresql_conf_value(value: Any) -> Any:
    """Convert pg_configurator's rendered string literals to semantic values."""
    if isinstance(value, str) and len(value) >= 2 and value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def _watch(manager: StandManager, args: argparse.Namespace, *, replication_only: bool) -> int:
    samples = 0
    redactor = Redactor(manager.config.project_directory)
    while args.count == 0 or samples < args.count:
        value = manager.replication_status() if replication_only else manager.overview()
        _emit_stream(redactor.result(value), as_json=args.json or args.json_lines)
        samples += 1
        if args.count == 0 or samples < args.count:
            time.sleep(args.interval)
    return 0


def _emit_pretty_logs(records: list[dict[str, Any]]) -> None:
    for record in records:
        backend = f" {record['backend_type']}" if record["backend_type"] else ""
        print(
            f"{record['log_time']} [{record['node']}] {record['severity']}{backend}: "
            f"{record['message']}"
        )
        for key in ("detail", "hint", "context", "query"):
            if record[key]:
                print(f"  {key}: {record[key]}")


@dataclass(frozen=True)
class CommandResult:
    value: Any = None
    code: int = 0


def _execute(args: argparse.Namespace, config: StandConfig | None) -> CommandResult:
    if args.command == "active":
        result = discover_active_stand(project_directory=args.project, name=args.name)
        return CommandResult(result, 0 if result["active"] else 1)
    if args.command == "list":
        return CommandResult(discover_stands())
    if args.command == "init":
        return CommandResult(
            initialize_project(args.directory or args.project or ".", force=args.force)
        )
    if args.command == "capabilities" and config is None:
        return CommandResult(static_capabilities())
    if config is None:
        raise ConfigError(f"--config is required for {args.command}")
    if args.command == "validate":
        result = {
            "valid": True,
            "config": str(config.source),
            "project": config.metadata.name,
            "postgres_version": config.postgres.version,
            "image": config.postgres.image_name,
            "topology": config.topology.mode,
            "tls": config.postgres.tls.enabled,
        }
        return CommandResult(result)
    if args.command == "show":
        return CommandResult(config.public_document())

    if args.command in {"logs", "events"}:
        now = datetime.now(timezone.utc)
        start = _moment(args.since, now=now) if args.since is not None else None
        end = _moment(args.until, now=now) if args.until is not None else None
    manager = _manager(config)
    if args.command == "up":
        result = manager.up(timeout_seconds=args.timeout)
    elif args.command == "status":
        result = manager.status()
    elif args.command == "plan":
        result = manager.plan()
        return CommandResult(result, 2 if result["required_action"] == "blocked" else 0)
    elif args.command == "resources":
        result = manager.resources(args.node)
    elif args.command == "health":
        result = manager.health(**_health_options(args))
        return CommandResult(result, int(result["exit_code"]))
    elif args.command == "wait":
        result = manager.wait_until_healthy(
            timeout_seconds=args.timeout,
            interval_seconds=args.interval,
            **_health_options(args),
        )
        return CommandResult(result, int(result["exit_code"]))
    elif args.command == "watch":
        return CommandResult(code=_watch(manager, args, replication_only=False))
    elif args.command == "replication":
        if args.replication_command == "watch":
            return CommandResult(code=_watch(manager, args, replication_only=True))
        result = manager.replication_status()
    elif args.command == "apply":
        requested_mode = "restart" if args.restart else ("reload" if args.reload else None)
        if args.dry_run:
            result = manager.plan(requested_mode=requested_mode)
            if result["required_action"] == "blocked":
                return CommandResult(result, 2)
            return CommandResult(result, 0 if result["can_apply"] else 1)
        if requested_mode is None:
            raise ConfigError("apply requires --reload or --restart unless --dry-run is used")
        result = manager.apply(
            mode=requested_mode,
            plan_hash=args.plan_hash,
            timeout_seconds=args.timeout,
            stop_timeout_seconds=args.stop_timeout,
        )
    elif args.command == "stop":
        manager.stop(timeout_seconds=args.timeout)
        result = {"project": config.metadata.name, "state": "stopped"}
    elif args.command == "restart":
        result = manager.restart(
            timeout_seconds=args.timeout, stop_timeout_seconds=args.stop_timeout
        )
    elif args.command == "recreate":
        result = manager.recreate(
            clear_data=args.clear_data,
            timeout_seconds=args.timeout,
            stop_timeout_seconds=args.stop_timeout,
        )
    elif args.command == "down":
        manager.down(clear_data=args.clear_data, timeout_seconds=args.timeout)
        result = {
            "project": config.metadata.name,
            "state": "removed",
            "data_cleared": args.clear_data,
        }
    elif args.command == "storage":
        if args.storage_command == "init":
            result = manager.storage_init()
        elif args.storage_command == "status":
            result = manager.storage_status()
        elif args.storage_command == "usage":
            result = manager.storage_usage()
        elif args.storage_command == "clean":
            result = manager.storage_clean()
        else:  # pragma: no cover
            raise AssertionError(f"unhandled storage command: {args.storage_command}")
    elif args.command == "logical":
        result = manager.logical_sync(
            full=args.full, timeout_seconds=args.timeout, stop_timeout_seconds=args.stop_timeout
        )
    elif args.command == "standby":
        result = manager.standby_reinit(
            timeout_seconds=args.timeout, stop_timeout_seconds=args.stop_timeout
        )
    elif args.command == "node":
        if args.node_command == "inspect":
            result = manager.node_inspect(args.node)
        else:
            result = manager.node_restart(
                args.node,
                timeout_seconds=args.timeout,
                stop_timeout_seconds=args.stop_timeout,
            )
    elif args.command == "logs":
        has_filters = any((args.since, args.until, args.severity, args.backend_type, args.contains))
        if args.follow:
            if args.node == "all" or has_filters or args.format != "raw":
                raise DockerRuntimeError("--follow supports one node in raw format without filters")
            manager.logs(args.node, follow=True, tail=args.tail)
            return CommandResult()
        elif args.format == "raw" and args.node != "all" and not has_filters and not args.json:
            manager.logs(args.node, tail=args.tail)
            return CommandResult()
        else:
            records = manager.log_records(
                args.node,
                tail=args.tail,
                since=start,
                until=end,
                severity=args.severity,
                backend_type=args.backend_type,
                contains=args.contains,
            )
            return CommandResult(records)
    elif args.command == "events":
        if args.follow and args.until:
            raise DockerRuntimeError("events --follow cannot be combined with --until")
        since = int(start.timestamp())
        until = None if args.follow else int((end or now).timestamp())
        events = manager.docker_events(since_epoch=since, until_epoch=until, count=args.count)
        if args.machine:
            return CommandResult(list(events))
        redactor = Redactor(config.project_directory)
        for event in events:
            _emit_stream(redactor.result(event), as_json=args.json or args.json_lines)
        return CommandResult()
    elif args.command == "doctor":
        result = manager.doctor()
        return CommandResult(result, int(result["exit_code"]))
    elif args.command == "capabilities":
        result = manager.capabilities()
    elif args.command == "dsn":
        result = manager.connection_info(
            args.node, database=args.database, show_password=args.show_password
        )
    elif args.command == "psql":
        return CommandResult(code=manager.run_psql(args.node, database=args.database))
    elif args.command == "ssh":
        return CommandResult(code=manager.run_ssh(args.node))
    elif args.command == "image":
        if args.image_command == "list":
            result = manager.image_list()
        elif args.image_command == "inspect":
            result = manager.image_inspect()
        else:
            result = manager.image_build()
    elif args.command == "cleanup":
        if args.cleanup_command == "status":
            result = manager.cleanup_status()
        else:
            result = manager.cleanup(
                remove_containers=args.containers or args.all,
                remove_storage=args.storage or args.all,
                remove_images=args.images,
                remove_cache=args.cache,
                remove_credentials=args.all,
                stop_timeout_seconds=args.stop_timeout,
            )
    elif args.command == "sql":
        result = manager.sql(args.node, args.statement, database=args.database)
    else:  # pragma: no cover
        raise AssertionError(f"unhandled command: {args.command}")
    return CommandResult(result)


def _command_name(args: argparse.Namespace) -> str:
    nested = (
        "replication_command",
        "storage_command",
        "logical_command",
        "standby_command",
        "node_command",
        "image_command",
        "cleanup_command",
    )
    parts = [args.command]
    parts.extend(str(value) for name in nested if (value := getattr(args, name, None)))
    return " ".join(parts)


def _machine_supported(args: argparse.Namespace) -> bool:
    name = _command_name(args)
    if getattr(args, "follow", False):
        name += " --follow"
    if getattr(args, "show_password", False):
        name += " --show-password"
    return name not in MACHINE_UNSUPPORTED


def _machine_status(args: argparse.Namespace, result: Any, exit_code: int) -> str:
    if args.command in {"plan", "apply"} and isinstance(result, dict):
        if result.get("required_action") == "blocked":
            return "blocked"
    if exit_code == 0:
        return "succeeded"
    if exit_code in {1, EXIT_CODES["partial"]}:
        return "partial"
    return "failed"


def _emit_machine(
    args: argparse.Namespace,
    *,
    result: Any = None,
    status: str = "succeeded",
    error: dict[str, Any] | None = None,
    config: StandConfig | None = None,
) -> None:
    artifacts = []
    if config is not None:
        artifacts.append(
            {
                "kind": "StandConfiguration",
                "schema_version": "pg_stand/v1",
                "hash": config.config_hash,
                "path": str(config.source),
            }
        )
    _emit(
        envelope(
            _command_name(args),
            status,
            request_id=args.request_id,
            result=result,
            artifacts=artifacts,
            error=error,
        ),
        as_json=True,
    )


def _render(args: argparse.Namespace, config: StandConfig | None, response: CommandResult) -> int:
    result, code = response.value, response.code
    if not (args.command == "dsn" and args.show_password and not args.machine):
        result = Redactor(config.project_directory if config else None).result(result)
    if args.machine:
        if args.command == "capabilities" and config is not None:
            result = {"contract": static_capabilities(), "target": result}
        elif args.command == "sql":
            result = {"stdout": result}
        status = _machine_status(args, result, code)
        _emit_machine(args, result=result, status=status, config=config)
        if status == "blocked":
            return EXIT_CODES["precondition_failed"]
        return EXIT_CODES["partial"] if code == 1 else code
    if result is not None:
        if args.command == "sql":
            print(result)
        elif args.command == "logs" and not args.json and args.format != "json":
            _emit_pretty_logs(result)
        else:
            _emit(result, as_json=args.json or getattr(args, "format", None) == "json")
    return code


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    options = argv[: argv.index("--")] if "--" in argv else argv
    parser = _parser(machine="--machine" in options)
    args = argparse.Namespace()
    try:
        parser.parse_args(argv, namespace=args)
        if args.component_capabilities:
            args.command = "capabilities"
        elif args.command is None:
            parser.error("a command is required")
    except ConfigError as exc:
        args.command = args.command or "unknown"
        _emit_machine(
            args, status="failed", error={"code": "validation_error", "message": str(exc)}
        )
        return EXIT_CODES["validation_error"]
    if args.machine and not _machine_supported(args):
        _emit_machine(
            args,
            status="failed",
            error={
                "code": "unsupported",
                "message": "streaming or interactive command unavailable in machine mode",
            },
        )
        return EXIT_CODES["unsupported"]
    config = None
    try:
        if args.machine:
            args.json = True
        if args.config is not None and args.command not in {"active", "list", "init"}:
            config = load_config(
                args.config,
                project_directory=args.project,
                postgres_version=args.postgres_version,
                tls_enabled=args.tls,
                postgres_parameters=_postgres_parameters_override(args.parameters_json),
            )
        return _render(args, config, _execute(args, config))
    except (PgStandError, docker.errors.DockerException, OSError, KeyboardInterrupt) as exc:
        interrupted = isinstance(exc, KeyboardInterrupt)
        message = (
            "interrupted"
            if interrupted
            else Redactor(config.project_directory if config else args.project or Path.cwd()).text(
                str(exc)
            )
        )
        if not args.machine:
            print(f"ERROR: {message}", file=sys.stderr)
            return 130 if interrupted else 2
        status, code = "failed", "execution_error"
        if isinstance(exc, PreconditionError):
            status, code = "blocked", "precondition_failed"
        elif interrupted:
            status, code = "cancelled", "cancelled"
        elif isinstance(exc, ConfigError):
            code = "validation_error"
        _emit_machine(args, status=status, error={"code": code, "message": message}, config=config)
        return EXIT_CODES[code]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
