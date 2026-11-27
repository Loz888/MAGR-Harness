import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import tuple_row

from mgar_v3.settings import ROOT, Settings

# Installed code checks its own release, even if the local checkout has since been updated.
_PACKAGE = Path(__file__).resolve().parents[1]
MIGRATION_DIRECTORY = (
    ROOT / "migrations" if _PACKAGE.parent.name == "src" else _PACKAGE / "_release/migrations"
)


def migration_manifest(directory: Path) -> dict[str, str]:
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.glob("*.sql"))
    }


def check_migrations(conn: psycopg.Connection[Any], required: Mapping[str, str]) -> dict[str, Any]:
    if not required:
        return {"code": "MIGRATIONS_MISSING"}
    with conn.cursor(row_factory=tuple_row) as cur:
        table = cur.execute("SELECT to_regclass('app.schema_migrations')").fetchone()
        if not table or not table[0]:
            return {"code": "SCHEMA_NOT_INITIALIZED"}
        applied: dict[str, str] = dict(
            cur.execute("SELECT name,sha256 FROM app.schema_migrations").fetchall()
        )
    changed = sorted(name for name in applied.keys() & required.keys()
                     if applied[name] != required[name])
    if changed:
        return {"code": "SCHEMA_CHECKSUM_MISMATCH", "files": changed}
    unknown = sorted(applied.keys() - required.keys())
    if unknown:
        return {"code": "SCHEMA_NEWER_THAN_RELEASE", "files": unknown}
    pending = sorted(required.keys() - applied.keys())
    if pending:
        return {"code": "SCHEMA_UPGRADE_REQUIRED", "files": pending}
    return {"code": "OK", "applied": len(applied), "latest": max(applied)}


def migrate(dsn: str, directory: Path = MIGRATION_DIRECTORY) -> list[str]:
    applied = []
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("SELECT pg_advisory_lock(31010001)")
        connection.execute("CREATE SCHEMA IF NOT EXISTS app")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS app.schema_migrations "
            "(name text PRIMARY KEY, sha256 text NOT NULL, "
            "applied_at timestamptz NOT NULL DEFAULT now())"
        )
        for path in sorted(directory.glob("*.sql")):
            content = path.read_bytes()
            checksum = hashlib.sha256(content).hexdigest()
            existing = connection.execute(
                "SELECT sha256 FROM app.schema_migrations WHERE name=%s", (path.name,)
            ).fetchone()
            if existing:
                if existing[0] != checksum:
                    raise RuntimeError(f"Published migration changed: {path.name}")
                continue
            with connection.transaction():
                connection.execute(content.decode(), prepare=False)
                connection.execute(
                    "INSERT INTO app.schema_migrations(name,sha256) VALUES (%s,%s)",
                    (path.name, checksum),
                )
            applied.append(path.name)
    return applied


if __name__ == "__main__":
    print({"applied": migrate(Settings().database_url.get_secret_value())})
