"""Compare a frozen synthetic generation against current splitting and locked tokenization."""

import argparse
import hashlib
import json
import subprocess
from collections import defaultdict
from pathlib import Path

from build import environment
from corpus import dump

from mgar_v3.memory.hybrid import CONFIG_HASH, IndexService, _chunks
from mgar_v3.rag.bge import LOCK, BGEClient

# Only the isolated, locked inference interpreter imports the tokenizer.
TOKEN_COUNTS = """
import json,sys
from importlib.metadata import version
from tokenizers import Tokenizer
tokenizer=Tokenizer.from_file(sys.argv[1])
tokenizer.no_truncation()
tokenizer.no_padding()
texts=json.load(sys.stdin)
counts=[]
for i in range(0,len(texts),128):
    encoded = tokenizer.encode_batch(texts[i:i+128],add_special_tokens=True)
    counts.extend(len(t.ids) for t in encoded)
json.dump({"version":version("tokenizers"),"counts":counts},sys.stdout)
"""


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def compare(directory, output):
    settings = environment(directory)
    service = IndexService(settings)
    client = BGEClient(settings)
    generation = json.loads((directory / "generation.json").read_text())["generation"]
    freeze = json.loads((directory / "freeze.json").read_text())
    source_bytes = (directory / "corpus.json").read_bytes()
    if hashlib.sha256(source_bytes).hexdigest() != freeze["corpus.json"]:
        raise ValueError("Frozen source hash changed")
    documents = json.loads(source_bytes)
    with service.connect() as conn:
        gen = conn.execute(
            "SELECT signature,config_hash,manifest_hash FROM knowledge.memory_index_generations "
            "WHERE generation_id=%s",
            (generation,),
        ).fetchone()
        rows = conn.execute(
            "SELECT memory_id,ordinal,start_char,body,content_hash,token_count,projection_hash "
            "FROM knowledge.memory_search_chunks JOIN knowledge.memory_search_documents "
            "USING(generation_id,memory_id) WHERE generation_id=%s ORDER BY memory_id,ordinal",
            (generation,),
        ).fetchall()
    actual = defaultdict(list)
    for row in rows:
        actual[str(row["memory_id"])].append(row)
    tokenizer = client.model / "tokenizer.json"
    lock = json.loads(LOCK.read_bytes())
    token_sha = hashlib.sha256(tokenizer.read_bytes()).hexdigest()
    if token_sha != lock["files"]["tokenizer.json"] or gen["signature"] != client.signature:
        raise ValueError("Tokenizer or embedding signature changed")
    texts = []
    wanted = {}
    for doc in documents:
        # Reconstruct the exact benchmark writer's semantic fields from the frozen
        # source packet, and read the original CAS document by its independent hash.
        key = doc["id"]
        original = service.cas.read(sha(doc["body"])).decode()
        projection = "\n".join(
            [
                f"{doc['subject']}:{doc['serial']}",
                doc["subject"][:199],
                "describes",
                doc["object"],
                original,
            ]
        )
        slices = _chunks(projection, True)
        wanted[key] = (sha(projection), slices, len(texts))
        texts.extend(text for _, text in slices)
    result = subprocess.run(
        [client.python, "-c", TOKEN_COUNTS, tokenizer],
        input=json.dumps(texts, ensure_ascii=False),
        text=True,
        check=True,
        capture_output=True,
    )
    measured = json.loads(result.stdout)
    if measured["version"] != lock["versions"]["tokenizers"]:
        raise ValueError("Unexpected tokenizer runtime version")
    counts = measured["counts"]
    if len(counts) != len(texts):
        raise ValueError("Token count cardinality changed")
    differences = []
    for key, (projection_hash, slices, index) in wanted.items():
        got = actual.get(key, [])
        if len(got) != len(slices):
            differences.append({"memory_id": key, "reason": "CHUNK_SET_DIFFERS"})
            continue
        for ordinal, ((offset, text), row) in enumerate(zip(slices, got, strict=True)):
            t = counts[index + ordinal]
            # On a >1024 input the new algorithm recursively splits it. Detect that
            # branch explicitly: the archived single chunk cannot prove equality.
            if not (
                0 < t <= 1024
                and (offset, sha(text), text, t, projection_hash, ordinal)
                == (
                    row["start_char"],
                    row["content_hash"],
                    row["body"],
                    row["token_count"],
                    row["projection_hash"],
                    row["ordinal"],
                )
            ):
                differences.append(
                    {"memory_id": key, "ordinal": ordinal, "reason": "CHUNK_DIFFERS"}
                )
                break
    extras = set(actual) - set(wanted)
    report = dict(
        generation=generation,
        embedding_signature=gen["signature"],
        archived_config_hash=gen["config_hash"],
        current_config_hash=CONFIG_HASH,
        manifest_hash=gen["manifest_hash"],
        corpus_sha256=freeze["corpus.json"],
        tokenizer_sha256=token_sha,
        tokenizer_version=measured["version"],
        real_token_peak=max(counts),
        frozen_documents=len(documents),
        stored_chunks=len(rows),
        current_slices=len(texts),
        matching_documents=len(documents) - len(differences),
        differing_documents=len(differences),
        unexpected_database_documents=len(extras),
        differences=differences,
        extra_ids=sorted(extras),
    )
    dump(output, report)
    return not differences and not extras


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    if args.output.exists():
        p.error("Use a fresh evidence file")
    raise SystemExit(0 if compare(args.directory.resolve(), args.output) else 2)
