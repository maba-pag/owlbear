"""The check finder's result: one root check, or the reason it found none."""

from pydantic import Field, field_validator
from pydantic_core import PydanticCustomError

from owlbear_delivery_next.change_contracts import check_hint, tools

SIMPLE = "simple_command"
REASON = "reason"


class CheckProposal(tools.Args):
    """One simple check command and the check finder's evidence."""

    check: str = Field(
        description="One simple command that runs the project's tests from the repository root and takes test paths "
        "as further arguments; empty when there is nothing one command could run."
    )
    reason: str = Field(description="What you found and tried: why this command, or why there is nothing to run.")

    @field_validator("check")
    @classmethod
    def _simple(cls, value: str) -> str:
        if value and not check_hint.WORDS.fullmatch(value):
            msg = "not one simple command - give one program with its arguments, without shell operators, so that "
            raise PydanticCustomError(SIMPLE, msg + "Delivery can append the tests a task touches")
        return value

    @field_validator("reason", mode="before")
    @classmethod
    def _explained(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            msg = "say why this command, or why there is nothing to run"
            raise PydanticCustomError(REASON, msg)
        return value.strip()


SUBMIT = tools.Spec("submit_result", "Submit one root check command and your reason.", CheckProposal, "result")
