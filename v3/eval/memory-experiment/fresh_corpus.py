"""Regenerate frozen source bytes from the public audit commit without any saved database."""

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

PUBLIC_SHA256 = "801f7b01b0e97e216a895ba835ea94975786e32a33e4898613098d4810a750e0"


def create(output):
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "eval/memory-v2"))
    from corpus import BASE, dump, freeze

    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    archive = subprocess.check_output(
        ["git", "-C", str(root.parent), "archive", BASE, "v3/src", "v3/config"]
    )
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        with tarfile.open(fileobj=io.BytesIO(archive)) as reader:
            reader.extractall(temporary, filter="data")
        documents, _ = freeze(Path(temporary) / "v3", 10000)
    path = output / "corpus.json"
    dump(path, documents)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != PUBLIC_SHA256:
        raise ValueError("Regenerated public corpus differs from the sealed input")
    (output / "freeze.json").write_text(json.dumps({"corpus.json": digest}) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    create(parser.parse_args().out.resolve())
