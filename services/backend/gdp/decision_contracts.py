"""Shared explicit-decision input, receipt and error shapes.

Imports, history reverts and sheet schema reviews use these after a reviewed preview.
They were split from the removed tag proposal contracts (ADR 0111)."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from gdp.contracts import Digest, Id, StrictModel, require_prefix

ProposalStatus = Literal["ready", "no_change", "applied", "discarded", "conflicted"]


class ProposalDecisionInput(StrictModel):
    request_id: Id
    expected_preview_digest: Digest

    @model_validator(mode="after")
    def identity(self) -> Self:
        require_prefix(self.request_id, "req")
        return self


class ProposalReceipt(StrictModel):
    operation_id: Id
    generation: Annotated[int, Field(ge=0)]
    saved: Literal[True] = True
    committed: bool
    synced: Literal[False] = False
    commit_oid: Annotated[str, Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")] | None = None

    @model_validator(mode="after")
    def actual_commit(self) -> Self:
        require_prefix(self.operation_id, "op")
        if self.committed != (self.commit_oid is not None):
            raise ValueError("committed proposal receipts require an actual Git object ID")
        return self


class ProposalError(StrictModel):
    code: str
    message: str


DECISION_SCHEMAS = {
    "proposal-decision": ProposalDecisionInput,
}
