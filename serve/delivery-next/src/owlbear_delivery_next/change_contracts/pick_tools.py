"""Tools for picker judgements and for reading decisions in force."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from owlbear_delivery_next.change_contracts import tools

REMINDER = "Your turn ended without a result. Call submit_result once, as the Finish section of your message says."


class ClarificationResult(tools.Args):
    """``submit_result`` for the check of an owner's clarification against the approved brief (TD-461)."""

    changes_brief: bool = Field(
        description="True when following the clarification changes the approved brief: its outcome, scope, "
        "criteria or non-goals",
        examples=[False],
    )
    why: str = Field(
        min_length=1, max_length=600, description="One or two sentences: the part of the brief it keeps or changes",
        examples=["It only names the wording criterion AC-1 already asks for."],
    )  # fmt: skip


CLARIFY = tools.Spec("submit_result", "Submit your verdict on the clarification once.", ClarificationResult, "result")


class OptionJudgment(tools.Args):
    """Whether one exact option is carried by the engine action it names."""

    index: int = Field(ge=0, le=4, description="The option's zero-based index", examples=[0])
    executable: bool = Field(description="The engine can carry out the whole visible promise", examples=[True])
    why: str = tools.bounded(600, "Why the promise is executable or which part is not", "It only pauses the Change.")
    check_related: bool = Field(
        description="The recommendation addresses a check problem or claims a check benefit", examples=[False]
    )
    recommends: bool = Field(
        description="The label or effect presents this option as a recommendation", examples=[False]
    )


class QuestionJudgment(tools.Args):
    """A complete pre-publication judgment: the question's subject and words, and every option (#1062, #1064)."""

    subject: Literal["product", "reserved", "internal"] = Field(
        description="product: it changes what the owner gets (scope, look, behaviour, risk); reserved: a decision "
        "reserves it for him (lint, format, CI or hook configuration, security, project setup); internal: anything "
        "else, such as a tool, test run or check Delivery must get working",
        examples=["product"],
    )
    plain: bool = Field(
        description="The question and each effect say in plain words what the owner gets or allows; a reserved "
        "proposal may name its exact file or setting after that, but no logs, test or function names or output",
        examples=[True],
    )
    follows: str = Field(
        default="",
        max_length=10,
        description="The id of an answered question whose problem this one asks about again; empty for none",
        examples=["q4"],
    )
    decides: str = Field(
        default="",  # a judgment kept before this field loads
        # no max_length: a longer one is not refused, the question then leads with its choices (worker_questions)
        description="What the owner decides, in one plain sentence of at most 200 characters; it leads the question "
        "where the question's own decision is too long to",
        examples=["Should the colour filter list only colours in stock?"],
    )
    why: str = tools.bounded(
        600,
        "The reservation it falls under, what is not plain, and for follows why that answer did not resolve it",
        "It asks to exclude one vendored file from the large-file hook, a hook configuration change.",
    )
    options: list[OptionJudgment] = tools.bounded(
        5,
        "One verdict for every option, by its zero-based index",
        [{"index": 0, "executable": True, "why": "It pauses.", "check_related": False, "recommends": False}],
        least=2,
    )


ADMIT = tools.Spec(
    "submit_result",
    "Submit the question's subject and words verdict and every option's verdict once.",
    QuestionJudgment,
    "result",
)


class LookupArgs(tools.Args):
    """Read decisions in force without arguments."""


LOOKUP = tools.Spec(
    tools.LOOKUP,
    "Read every decision in force for this Change, each whole. Your turn goes on. A reply with `failed` means "
    "the decisions could not be read: report it in your result, never take it for no decision applying.",
    LookupArgs,
    "result",
)
