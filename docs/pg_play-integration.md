# pg_play integration contract

This document is for orchestrator authors. The normal `pg-stand` lifecycle and
observation commands remain the supported human interface.

`pg_stand` supports the hidden `pg_play/component/v1` machine transport:

```bash
pg-stand --machine --request-id stand-001 --component-capabilities
pg-stand --machine --request-id stand-002 --config stand.yaml validate
pg-stand --machine --request-id stand-003 --config stand.yaml plan
```

## Transport and response format

`--json` selects command-specific JSON output for the standalone CLI. `--machine` wraps
the result in a versioned envelope and maps outcomes to the machine exit codes below.
Use `--machine` for orchestration; do not treat standalone `--json` as the same protocol.
Global options precede the subcommand. `--request-id` is echoed unchanged and is `null`
when omitted; it is a correlation identifier, not an idempotency key.

For example, a successful `--machine --request-id discovery-001 list` with no active
leases returns the following envelope and exits with code 0:

```json
{
  "contract_version": "pg_play/component/v1",
  "component": "pg_stand",
  "component_version": "0.4.0",
  "command": "list",
  "request_id": "discovery-001",
  "status": "succeeded",
  "result": {"stands": []},
  "artifacts": [],
  "warnings": [],
  "error": null
}
```

The component version reflects the installed package. `result` is command-specific;
non-JSON command output is represented as `{"stdout": "..."}`. When configuration loading
succeeds, `artifacts` includes a `StandConfiguration` descriptor with `schema_version`,
normalized configuration `hash`, and absolute source `path`. This descriptor does not
mean that a snapshot file was written. `warnings` is an array, currently normally empty.

A rejected `--machine --request-id unsupported-001 psql` returns this envelope and exits
with code 4, before loading configuration or connecting to Docker:

```json
{
  "contract_version": "pg_play/component/v1",
  "component": "pg_stand",
  "component_version": "0.4.0",
  "command": "psql",
  "request_id": "unsupported-001",
  "status": "failed",
  "result": null,
  "artifacts": [],
  "warnings": [],
  "error": {
    "code": "unsupported",
    "message": "streaming or interactive command unavailable in machine mode"
  }
}
```

The CLI serializes one structured command result into one JSON envelope. The `sql` result
keeps text in `stdout`, even for numbers or JSON literals. Finite event queries return an
array. Consumers should impose a process timeout and inspect both the exit code and
`status`. A failed health check or blocked plan can have `error: null`, with details in
`result`. Argument errors return a validation envelope when `--machine` is present.
Invalid UTF-8, malformed YAML, non-string mapping keys and invalid or out-of-range time
filters return `validation_error` (exit 2). YAML syntax diagnostics omit source excerpts.
A forced termination may produce no envelope. Treat that as a transport failure.

## Exit codes

Capabilities advertise these names. Current behavior has the following qualifications:

| Code | Contract name | Current behavior |
|---|---|---|
| 0 | `success` | Command completed successfully; inspect the result, including the action proposed by `plan` |
| 2 | `validation_error` | Argument and configuration validation errors, also used for unavailable health results |
| 3 | `precondition_failed` | A blocked plan, a blocked dry run or a `PreconditionError`, including a stale supplied plan hash or a held project operation lock |
| 4 | `unsupported` | A command explicitly rejected by the machine wrapper |
| 5 | `partial` | Standalone exit code 1 is mapped to this code, including degraded health, an incompatible dry-run mode or `active` finding no lease |
| 6 | `execution_error` | Handled runtime, I/O and Docker errors |
| 7 | `cancelled` | A caught keyboard interrupt |
| 8 | `ownership_error` | Advertised category; ownership failures currently use the general error handling rather than a dedicated code 8 |

Do not infer successful mutation from process completion alone. A rejected or interrupted
lifecycle command may have created some resources; inspect the stand before retrying.
See [recovery](recovery.md) for partial startup and ownership conflicts.

## Capabilities and reviewed plans

