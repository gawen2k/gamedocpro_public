"""The single gd-media asset token edit shared by review contract and logic."""
from __future__ import annotations

import json

from gdp.codec import media_attribute_spans
from gdp.history_contracts import DocumentHistoryBlock


def replaced_reference(block: DocumentHistoryBlock, asset_id: str) -> bytes:
    raw = block.source.encode('utf-8')
    end = block.body_start - block.start
    span = media_attribute_spans(raw[:end]).get("asset")
    if block.kind != 'gd-media' or span is None:
        raise ValueError('one fixed gd-media asset token is required')
    start, stop = span
    return raw[:start] + ('asset=' + json.dumps(asset_id)).encode('utf-8') + raw[stop:]
