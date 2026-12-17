"""Structured outputs the coding agent may return (HLD §6.2). Anything else is rejected (M1)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Treatment = Literal["expense", "prepaid", "fixed_asset"]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["history", "master", "po", "policy", "baseline"]
    ref: str
    why: str


class LineCoding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_no: int
    ledger_id: str | None = None          # None = this line is the subject of the question
    cost_center: str | None = None
    treatment: Treatment = "expense"
    confidence: float = Field(ge=0, le=1)
    evidence: list[Evidence] = Field(default_factory=list)
    reasoning: str = ""
    options: list[str] = Field(default_factory=list)   # for asked lines: the accounts finance should choose between


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    options: list[str]
    lines: list[int]
    blocking_reason: str                   # policy:capex_threshold | ambiguous_precedent | no_precedent | ...


class CodingDecision(BaseModel):
    """The payload of a coding decision, whether proposed by the agent or edited by a person."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["propose", "escalate", "edit", "answer"]
    lines: list[LineCoding]
    question: Question | None = None
    model_id: str | None = None
    agent_run_id: int | None = None
