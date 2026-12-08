"""Independent synthetic business receipts, human-authored lookup questions and frozen qrels."""

import hashlib
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

# Each row supplies an observation and two independently phrased information needs.
# Qrels point to this case ID and revision, never to text inferred from retrieval.
TOPICS = Path(__file__).with_name("topics.psv").read_text().strip()

NO_ANSWER = [
    "What is the safe working depth of the passenger submarine?",
    "怎样预约月球天文台的望远镜？",
    "Identify the insurance carrier for the Antarctic field station.",
    "印章雕刻竞赛在什么城市举办？",
    "What decoder is installed in the satellite transponder?",
    "榴莲果园今年总共采收多少斤？",
    "What is the registration number of the polar research aircraft?",
    "挂毯织机采购合同是哪位会计签署的？",
    "Which conductor premiered the coastal symphony?",
    "在石窟壁画修复中采用了哪种胶黏剂？",
    "Which chess grandmaster sponsors the invitational match?",
    "古籍修复用纸在什么月份采购？",
    "Where did the lunar rover test battery originate?",
    "玻璃工坊出售哪一种吹管？",
    "Which volcanic core sample is radioactive?",
    "岩盐矿的入场票价是多少？",
]

COMMIT_A = "1" * 40
COMMIT_B = "2" * 40


def uid(key):
    return str(uuid5(NAMESPACE_URL, "magr-mi2-experiment-retrieval-20261208:" + key))


def samples():
    docs = []
    cases = []
    entries = sorted(
        (line.split("|") for line in TOPICS.splitlines()),
        key=lambda x: hashlib.sha256(x[0].encode()).digest(),
    )
    for i, (topic, body, en, zh) in enumerate(entries):
        symbol = "OBS_" + topic.replace("-", "_").upper()
        original = dict(
            id=uid(topic),
            subject=symbol,
            body=body,
            actor="mi2eval",
            project="mi2bench",
            repo="eval/memory",
            commit=COMMIT_A if i % 4 == 0 else None,
        )
        docs.append(original)
        for lang, query in [("en", en), ("zh", zh), ("symbol", f"Look up {symbol}")]:
            cases.append(
                dict(
                    id=f"{topic}-{lang}",
                    family=topic,
                    query=query,
                    split="dev" if i % 4 in (0, 1) else "holdout",
                    lang=lang,
                    qrels=[original["id"]],
                    commit=original["commit"],
                    scope=None,
                    mode="fixture",
                    no_answer=False,
                )
            )
        # Exact lexical decoys with other authoritative scopes.
        decoy = {**original, "id": uid(topic + "-other")}
        if i % 4 == 0:
            decoy["commit"] = COMMIT_B
        elif i % 4 == 1:
            decoy["actor"] = "other-eval-actor"
        elif i % 4 == 2:
            decoy["repo"] = "eval/other"
        else:
            decoy["project"] = "other-project"
        docs.append(decoy)
    for i, q in enumerate(NO_ANSWER):
        cases.append(
            dict(
                id=f"empty-{i}",
                family=f"empty-{i}",
                query=q,
                split="dev" if i % 4 in (0, 1) else "holdout",
                lang="zh" if i % 2 else "en",
                qrels=[],
                scope=None,
                commit=None,
                mode="fixture",
                no_answer=True,
            )
        )
    return docs, cases
