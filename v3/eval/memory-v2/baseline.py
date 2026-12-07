"""Run inside the pinned audit revision, using its original default analysis retriever."""

import json
import sys
from pathlib import Path

from mgar_v3.memory.retrieval import MemoryRetriever
from mgar_v3.settings import Settings

out = Path(sys.argv[1])
assert (
    Path(sys.modules[MemoryRetriever.__module__].__file__).resolve().is_relative_to(out / "audit")
)
service = MemoryRetriever(Settings())
with (out / "baseline-ranks.jsonl").open("x", buffering=1) as file:
    for q in json.loads((out / "queries.json").read_text()):
        result = service.search_memory(q["query"], top_k=20, **q["scope"])
        print(
            json.dumps(
                {
                    "id": q["id"],
                    "mode": result.retrieval_mode,
                    "ranks": [str(hit.memory_id) for hit in result.hits],
                }
            ),
            file=file,
        )
