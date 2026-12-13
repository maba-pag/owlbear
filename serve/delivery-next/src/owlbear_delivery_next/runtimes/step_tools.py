"""A step session's Delivery tools: the handlers the SDK calls and the tools it is given (D4 §3.2).

``sdk_adapter._Step`` inherits ``StepTools`` and keeps the session lifecycle. A result tool ends the step through its
``Gate``; a helper answers off the loop and the turn goes on. The submit handler runs in a worker thread so lints
never hold the loop and a cancelled handler still keeps the answer.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from copilot import Tool, ToolInvocation, ToolResult

from owlbear_delivery_next.change_contracts import tool_schema, tools
from owlbear_delivery_next.runtimes.results import ENDED, Gate

if TYPE_CHECKING:
    from owlbear_delivery_next.runtimes import tool_workers
    from owlbear_delivery_next.runtimes.sdk_adapter import Session


class StepTools:
    """The tool handlers of one step session; the session gives its settings, gate and workers."""

    cfg: Session
    gate: Gate
    workers: tool_workers.Workers

    def _handle(self, spec: tools.Spec, inv: ToolInvocation) -> ToolResult:
        text, ok = self.gate.call(spec, inv.arguments)
        kind = "success" if ok else "rejected" if text == ENDED else "failure"
        return ToolResult(text_result_for_llm=text, result_type=kind)

    async def _helped(self, spec: tools.Spec, inv: ToolInvocation) -> ToolResult:  # off the loop: deadlines hold
        text = (await self.workers.call(lambda: self.gate.call(spec, inv.arguments)))[0]
        # The runtime turns a result above about 20 KB into a note naming a file; the decisions reach the model whole.
        return ToolResult(text_result_for_llm=text, skip_large_output_processing=spec.name == tools.LOOKUP)

    async def _submitted(self, spec: tools.Spec, inv: ToolInvocation) -> ToolResult:  # lints off the loop (TD-87)
        return await self.workers.call(lambda: self._handle(spec, inv))

    def tools(self) -> list[Tool]:
        """The step's Delivery tools for the SDK, each bound to its spec and handler."""
        helped = {spec for spec, _ in self.cfg.helpers}  # these answer, and the turn goes on; so does a first look
        made = partial(Tool, skip_permission=True)
        handlers = {
            s: self._helped if s in helped else self._submitted if s is self.cfg.submit else self._handle
            for s in self.gate.specs
        }
        return [
            made(s.name, s.description, partial(handlers[s], s), tool_schema.schema(s),
                 is_terminal=s not in helped and s is not self.cfg.first_look)
            for s in self.gate.specs
        ]  # fmt: skip
