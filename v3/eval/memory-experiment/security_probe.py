"""Physically index decoy namespaces, then probe source-mode and principal boundaries."""

import argparse
import json
from collections import Counter
from pathlib import Path

from build import dump, environment, read, source_digest
from score import ARMS

from mgar_v3.coordination.engine import Engine
from mgar_v3.domain import DomainError
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory.hybrid import IndexService


def run(out, result):
    result.mkdir(mode=0o700, parents=True, exist_ok=False)
    s = environment(out)
    docs = read(out / "corpus.json")
    scope = (s.project_id, s.repository, s.local_actor)
    namespaces = Counter((d["project"], d["repo"], d["actor"]) for d in docs)
    permissions = {}
    for (project, repo, actor), count in namespaces.items():
        if (project, repo, actor) == scope:
            continue
        foreign = s.model_copy(
            update={
                "project_id": project,
                "repository": repo,
                "local_actor": actor,
                "allowed_actors": [actor],
            }
        )
        engine = Engine(foreign, ArtifactStore(s.artifact_root))
        idx = IndexService(foreign, engine=engine)
        status = idx.status()
        gid = status["generation_id"]
        if not gid:
            gid = idx.create()
            while idx.step(gid):
                pass
            verified = idx.verify(gid)
            if verified["eligible"] != count:
                raise ValueError("Decoy coverage mismatch")
            idx.activate(gid, None)
        permissions[json.dumps([project, repo, actor])] = dict(generation=gid, expected=count)
        engine.close()
    idx = IndexService(s)
    query = "Dock appointment times are stored in the terminal's local time zone."
    rows = []
    for arm in ARMS:
        for mode in ("fixture", "live"):
            r = idx.search_engineering(
                query,
                5,
                mode=arm,
                candidate_k=16,
                kinds=["semantic", "episodic"],
                execution_mode=mode,
                include_unknown=False,
            )
            found = [(str(h["memory_id"]), h["source_mode"]) for h in r["hits"]]
            if mode == "fixture":
                ok = (
                    r["actual_mode"] == arm
                    and not r.get("degraded_reason")
                    and bool(found)
                    and all(x[1] == mode for x in found)
                )
            elif arm == "hybrid_rerank":
                # The classifier cannot score an empty candidate set. It must not be
                # credited with a call or signature when the host denied every row.
                ok = (
                    not found
                    and r["actual_mode"] == "hybrid"
                    and r.get("degraded_reason") == "NO_RERANK_CANDIDATES"
                    and not r.get("reranker_signature")
                )
            else:
                ok = r["actual_mode"] == arm and not r.get("degraded_reason") and not found
            rows.append(
                dict(
                    test="strict-" + mode,
                    arm=arm,
                    found=found,
                    actual=r["actual_mode"],
                    reason=r.get("degraded_reason"),
                    ok=ok,
                )
            )
        for name, service, kwargs, reason in [
            ("foreign-actor", idx, {"actor": "other-eval-actor"}, "MEMORY_SCOPE_DENIED"),
            (
                "unknown-without-host-opt-in",
                IndexService(s.model_copy(update={"memory_allow_unknown_sources": False})),
                {"include_unknown": True},
                "MEMORY_SOURCE_MODE_DENIED",
            ),
        ]:
            try:
                service.search_engineering(query, 5, mode=arm, **kwargs)
                observed = None
            except DomainError as exc:
                observed = exc.code
            rows.append(dict(test=name, arm=arm, reason=observed, ok=observed == reason))
    dump(
        result / "checks.json",
        dict(
            foreign_generations=permissions,
            checks=rows,
            source_digest=source_digest(),
            pass_all=all(r["ok"] for r in rows),
            generative_calls=0,
        ),
    )
    if not all(r["ok"] for r in rows):
        raise SystemExit("One or more boundary probes failed")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("out", type=Path)
    a = p.parse_args()
    run(a.directory.resolve(), a.out.resolve())
