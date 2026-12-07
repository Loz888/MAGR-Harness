"""Keep the frozen operator contract, verification registry and release identity auditable."""

import hashlib
import json

from mgar_v3.settings import ROOT, Settings
from mgar_v3.store.migrate import migration_manifest


def test_taskbook_registry_and_release_model():
    contract = ROOT / "docs/memory-intelligence-v2/TASKBOOK.md"
    assert hashlib.sha256(contract.read_bytes()).hexdigest() == (
        "c613941408da6fd902ff78602f188999d3035220a1f91ccc7ab98eec9e76bb82"
    )
    registry = json.loads((ROOT / "config/verification.json").read_bytes())
    for card in range(14):
        spec = registry[f"MI2-{card:02}"]
        assert spec["tests"] and all((ROOT / node).is_file() for node in spec["tests"])
    migrations = migration_manifest(ROOT / "migrations")
    ids = [key.split("_")[0] for key in migrations if key >= "0064_"]
    assert len(ids) == len(set(ids))
    lock = json.loads((ROOT / "config/bge-runtime/model-lock.json").read_bytes())
    assert lock["model_id"] == "BAAI/bge-m3" and lock["dimension"] == 1024
    assert all(len(sha) == 64 for sha in lock["files"].values())
    assert Settings.model_fields["min_independent_successes"].default == 3
    assert Settings.model_fields["min_verified_reuse_successes"].default == 2
