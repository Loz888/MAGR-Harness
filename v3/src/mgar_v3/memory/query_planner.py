"""Bound retrieval parameters without deriving authority from free text."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from mgar_v3.domain import DomainError
from mgar_v3.settings import Settings

KINDS = ("episodic", "semantic", "procedural")
INTENTS = (
    (
        "incident",
        ("episodic", "procedural"),
        r"失败|故障|事故|报错|异常|回归|排查|\b(fail(?:ed|ure)?|error|incident|crash|troubleshoot\w*)\b",
    ),
    (
        "continuation", ("episodic",),
        r"继续|续办|接着|恢复上次|\b(resume|continue|pick up where)\b",
    ),
    (
        "procedure", ("procedural", "episodic"),
        r"步骤|流程|如何|怎么|操作|执行|\b(how to|steps?|procedure|runbook|execute)\b",
    ),
    (
        "fact", ("semantic",),
        r"事实|架构|定义|是什么|版本号|\b(what is|architecture|fact|version of|definition)\b",
    ),
)


@dataclass(frozen=True)
class QueryPlan:
    query: str
    intent: str
    preferred_kind: str | None
    kinds: list[str]
    top_k: int
    candidate_k: int
    context_tokens: int
    query_shortened: bool

    def trace(self) -> dict[str, Any]:
        value = asdict(self)
        value.pop("query")
        return value


def plan_query(
    settings: Settings,
    objective: str,
    *,
    top_k: int | None,
    candidate_k: int | None = None,
    kinds: Sequence[str] | None = None,
    context_tokens: int | None = None,
    structured: bool = False,
) -> QueryPlan:
    full = objective.strip()
    if not structured and not full:
        raise DomainError("MEMORY_QUERY_INVALID", "Query must contain text", 422)
    query = full if len(full) <= 2000 else full[:1500] + " " + full[-499:]
    intent = "general"
    inferred: tuple[str, ...] = KINDS
    for label, kinds_for_intent, expression in INTENTS:
        if re.search(expression, query, re.I):
            intent, inferred = label, kinds_for_intent
            break
    # Explicit host parameters win. Simple facts need a smaller context than
    # an incident investigation or an ordered method.
    default_top, default_cap, default_tokens = {
        "fact": (4, 32, 1024),
        "procedure": (6, 48, 1536),
    }.get(intent, (8, 64, 2048))
    top_k = default_top if top_k is None else top_k
    cap = (
        max(top_k, min(settings.memory_candidate_k, default_cap))
        if candidate_k is None
        else candidate_k
    )
    budget = (
        min(settings.memory_context_tokens, default_tokens)
        if context_tokens is None
        else context_tokens
    )
    if not 1 <= top_k <= 32 or not top_k <= cap <= 512 or not 0 <= budget <= 16384:
        raise DomainError("MEMORY_QUERY_BUDGET_INVALID", "Query budgets exceed their bounds", 422)
    permitted = list(dict.fromkeys(kinds if kinds is not None else inferred))
    if not permitted or any(k not in KINDS for k in permitted):
        raise DomainError("MEMORY_KIND_INVALID", "Unsupported engineering memory kind", 422)
    preferred = None if intent == "general" else inferred[0]
    return QueryPlan(query, intent, preferred, permitted, top_k, cap, budget, query != full)
