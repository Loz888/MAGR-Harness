"""Export bounded fixture request measurements from an explicitly identified paired run."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from mgar_v3.settings import Settings


def document_hash(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()


def receipts(conn, manifest, *, after=None):
    # A repository string alone cannot distinguish concurrent fixture databases.
    snapshot = conn.execute(
        "SELECT namespace,signature FROM knowledge.memory_index_generations "
        "WHERE generation_id=%s AND state='active'",
        (manifest["generation"],),
    ).fetchone()
    expected = manifest["index_manifest"]["namespace"]
    if (
        expected[0] != "engineering"
        or expected[2] != "local/navigation-fixture"
        or not snapshot
        or snapshot["namespace"] != expected
        or snapshot["signature"] != manifest["encoder_signature"]
    ):
        raise ValueError("Wrong fixture database or generation")
    operations = conn.execute(
        "SELECT o.run_id,o.reservation_id,o.operation_id,o.execution_epoch,o.kind,o.state,"
        "o.budget_kind,o.actual_units,o.request_hash,coalesce("
        "to_jsonb(o)->>'dispatched_request_hash',o.request_hash) "
        "dispatched_hash,o.result_hash,o.created_at,o.updated_at,o.model_call_id,o.intent,"
        "u.status call_status,u.settled_micros,(SELECT count(*) FROM "
        "knowledge.memory_usage_events me WHERE me.call_id=u.call_id "
        "AND me.run_id=o.run_id AND me.stage='context_injected') AS logged_v2_injections "
        "FROM app.harness_operations o JOIN "
        "app.harness_tasks t USING(run_id) JOIN app.runs r USING(run_id) LEFT JOIN "
        "app.usage_calls u ON (u.call_id,u.run_id)=(o.model_call_id,o.run_id) "
        "WHERE t.repository=%s AND t.actor=%s AND r.execution_mode='fixture' AND "
        "o.budget_kind IN ('model','tool') AND o.state='known' "
        "AND (o.updated_at>=%s::timestamptz - interval '2 seconds' OR %s::timestamptz IS NULL) "
        "ORDER BY o.updated_at,o.reservation_id",
        (expected[2], expected[3], after, after),
    ).fetchall()
    for op in operations:
        intent = op.pop("intent")
        op["intent_sha256"] = document_hash(intent)
        op["goal_sha256"] = (
            document_hash(intent.get("task", {}).get("objective"))
            if (op["kind"] == "model")
            else None
        )
        if op["kind"] == "model":
            messages = intent["messages"]
            ref = [
                m
                for m in messages
                if m["role"] == "user"
                and (
                    m["name"] == "magr_memory_references"
                    or m["content"].startswith("Historical project references\n")
                )
            ]
            op.update(
                model_id=intent["model_id"],
                request_message_count=len(messages),
                message_content_bytes=sum(len(m["content"].encode()) for m in messages),
                reference_messages=len(ref),
                reference_bytes=sum(len(m["content"].encode()) for m in ref),
                reference_digest=document_hash(ref) if ref else None,
                input_tokens=None,
                output_tokens=None,
                provider_cache_tokens=None,
            )
        else:
            op.update(
                tool=intent.get("name", op["kind"]),
                arguments_sha256=document_hash(intent.get("arguments", intent)),
            )
    return operations


def save(path, rows):
    with path.open("w") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def observe(directory, database):
    if not re.fullmatch(r"mgar_v3_test_[0-9a-f]{32}", database):
        raise ValueError("Expected an isolated pytest database name")
    manifest = json.loads((directory / "manifest.json").read_text())
    if (
        manifest["fixture_model"] != "deterministic-navigation-and-arithmetic-v1"
        or manifest["external_cost_usd"] != 0
    ):
        raise ValueError("Expected the paired fixture manifest")
    dsn = make_conninfo(
        Settings().database_url.get_secret_value(),
        dbname=database,
        options="-c default_transaction_read_only=on",
        connect_timeout=3,
    )
    after = None
    rows = {}
    output = directory / "operation-budget-receipts.jsonl"
    while True:
        try:
            with psycopg.connect(dsn, row_factory=dict_row) as conn:
                batch = receipts(conn, manifest, after=after)
        except psycopg.OperationalError:
            if not (directory / "completion.json").exists():
                raise
            break
        if batch:
            after = batch[-1]["updated_at"]
            rows.update({r["reservation_id"]: r for r in batch})
            temp = directory / "operation-budget-receipts.tmp"
            save(temp, rows.values())
            temp.replace(output)
        if (directory / "completion.json").exists():
            break
        time.sleep(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("pytest_database")
    args = parser.parse_args()
    observe(args.directory, args.pytest_database)
