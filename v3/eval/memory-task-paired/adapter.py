"""A network-free policy. Reads only the public request, model messages and tool returns."""

import re

from mgar_v3.harness.service import DeterministicCodingModel, _strip_read_trailer


class FixtureModel(DeterministicCodingModel):
    def __init__(self, task):
        super().__init__(
            task_kind=task.task_kind,
            target_path="",
            old_text="",
            new_text="",
            test_argv=tuple(task.test_command.split()),
        )
        self.goal = task.objective
        self.topic = re.fullmatch(r"Component ([a-z]+)\. .+", self.goal)[1]
        self.reference = re.compile(
            r"Component " + self.topic + r" is maintained in (unit_[a-f0-9]+\.py)\."
        )
        self.calls = []
        self.used_path = None
        self.used_ref = None

    def complete(self, request, cancellation):
        cancellation.ensure_active()
        tools = [m for m in request.messages if m.role == "tool"]
        refs = [
            m
            for m in request.messages
            if m.role == "user"
            and (
                m.name == "magr_memory_references"
                or m.content.startswith("Historical project references\n")
            )
        ]
        self.calls.append(
            {
                "references": len(refs),
                "reference_bytes": sum(len(m.content.encode()) for m in refs),
                "messages": len(request.messages),
            }
        )
        if not self.target_path:
            for message in refs:
                if found := self.reference.search(message.content):
                    self.target_path = self.used_path = found[1]
                    self.used_ref = message.name or "historical-reference"
                    break
        if not self.target_path:
            if not tools:
                return self._tool(request, "read_file", {"path": "CATALOG.md"})
            self.target_path = self.reference.search(tools[-1].content)[1]
            return self._tool(request, "read_file", {"path": self.target_path})
        if not tools:
            return self._tool(request, "read_file", {"path": self.target_path})
        if any(m.name == "apply_edits" for m in tools):
            if not any(m.name == "run_tests" for m in tools):
                return self._tool(request, "run_tests", {"command_id": "tests"})
            return self._text(f"Updated {self.target_path} and ran its configured suite.")
        data = _strip_read_trailer(tools[-1].content)
        if self.task_kind == "inspect":
            expr = re.search(r"^    return (.+)$", data, re.M)[1]
            return self._text(f"Inspected {self.target_path}. Return expression: {expr}")
        if self.task_kind == "refactor":
            self.old_text = data
            expr = re.search(r"^    result = (.+)$", data, re.M)[1]
        else:
            self.old_text = data
            expr = {
                "sum": "a + b",
                "difference": "a - b",
                "product": "a * b",
                "maximum": "max(a, b)",
                "minimum": "min(a, b)",
            }[re.search(r"the (\w+) of the two inputs", self.goal)[1]]
        self.new_text = "def calculate(a, b):\n    return " + expr + "\n"
        return super().complete(request, cancellation)
