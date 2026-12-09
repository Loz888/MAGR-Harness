"""Keep the frozen operator contract, verification registry and release identity auditable."""

import hashlib
import json

from mgar_v3.settings import ROOT, Settings
from mgar_v3.store.migrate import migration_manifest


def test_taskbook_registry_and_release_model():
    contract = ROOT.parent / "docs/memory-intelligence-v2/IMPLEMENTATION_TASKBOOK.md"
    if not contract.is_file():
        contract = ROOT / "docs/memory-intelligence-v2/IMPLEMENTATION_TASKBOOK.md"
    assert hashlib.sha256(contract.read_bytes()).hexdigest() == (
        "ae8906984478b828ddd21889febf70fe65a52137cb1bb3e1df65331ccf14d416"
    )
    registry = json.loads((ROOT / "config/verification.json").read_bytes())
    for card in range(14):
        spec = registry[f"MI2-{card:02}"]
        assert spec["tests"] and all((ROOT / node).is_file() for node in spec["tests"])
    assert set(registry["MI2"]["tests"]) == {
        target for i in range(14) for target in registry[f"MI2-{i:02}"]["tests"]
    }
    migrations = migration_manifest(ROOT / "migrations")
    ids = [key.split("_")[0] for key in migrations if key >= "0064_"]
    assert len(ids) == len(set(ids))
    lock = json.loads((ROOT / "config/bge-runtime/model-lock.json").read_bytes())
    assert lock["model_id"] == "BAAI/bge-m3" and lock["dimension"] == 1024
    assert all(len(sha) == 64 for sha in lock["files"].values())
    assert Settings.model_fields["min_independent_successes"].default == 3
    assert Settings.model_fields["min_verified_reuse_successes"].default == 2


def test_failed_migration_leaves_no_schema_or_ledger_fragment(settings, tmp_path):
    import psycopg
    import pytest

    from mgar_v3.store.migrate import migrate

    directory = tmp_path / "fault-migration"
    directory.mkdir()
    migration = directory / "mi2_test_transaction_probe.sql"
    migration.write_text("CREATE TABLE knowledge.mi2_transaction_probe (id bigint); SELECT 1 / 0;")
    dsn = settings.database_url.get_secret_value()
    with pytest.raises(psycopg.errors.DivisionByZero):
        migrate(dsn, directory)
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT to_regclass('knowledge.mi2_transaction_probe')").fetchone() == (
            None,
        )
        assert not conn.execute(
            "SELECT 1 FROM app.schema_migrations WHERE name=%s",
            (migration.name,),
        ).fetchone()
