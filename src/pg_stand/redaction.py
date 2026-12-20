"""Protect managed credentials in diagnostics and command results."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pg_stand.credentials import credential_paths
from pg_stand.database_credentials import read_database_credentials
from pg_stand.errors import PgStandError

_PASSWORD = re.compile(
    r"""(?i)(\b(?:pgpassword|password)\s*(?:=|:)\s*|\bpassword\s+(?=['"]))"""
    r"""(?:'(?:''|[^'])*'|"(?:""|[^"])*"|[^\s,;]+)"""
)
_URI = re.compile(r"(?i)(postgres(?:ql)?://[^/\s:@]+:)[^@\s]*@")


class Redactor:
    def __init__(self, project: Path | None = None):
        self.secrets: set[str] = set()
        if project is not None:
            try:
                accounts = read_database_credentials(credential_paths(project).database)
            except (PgStandError, OSError, UnicodeError):
                return
            for value in (
                accounts.superuser_password,
                accounts.replication_password,
                *(a.password for a in accounts.applications),
            ):
                self.secrets.update((value, quote(value, safe="")))

    def text(self, value: str) -> str:
        for secret in self.secrets:
            value = value.replace(secret, "<redacted>")
        value = _URI.sub(r"\1<redacted>@", value)
        return _PASSWORD.sub(r"\1<redacted>", value)

    def result(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                k: (
                    "<redacted>"
                    if str(k).lower() in {"password", "pgpassword"} and v is not None
                    else self.result(v)
                )
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.result(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        return value
