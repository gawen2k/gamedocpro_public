"""Stored summary scope and dependency sidecar contracts (generation was removed by ADR 0111)."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from gdp.summary_contracts import SummaryMetadata, SummaryScope


@pytest.mark.parametrize("value", [{"scope": "module"}, {"scope": "module", "module": "../private"},
    {"scope": "project", "module": "combat"}, {"scope": "project", "path": "summaries/other.md"}])
def test_summary_scope_cannot_choose_paths_or_invent_implicit_modules(value):
    with pytest.raises(ValidationError): SummaryScope.model_validate(value)


def test_empty_summary_metadata_requires_a_real_inventory():
    with pytest.raises(ValidationError):
        SummaryMetadata(scope="project", coverage="complete", dependencies=[])
    metadata = SummaryMetadata(scope="project", coverage="complete", dependencies=[], inventory_digest="a" * 64,
                               markdown_digest="b" * 64)
    assert not metadata.dependencies
    with pytest.raises(ValidationError):
        SummaryMetadata(scope="module", module="../private", coverage="complete", dependencies=[],
                        inventory_digest="a" * 64)
