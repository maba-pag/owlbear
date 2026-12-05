"""Case references admitted for code reviews and plan challenges."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import tools

if TYPE_CHECKING:
    from collections.abc import Mapping

GUIDANCE = "quote a stated case from a labelled source, name a changed check, or submit the concern as a note"


def _error(case: tools.Case | None, sources: Mapping[str, str]) -> str:
    if case is None:
        return "case"
    if isinstance(case, tools.ChangedCheck):
        return "" if case.check.strip() else "case.check"
    if case.source not in sources:
        return "case.source"
    quote = " ".join(case.quote.split())
    return "" if quote and quote in " ".join(sources[case.source].split()) else "case.quote"


def errors(args: tools.Args, sources: Mapping[str, str]) -> list[str]:
    """Check the reference, not whether it proves what the role says."""
    if isinstance(args, tools.CasePremise) and args.stage != "setup":
        return [f"{field}: {GUIDANCE}"] if (field := _error(args.case, sources)) else []
    if isinstance(args, tools.CaseReviewResult):
        return [
            f"findings[{i}].{field}: {GUIDANCE}"
            for i, finding in enumerate(args.findings)
            if (field := _error(finding.case, sources))
        ]
    return []