The capability document uses `pg_play/capabilities/v1`. Every command declares
the common boolean fields `mutates_target`, `machine_output`, and
`accepts_plan_hash`. The public `capabilities` subcommand remains available.
The `machine_interface` object records the canonical hidden option names. Use the
advertised `commands` as the orchestrator's allowlist; other CLI commands that happen to
pass the wrapper are not automatically part of that advertised command set.

To plan a generated `pg_configurator` candidate without rewriting the stand
source, save a JSON parameter mapping and pass it through standard input. Reuse the same
mapping for planning and application:

```bash
printf '%s\n' '{"work_mem":"16MB"}' > candidate-parameters.json
pg-stand --machine --request-id stand-004 \
  --config stand.yaml --parameters-json=- plan \
  < candidate-parameters.json > reviewed-plan.json
```

Topology, TLS, fixed CSV logging, authentication, replication, and diagnostic
preload parameters listed by the public `MANAGED_POSTGRES_PARAMETERS` constant
remain owned by `pg_stand`. An orchestrator must keep those candidate values in
its plan for provenance and pass only the remaining parameter mapping here.

The plan returns its normalized `plan_hash` and a `required_action` of `none`,
`up`, `reload`, `restart`, or `blocked`. Check the process exit code, envelope status, and
proposed action in `reviewed-plan.json` before applying. For a reviewed restart:

```bash
pg_stand_plan_hash=$(jq -er '.result.plan_hash' reviewed-plan.json)
pg-stand --machine --request-id stand-005 \
  --config stand.yaml --parameters-json=- \
  apply --restart --plan-hash "$pg_stand_plan_hash" < candidate-parameters.json
```

Use `--reload` when that is the reviewed action. The manager recomputes the plan under
the project operation lock and refuses blocked or incompatible plans even without a hash.
Orchestrators should always pass the reviewed hash. The CLI keeps it optional. A supplied
hash must match the current project, desired settings, applied state and reviewed action.
To choose a restart for a reloadable change, review `apply --dry-run --restart` and use
that result's hash. Only `apply` accepts `--plan-hash`. A stopped stand with matching
settings requires `up`. The `none` action requires an active, healthy stand. The optional
`resource_drift` list names discrepancies observed in Docker. A storage path mismatch
blocks reuse. Recompute the plan after recovering a failed state write.

For custom pg_maker images, regenerate the runtime plan and rebuild with a pg_play
bootstrap supporting `POSTGRES_PASSWORD_FILE`. The bootstrap must read this file before
`initdb` on fresh storage. The database password is subsequently set over a local socket.

## Streaming and secret handling

Machine mode rejects `psql`, `ssh`, `watch`, `replication watch`, followed log and event
streams, and `dsn --show-password` before accessing the target. For repeated sampling,
use bounded `replication status` calls with an orchestrator timeout.

The CLI masks known managed passwords and common password assignments and connection
strings in command results and diagnostics. The capability `managed_passwords_redacted`
describes this scope. `machine_output_redacts_secrets` is false because arbitrary SQL,
logs and free-form values may contain other secrets. Use opaque request identifiers,
restrict input and protect captured artifacts.

## Independent stand projects

Since version 0.3, pg-stand advertises `stand_isolation` in capabilities. `--project DIR` selects
the same project boundary as running the component with that working directory,
so existing pg_play manifests need no command-line migration. Each directory has
one active lease; independent directories may remain active simultaneously.
Container/network names and host ports must still be unique or disjoint.

The read-only machine commands `list` and `active` expose stand discovery.
`list` returns `{"stands": [...]}`; `active` retains the existing single-stand
result and rejects an ambiguous selection. Use `--project DIR` or
`active --name NAME` to select one stand. Plans include `instance_id` in their
hash, so supplying a reviewed hash rejects a plan from a different project directory.

For standalone migration publishers, use `spec.postgres.logical_decoding` on a
single-node profile. `wal_level` remains a managed parameter and must not be sent
in `--parameters-json`. `spec.docker.external_networks` optionally connects nodes
to existing caller-owned networks, providing a route between migration endpoints.
See [multiple stands](multiple-stands.md) for connection and cleanup semantics.
