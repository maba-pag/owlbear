"""Case references admitted for code reviews and plan challenges."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import tools

if TYPE_CHECKING:
    from collections.abc import Mapping

CHECK = "check"
FORM = (
    "give `SOURCE ID: exact quote` from a labelled source in your message, or `check: NAME` for a deleted, skipped "
    "or weakened check; hand in any other concern as a note"
)


def _error(case: str, sources: Mapping[str, str]) -> str:
    source, _, said = case.partition(":")
    source, quote = source.strip(), " ".join(said.split()).strip("\"'`")
    if not quote:
        return FORM
    if source == CHECK:
        return ""
    if source not in sources:
        return f"`{source}` is no labelled source in your message - {FORM}"
    if quote not in " ".join(sources[source].split()):
        return f"`{source}` does not contain that quote - copy its words exactly, or {FORM}"
    return ""


def errors(args: tools.Args, sources: Mapping[str, str]) -> list[str]:
    """Check that each reference exists, not whether it proves what the role says."""
    if isinstance(args, tools.CasePremise) and args.stage != "setup":
        return [f"case: {error}"] if (error := _error(args.case, sources)) else []
    if isinstance(args, tools.CaseReviewResult):
        found = ((i, _error(f.case, sources)) for i, f in enumerate(args.findings, 1))
        return [f"findings[{i}].case: {error}" for i, error in found if error]
    return []
