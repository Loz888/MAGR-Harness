"""Offline navigation and coding cases. None of these modules is packaged in the service."""

import hashlib
import json
from pathlib import Path

ARMS = ("none", "summary", "original_magr", "v2")
BASELINE = "6a6b19664596a1ed212ea2d51f8205dabfe5a442"
KINDS = ("inspect", "bugfix", "feature", "refactor")
TOPICS = {
    "dev": (
        "invoice kettle canyon metric tally cotton compass relay amber picnic "
        "coral cedar cargo signal mint frost silver quill pollen fern"
    ).split(),
    "holdout": (
        "orbit linen acorn matrix comet birch violin atlas cobalt elm "
        "saffron lunar clover trail pepper delta mango timber otter sable"
    ).split(),
}
OPS = {"sum": "+", "difference": "-", "product": "*", "maximum": "max", "minimum": "min"}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def cases():
    result = []
    for split, topics in TOPICS.items():
        for i, topic in enumerate(topics):
            kind = KINDS[i % len(KINDS)]
            op = tuple(OPS)[(i // len(KINDS) + int(split == "holdout")) % len(OPS)]
            path = "unit_" + digest(("component:" + topic).encode())[:9] + ".py"
            detail = {
                "inspect": "Inspect the implementation and identify its return expression.",
                "bugfix": "Correct the calculation so it returns the " + op + " of the two inputs.",
                "feature": "Implement the empty function to return the "
                + op
                + " of the two inputs.",
                "refactor": "Inline the temporary result without changing behavior.",
            }[kind]
            result.append(
                dict(
                    id=topic,
                    split=split,
                    kind=kind,
                    op=op,
                    path=path,
                    goal=f"Component {topic}. {detail}",
                )
            )
    return result


def expression(op):
    symbol = OPS[op]
    return f"{symbol}(a, b)" if symbol in {"min", "max"} else f"a {symbol} b"


def example_result(op, first, second):
    return {
        "sum": first + second,
        "difference": first - second,
        "product": first * second,
        "minimum": min(first, second),
        "maximum": max(first, second),
    }[op]


def prepare_project(root: Path, population):
    root.mkdir(parents=True)
    catalog = []
    for case in population:
        name, path, op = case["id"], case["path"], case["op"]
        catalog.append(f"Component {name} is maintained in {path}.")
        expr = expression(op)
        start = {
            "inspect": f"return {expr}",
            "refactor": f"result = {expr}\n    return result",
            "feature": "return None",
            "bugfix": "return 973",
        }[case["kind"]]
        (root / path).write_text(f"def calculate(a, b):\n    {start}\n")
        (root / f"test_{name}.py").write_text(
            f"import unittest\nfrom {path[:-3]} import calculate\n\n"
            f"class Check(unittest.TestCase):\n    def test_public_example(self):\n"
            f"        self.assertEqual(calculate(7, 3), {example_result(op, 7, 3)})\n"
        )
        if not (root / "docs").exists():
            (root / "docs").mkdir()
        (root / "docs" / (name + ".md")).write_text(catalog[-1] + "\n")
    (root / "CATALOG.md").write_text("\n".join(catalog) + "\n")
    return catalog


def frozen():
    return {
        "baseline": BASELINE,
        "arms": ARMS,
        "cases": cases(),
        "repetitions": 1,
        "corpus": "40 historical component-to-file navigation notes only",
        "general_controls": ["source citation: release notes", "source citation: operating hours"],
        "model": "deterministic-navigation-and-arithmetic-v1",
        "memory_token_cap": 512,
        "generation": "fixture only, no remote provider",
        "order_seed": 909,
        "readout": "paired by case; dev and holdout reported separately; provider tokens null",
    }


if __name__ == "__main__":
    value = frozen()
    Path(__file__).with_name("freeze.json").write_text(json.dumps(value, indent=2) + "\n")
