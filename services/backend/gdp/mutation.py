"""One validation and publication path for direct and proposed project changes.

The engine operates on originals, captures exact file bytes, and delegates only
durability and Git queuing to WorkspaceStorage. No provider executes this code.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from gdp.codec import Block, media_attribute_spans, media_layout_valid, parse_document, replace_block
from gdp.contracts import (
    MEDIA_SECTION_TEXT_FIELDS,
    Asset,
    BlockInput,
    ChangeSet,
    Column,
    DocumentMetadata,
    ReadSetEntry,
    SheetRow,
    SheetSchema,
    View,
    canonical_json,
    json_digest,
    new_id,
    row_shard,
    validate_cell,
    validate_row,
)
from gdp.document_names import document_path
from gdp.project_config import ProjectError, safe_path
from gdp.resource_index import ResourceIndex
from gdp.sheet_codec import file_digest, load_json, pretty_json, serialize_rows
from gdp.storage import FileSnapshot, WorkspaceStorage

_MAX_BYTES = 16 * 1024 * 1024
_MAX_ITEMS = 10000
_ID_KINDS = {"doc", "blk", "sheet", "col", "row", "asset", "view", "settings"}
_TRANSITIONS = {
    # ADR 0114: idea/draft may be confirmed directly; approved still leaves only through review.
    "idea": {"draft", "review", "approved", "archived"},
    "draft": {"idea", "review", "approved", "archived"},
    "review": {"draft", "approved", "archived"},
    "approved": {"review", "archived"},
    "archived": {"review"},
}
_PROTECTED_SETTINGS = {
    "auth",
    "authentication",
    "authorization",
    "credentials",
    "password",
    "secret",
    "token",
    "security",
    "permissions",
    "cli",
    "command",
    "shell",
    "executable",
    "provider",
    "api_key",
    "remote",
    "git",
    "billing",
    "account",
    "storage",
    "path",
    "agents",
    "network",
    "host",
    "port",
    "endpoint",
    "url",
}


def _fail(code: str, message: str, status: int = 422, details: dict[str, object] | None = None) -> None:
    raise ProjectError(code, message, status, details=details)


def _status(previous: str, current: str) -> None:
    if previous != current and current not in _TRANSITIONS.get(previous, set()):
        _fail("status_transition", f"허용되지 않는 상태 전이입니다: {previous} → {current}", 409)


def _check_digest(actual: str, expected: str) -> None:
    if actual != expected:
        _fail(
            "stale_digest", "읽은 원본이 변경되었습니다. 최신 내용을 읽고 다시 시도해 주세요.", 412
        )


def _module(module: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", module):
        _fail("invalid_module", "모듈 이름은 안전한 단일 경로 요소여야 합니다.")
    return module


def _metadata_bytes(source: bytes, updates: dict[str, Any]) -> bytes:
    """Replace individual YAML value spans, retaining all other source bytes."""
    document = parse_document(source, allow_tables=True)
    if document.diagnostics:
        _fail("readonly_document", "진단이 있는 문서는 원문을 확인하기 전 변경할 수 없습니다.", 409)
    changed = {key: value for key, value in updates.items() if document.metadata.get(key) != value}
    if not changed:
        return source
    text = source.decode("utf-8")
    lines = text.splitlines(keepends=True)
    close = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    prefix = len(lines[0])
    front = "".join(lines[1:close])
    root = yaml.compose(front, Loader=yaml.SafeLoader)
    if not isinstance(root, yaml.MappingNode):
        _fail("invalid_metadata", "문서 메타데이터를 읽을 수 없습니다.")
    edits: list[tuple[int, int, str]] = []
    assert isinstance(root, yaml.MappingNode)
    for key, value in root.value:
        if key.value in changed:
            if (key.value == "tags" and isinstance(value, yaml.SequenceNode)
                    and isinstance(changed[key.value], list) and isinstance(document.metadata.get("tags"), list)
                    and len(changed[key.value]) == len(document.metadata["tags"]) + 1
                    and changed[key.value][:-1] == document.metadata["tags"]):
                if any(other is value and name.value != key.value for name, other in root.value):
                    _fail("metadata_preservation", "공유 YAML alias의 태그는 별도 원문 검토 없이 추가할 수 없습니다.", 409)
                if (len({id(item) for item in value.value}) != len(value.value)
                        or any(item.start_mark.index < value.start_mark.index for item in value.value)):
                    _fail("metadata_preservation", "공유 YAML alias의 태그 항목은 별도 원문 검토 없이 추가할 수 없습니다.", 409)
                addition = json.dumps(changed[key.value][-1], ensure_ascii=False)
                if value.flow_style:
                    closing = value.end_mark.index - 1
                    if front[closing] != "]":
                        _fail("metadata_preservation", "원문 태그 형식을 보존할 수 없습니다.", 409)
                    tail = front[value.value[-1].end_mark.index:closing] if value.value else ""
                    # Existing trailing commas and comments retain their bytes.
                    tail_code = "".join(line.split("#", 1)[0] for line in tail.splitlines())
                    addition = ((" " if "," in tail_code else ", ") if value.value else "") + addition
                    edits.append((prefix + closing, prefix + closing, addition))
                else:
                    if not value.value or not isinstance(value.value[-1], yaml.ScalarNode):
                        _fail("metadata_preservation", "원문 태그 형식을 보존할 수 없습니다.", 409)
                    last = value.value[-1].end_mark
                    if last.column == 0 and last.index and front[last.index - 1] == "\n":
                        ending = last.index
                    else:
                        ending = front.find("\n", last.index)
                        if ending < 0:
                            _fail("metadata_preservation", "원문 태그 줄바꿈을 보존할 수 없습니다.", 409)
                        ending += 1
                    newline = "\r\n" if ending >= 2 and front[ending - 2:ending] == "\r\n" else "\n"
                    addition = " " * value.start_mark.column + "- " + addition + newline
                    edits.append((prefix + ending, prefix + ending, addition))
                continue
            rendered = yaml.safe_dump(
                changed[key.value], allow_unicode=True, default_flow_style=True, width=100000
            ).strip()
            rendered = rendered.removesuffix("\n...")
            # YAML permits an unindented block sequence after ``tags:\n``;
            # replacing it with a flow sequence needs indentation instead.
            # The existing key, comments and intervening newline stay intact.
            if (
                value.start_mark.line > key.end_mark.line
                and value.start_mark.column <= key.start_mark.column
            ):
                indentation = " " * (key.start_mark.column + 2 - value.start_mark.column)
                rendered = indentation + rendered.replace("\n", "\n" + indentation)
            # A block collection's span includes its terminal newline.
            old = front[value.start_mark.index : value.end_mark.index]
            if old.endswith("\n"):
                rendered += "\r\n" if old.endswith("\r\n") else "\n"
            edits.append((prefix + value.start_mark.index, prefix + value.end_mark.index, rendered))
    if len(edits) != len(changed):
        _fail("invalid_metadata", "변경할 메타데이터 키가 원본에 없습니다.")
    for start, end, rendered in sorted(edits, reverse=True):
        text = text[:start] + rendered + text[end:]
    result = text.encode("utf-8")
    parsed = parse_document(result, allow_tables=True)
    if parsed.diagnostics or any(
        parsed.metadata.get(key) != value for key, value in changed.items()
    ) or any(parsed.metadata.get(key) != value for key, value in document.metadata.items() if key not in changed):
        _fail("invalid_metadata", "메타데이터 변경이 원본 구조를 손상시킵니다.")
    return result


def _block_bytes(block: BlockInput, newline: bytes = b"\n") -> bytes:
    allowed = {"gd-block": {"mode"}, "gd-media": {"asset", "align", "width", *MEDIA_SECTION_TEXT_FIELDS}, "gd-sheet": {"sheet", "view"}}
    if (
        set(block.attrs) - allowed[block.kind]
        or (block.kind == "gd-block" and "mode" in block.attrs and block.attrs["mode"] != "loose")
        or (block.kind == "gd-media" and not media_layout_valid(block.attrs))
    ):
        _fail("block_attributes", "지원하지 않는 블록 속성입니다.")
    attributes = "".join(
        f" {key}={json.dumps(value, ensure_ascii=False)}"
        for key, value in sorted(block.attrs.items())
    )
    body = block.body.encode("utf-8")
    if block.kind == "gd-media" and any(re.match(rb"^\s*:::", line) for line in body.splitlines()):
        _fail("invalid_block", "미디어 사용 맥락에 블록 구분자를 넣을 수 없습니다.")
    if body and not body.endswith(b"\n"):
        body += newline
    return (
        f":::{block.kind}{{#{block.id}{attributes}}}".encode() + newline + body + b":::" + newline
    )


def _media_layout_opening(opening: bytes, changes: dict[str, str | None]) -> bytes:
    """Replace, add or remove layout tokens; every other opener byte stays as it was."""
    for key, value in changes.items():
        span = media_attribute_spans(opening).get(key)
        if span is not None:
            start, end = span
            if value is None:
                opening = opening[:start].rstrip(b" \t") + opening[end:]
            else:
                rendered = f"{key}={json.dumps(value, ensure_ascii=False)}".encode()
                opening = opening[:start] + rendered + opening[end:]
        elif value is not None:
            close = opening.rfind(b"}")
            opening = opening[:close] + f" {key}={json.dumps(value, ensure_ascii=False)}".encode() + opening[close:]
    return opening


class _Plan:
    def __init__(self, index: ResourceIndex, change_set: ChangeSet, issued: set[str]) -> None:
        self.index = index
        self.change_set = change_set
        self.issued = issued
        self.files: dict[str, bytes | None] = {}
        self.docs = {key: value.source for key, value in index.documents.items()}
        self.schemas = {key: value.raw for key, value in index.schemas.items()}
        self.rows = dict(index.row_data)
        self.copied_rows: set[str] = set()
        self.raw = {
            key: value.raw
            for key, value in index.resources.items()
            if value.kind not in {"doc", "sheet", "row", "col"}
        }
        self.paths = {key: value.path for key, value in index.resources.items()}
        self.kinds = {key: value.kind for key, value in index.resources.items()}
        self.ids = set(index.resources) | set(index.blocks)
        self.created: set[str] = set()
        self.affected: set[str] = set()
        self.touched: set[tuple[str, ...]] = set()
        self.dependencies: set[tuple[str, str, str | None]] = set()
        self.required_files: set[str] = set()
        self.warnings: list[str] = []
        # Only the upload-completion entry point can populate this set. Public
        # ChangeSets cannot declare assets or bypass attachment verification.
        self.uploaded_assets: set[str] = set()
        # Documents and assets this plan removes (ADR 0120). Only the shared deletion entry
        # (``document_edit_mutation``) populates it; public ChangeSets have no delete operation.
        self.deleted: set[str] = set()
        # Assets restored from HEAD (ADR 0120 되살리기). Only ``resource_restore`` populates it and
        # verifies the content file against HEAD itself; the index does not list them yet.
        self.restored: set[str] = set()

    def delete_resource(self, resource_id: str, kind: str) -> None:
        """Mark an existing document or asset for removal when the plan runs (ADR 0120).

        The source file (and an asset's content file when no remaining asset shares it) is
        removed after every other operation; references are judged by the caller."""
        if kind not in {"doc", "asset"} or resource_id not in self.index.resources:
            _fail("resource_missing", f"자료를 찾을 수 없습니다: {resource_id}", 404)
        self._target(resource_id, kind)
        self.deleted.add(resource_id)
        self.affected.add(resource_id)

    def _blob_path(self, raw: dict[str, Any]) -> str:
        blob = raw["blob"]
        return f"assets/blobs/{blob['sha256'][:2]}/{blob['sha256']}.{blob['extension']}"

    def _emit_deletions(self) -> None:
        for resource_id in sorted(self.deleted):
            path = self.index.resources[resource_id].path
            self.files[path] = None
            self.required_files.add(path)
        assets = {resource_id for resource_id in self.deleted if self.kinds.get(resource_id) == "asset"}
        if not assets:
            return
        kept = {self._blob_path(raw) for resource_id, raw in self.raw.items()
                if self.kinds.get(resource_id) == "asset" and resource_id not in self.deleted
                and isinstance(raw.get("blob"), dict)}
        for resource_id in sorted(assets):
            raw = self.raw[resource_id]
            if not isinstance(raw.get("blob"), dict):
                continue
            path = self._blob_path(raw)
            # A content file shared by another remaining asset stays; a missing one is not touched.
            if path in kept or path in self.files or self.index.file_digest(path) is None:
                continue
            self.files[path] = None
            self.required_files.add(path)

    def _new(self, resource_id: str, kind: str) -> None:
        if not resource_id.startswith(kind + "_"):
            _fail("target_type", f"{kind} 종류의 ID가 필요합니다.")
        if resource_id in self.ids:
            _fail("duplicate_id", "새 자료 ID가 이미 사용 중이거나 작업에 중복되어 있습니다.", 409)
        if resource_id not in self.issued:
            _fail("unissued_id", "새 자료에는 앱이 발급한 ID 또는 tmp:<label>을 사용해 주세요.")
        self.ids.add(resource_id)
        self.created.add(resource_id)
        self.kinds[resource_id] = kind

    def _target(self, resource_id: str, kind: str | None = None) -> None:
        actual = self.kinds.get(resource_id)
        if actual is None:
            _fail("resource_missing", f"자료를 찾을 수 없습니다: {resource_id}", 404)
        if kind is not None and actual != kind:
            _fail("target_type", "변경 대상의 자료 종류가 올바르지 않습니다.")
        if resource_id in self.index.resources:
            self.required_files.add(self.index.resources[resource_id].path)

    def _once(self, *target: str) -> None:
        if target in self.touched:
            _fail("duplicate_target", "같은 변경 대상이 한 작업에 중복되어 있습니다.", 409)
        self.touched.add(target)

    def _resource_digest(self, resource_id: str) -> str:
        if resource_id in self.index.resources:
            self.required_files.add(self.index.resources[resource_id].path)
            return self.index.get(resource_id).digest
        if resource_id in self.docs:
            result = file_digest(self.docs[resource_id])
            assert result is not None
            return result
        if resource_id in self.schemas:
            return json_digest(self.schemas[resource_id])
        if resource_id in self.raw:
            result = file_digest(pretty_json(self.raw[resource_id]))
            assert result is not None
            return result
        _fail("resource_missing", "기대 버전을 검사할 원본이 없습니다.", 404)
        raise AssertionError

    def _schema(self, sheet_id: str, expected: str | None = None) -> SheetSchema:
        self._target(sheet_id, "sheet")
        if expected is not None:
            _check_digest(self._resource_digest(sheet_id), expected)
        original = self.index.schemas.get(sheet_id)
        if original and self.schemas[sheet_id] is original.raw:
            return original.schema
        return SheetSchema.model_validate(self.schemas[sheet_id])

    def _row(self, sheet_id: str, row_id: str, expected: str | None = None) -> dict[str, Any]:
        row = self.rows[sheet_id].get(row_id)
        if row is None:
            _fail("target_missing", "시트에서 지정한 행을 찾을 수 없습니다.", 404)
        if row_id in self.index.resources:
            self.required_files.add(self.index.resources[row_id].path)
        if expected is not None:
            original = self.index.rows.get(sheet_id, {}).get(row_id)
            _check_digest(original.digest if original else json_digest(row), expected)
        if sheet_id not in self.copied_rows:
            self.rows[sheet_id] = dict(self.rows[sheet_id])
            self.copied_rows.add(sheet_id)
        original_record = self.index.rows.get(sheet_id, {}).get(row_id)
        if original_record is not None and row is original_record.raw:
            row = copy.deepcopy(row)
            self.rows[sheet_id][row_id] = row
        return row

    def _document(self, resource_id: str) -> Any:
        self._target(resource_id, "doc")
        document = parse_document(self.docs[resource_id], allow_tables=True)
        if document.diagnostics:
            _fail("readonly_document", "문서 진단을 확인하기 전에는 변경할 수 없습니다.", 409)
        return document

    def _block(self, resource_id: str, block_id: str, *, editable: bool = True) -> Block:
        matches = [block for block in self._document(resource_id).blocks if block.id == block_id]
        if len(matches) != 1:
            _fail("target_missing", "문서에서 지정한 블록을 찾을 수 없습니다.", 404)
        block = matches[0]
        if editable and not block.editable:
            _fail("readonly_block", "지원하지 않는 원문 블록은 읽기 전용입니다.", 409)
        return block

    def _block_digest(self, resource_id: str, block_id: str) -> str:
        if block_id in self.index.blocks and self.index.blocks[block_id][0] == resource_id:
            return self.index.block(resource_id, block_id).digest
        return self._block(resource_id, block_id, editable=False).digest

    def _check_read(self, entry: ReadSetEntry) -> None:
        resource = self.index.get(entry.resource_id)
        self.required_files.add(resource.path)
        if entry.kind == "query":
            _fail(
                "query_context_required",
                "조회 기준 digest는 검증된 query AST와 함께 다시 계획해야 합니다.",
                409,
            )
        if entry.kind == "schema" and resource.kind != "sheet":
            _fail("target_type", "schema digest는 시트에만 사용할 수 있습니다.")
        if entry.kind == "resource" and (entry.block_id or entry.row_id or entry.column_id):
            _fail("target_type", "상세 대상에는 block 또는 row digest 종류를 지정해 주세요.")
        if entry.kind == "block":
            if resource.kind != "doc" or entry.row_id or entry.column_id:
                _fail("target_type", "block digest 대상이 올바르지 않습니다.")
            assert entry.block_id is not None
            actual = self.index.block(entry.resource_id, entry.block_id).digest
            self.dependencies.add((entry.resource_id, "block", entry.block_id))
        elif entry.kind == "row":
            if resource.kind != "sheet" or entry.block_id:
                _fail("target_type", "row digest 대상이 올바르지 않습니다.")
            assert entry.row_id is not None
            row = self.index.rows[entry.resource_id].get(entry.row_id)
            if row is None:
                _fail("target_missing", "읽은 행이 현재 시트에 없습니다.", 404)
            if (
                entry.column_id
                and entry.column_id not in self.schemas[entry.resource_id]["columns"]
            ):
                if entry.column_id not in {
                    col["id"] for col in self.schemas[entry.resource_id]["columns"]
                }:
                    _fail("target_type", "읽은 열이 현재 시트에 없습니다.")
            actual = row.digest
            self.required_files.add(self.index.resources[entry.row_id].path)
            self.dependencies.add((entry.resource_id, "row", entry.row_id))
        else:
            if entry.block_id or entry.row_id or entry.column_id:
                _fail("target_type", "자료/schema digest에 상세 대상이 지정되어 있습니다.")
            actual = resource.digest
            self.dependencies.add((entry.resource_id, "resource", None))
        _check_digest(actual, entry.digest)

    def _require_read(
        self, resource_id: str, kind: str = "resource", target: str | None = None
    ) -> None:
        if resource_id in self.created:
            return
        covered = (resource_id, kind, target) in self.dependencies
        if kind == "block":
            covered = covered or (resource_id, "resource", None) in self.dependencies
        if not covered:
            _fail("missing_read_set", "이 작업에는 변경 대상의 최신 read_set이 필요합니다.")

    def run(self) -> dict[str, bytes | None]:
        seen_reads: set[tuple[str, str, str | None, str | None, str | None]] = set()
        for entry in self.change_set.read_set:
            key = entry.resource_id, entry.kind, entry.block_id, entry.row_id, entry.column_id
            if key in seen_reads:
                _fail("duplicate_read_set", "같은 read_set 대상이 중복되어 있습니다.")
            seen_reads.add(key)
            self._check_read(entry)
        item_count = 0
        for operation in self.change_set.operations:
            raw = operation.model_dump(mode="json", by_alias=True, exclude_unset=True)
            item_count += max(1, len(raw.get("cells", raw.get("rows", raw.get("blocks", [])))))
            if item_count > _MAX_ITEMS:
                _fail("operation_size", "한 작업의 변경 항목은 10,000개 이하여야 합니다.", 413)
            handler = getattr(self, "_" + operation.op)
            handler(raw)
        self._validate_final()
        for resource_id, source in self.docs.items():
            if source != self.index.files.get(self.paths[resource_id]):
                self.files[self.paths[resource_id]] = source
        for sheet_id, raw in self.schemas.items():
            previous = self.index.schemas.get(sheet_id)
            if previous is None or raw != previous.raw:
                self.files[self.paths[sheet_id]] = pretty_json(raw)
            if sheet_id not in self.copied_rows and sheet_id in self.index.schemas:
                continue
            original = self.index.rows.get(sheet_id, {})
            touched_shards = {
                row_shard(row_id)
                for row_id, row in self.rows[sheet_id].items()
                if row_id not in original or row != original[row_id].raw
            }
            touched_shards |= {
                row_shard(row_id) for row_id in original if row_id not in self.rows[sheet_id]
            }
            for shard in touched_shards:
                path = f"sheets/{sheet_id}/rows/{shard}.jsonl"
                self.files[path] = serialize_rows(
                    {
                        row_id: row
                        for row_id, row in self.rows[sheet_id].items()
                        if row_shard(row_id) == shard
                    }
                )
        for resource_id, raw in self.raw.items():
            if resource_id not in self.paths:
                continue
            previous = self.index.resources.get(resource_id)
            if previous is None or raw != previous.raw:
                self.files[self.paths[resource_id]] = pretty_json(raw)
        self.files = {
            path: source
            for path, source in self.files.items()
            if source != self.index.files.get(path)
        }
        if self.deleted:
            self._emit_deletions()
        if sum(len(source) for source in self.files.values() if source is not None) > _MAX_BYTES:
            _fail("operation_size", "한 작업의 저장 크기는 16 MiB 이하여야 합니다.", 413)
        return self.files

    def _create_document(self, operation: dict[str, Any]) -> None:
        metadata = DocumentMetadata.model_validate(operation["metadata"])
        self._new(metadata.id, "doc")
        module = _module(metadata.module)
        path = document_path(module, metadata.id, metadata.title, {*self.index.files, *self.paths.values()})
        # Invalid/raw Markdown still owns its path even if it has no indexed ID.
        if path in self.index.files or self.index.storage.read_file(path) is not None:
            _fail("path_exists", "새 문서 경로에 기존 원본이 있습니다.", 409)
        self.paths[metadata.id] = path
        blocks: list[bytes] = []
        for raw in operation["blocks"]:
            block = BlockInput.model_validate(raw)
            self._new(block.id, "blk")
            blocks.append(_block_bytes(block))
        front = yaml.safe_dump(metadata.model_dump(), allow_unicode=True, sort_keys=False).encode()
        source = b"---\n" + front + b"---\n\n" + b"\n".join(blocks)
        parsed = parse_document(source, allow_tables=True)
        if parsed.diagnostics or any(
            block.kind == "unsupported/raw" and block.id for block in parsed.blocks
        ):
            _fail("invalid_block", "새 블록에는 지원되는 문법과 속성을 사용해 주세요.")
        self.docs[metadata.id] = source
        self.affected.add(metadata.id)

    def _replace_block(self, operation: dict[str, Any]) -> None:
        resource_id, block_id = operation["resource_id"], operation["block_id"]
        block = self._block(resource_id, block_id)
        _check_digest(self._block_digest(resource_id, block_id), operation["expected_digest"])
        self._once("body", block_id)
        self.docs[resource_id] = replace_block(
            self.docs[resource_id],
            block_id,
            block.digest,
            operation["body"],
            allow_tables=True,
            strict=bool(operation.get("strict", True)),
        )
        self.affected.add(resource_id)

    def _insert_block(self, operation: dict[str, Any]) -> None:
        resource_id = operation["resource_id"]
        document = self._document(resource_id)
        _check_digest(self._resource_digest(resource_id), operation["expected_digest"])
        block = BlockInput.model_validate(operation["block"])
        self._new(block.id, "blk")
        if operation["after_block_id"]:
            position = self._block(resource_id, operation["after_block_id"], editable=False).end
        else:
            position = document.blocks[0].start if document.blocks else len(document.source)
        newline = b"\r\n" if b"\r\n" in document.source[:position] else b"\n"
        insertion = _block_bytes(block, newline)
        self.docs[resource_id] = document.source[:position] + insertion + document.source[position:]
        inserted = self._block(resource_id, block.id, editable=False)
        if inserted.kind != block.kind:
            _fail("invalid_block", "추가 블록이 지원되지 않거나 원본 구조를 손상시킵니다.")
        self.affected.add(resource_id)

    def _move_blocks(self, operation: dict[str, Any]) -> None:
        source_id, target_id = operation["source_id"], operation["target_id"]
        if target_id in self.created and source_id != target_id:
            _fail("move_target", "같은 변경안에서 만든 새 문서로는 블록을 옮길 수 없습니다.", 409)
        source = self._document(source_id)
        self._document(target_id)
        self._require_read(source_id)
        self._require_read(target_id)
        block_ids = operation["block_ids"]
        if len(set(block_ids)) != len(block_ids):
            _fail("duplicate_target", "이동할 블록 ID가 중복되어 있습니다.")
        if operation["after_block_id"] in block_ids and source_id == target_id:
            _fail("move_target", "이동 블록 안을 목적 위치로 사용할 수 없습니다.", 409)
        blocks = [self._block(source_id, block_id, editable=False) for block_id in block_ids]
        moved = b"".join(source.source[block.start : block.end] for block in blocks)
        remainder = source.source
        for block in sorted(blocks, key=lambda item: item.start, reverse=True):
            remainder = remainder[: block.start] + remainder[block.end :]
        self.docs[source_id] = remainder
        destination = self._document(target_id)
        position = (
            self._block(target_id, operation["after_block_id"], editable=False).end
            if operation["after_block_id"]
            else destination.blocks[0].start
            if destination.blocks
            else len(destination.source)
        )
        self.docs[target_id] = destination.source[:position] + moved + destination.source[position:]
        for block in blocks:
            updated = self._block(target_id, block.id or "", editable=False)
            if (
                self.docs[target_id][updated.start : updated.end]
                != source.source[block.start : block.end]
            ):
                _fail("preservation", "블록 이동이 원문 바이트를 보존하지 못합니다.", 409)
        self.affected.update((source_id, target_id))

    def _patch_metadata(self, operation: dict[str, Any]) -> None:
        resource_id = operation["resource_id"]
        self._target(resource_id)
        _check_digest(self._resource_digest(resource_id), operation["expected_digest"])
        patch = operation["patch"]
        if any(value is None for value in patch.values()):
            _fail("metadata_patch", "메타데이터 필드에 null을 저장할 수 없습니다.")
        kind = self.kinds[resource_id]
        if kind not in {"doc", "sheet", "asset"}:
            _fail("target_type", "문서·시트·미디어의 메타데이터만 수정할 수 있습니다.")
        raw = (
            self._document(resource_id).metadata
            if kind == "doc"
            else copy.deepcopy(
                self.schemas[resource_id] if kind == "sheet" else self.raw[resource_id]
            )
        )
        if kind == "sheet" and "summary" in patch:
            patch = {
                "description" if key == "summary" else key: value for key, value in patch.items()
            }
        if kind == "asset":
            if "related_ids" in patch or "aliases" in patch:
                _fail("metadata_patch", "미디어 원본에 정의되지 않은 메타데이터 키입니다.")
            patch = {
                "description" if key == "summary" else key: value for key, value in patch.items()
            }
        if "status" in patch:
            _status(raw["status"], patch["status"])
        if kind == "doc":
            self.docs[resource_id] = _metadata_bytes(self.docs[resource_id], patch)
        else:
            raw.update(patch)
            if kind == "asset" and "description" in patch:
                raw["description_status"] = "provided" if patch["description"] else "missing"
            (self.schemas if kind == "sheet" else self.raw)[resource_id] = raw
        self.affected.add(resource_id)

    def _archive_resource(self, operation: dict[str, Any]) -> None:
        resource_id = operation["resource_id"]
        self._target(resource_id)
        _check_digest(self._resource_digest(resource_id), operation["expected_digest"])
        kind = self.kinds[resource_id]
        if kind not in {"doc", "sheet", "asset"}:
            _fail("target_type", "문서·시트·미디어만 보관할 수 있습니다.")
        if operation["redirect_id"]:
            redirect = operation["redirect_id"]
            self._target(redirect, kind)
            if redirect == resource_id:
                _fail("redirect_cycle", "자기 자신으로 연결할 수 없습니다.", 409)
            self.files[f"redirects/{resource_id}.json"] = pretty_json(
                {"format_version": 1, "id": resource_id, "redirect_id": redirect}
            )
        if kind == "doc":
            self.docs[resource_id] = _metadata_bytes(self.docs[resource_id], {"status": "archived"})
        else:
            mapping = self.schemas if kind == "sheet" else self.raw
            mapping[resource_id] = {**mapping[resource_id], "status": "archived"}
        self.affected.add(resource_id)

    def _create_sheet(self, operation: dict[str, Any]) -> None:
        raw = operation["schema"]
        schema = SheetSchema.model_validate(raw)
        self._new(schema.id, "sheet")
        _module(schema.module)
        for column in schema.columns:
            self._new(column.id, "col")
        self.schemas[schema.id] = copy.deepcopy(raw)
        self.rows[schema.id] = {}
        self.paths[schema.id] = f"sheets/{schema.id}/schema.json"
        self.affected.add(schema.id)

    def _insert_rows(self, operation: dict[str, Any]) -> None:
        sheet_id = operation["sheet_id"]
        schema = self._schema(sheet_id, operation["expected_schema_digest"])
        if sheet_id not in self.copied_rows:
            self.rows[sheet_id] = dict(self.rows[sheet_id])
            self.copied_rows.add(sheet_id)
        for raw in operation["rows"]:
            row = SheetRow.model_validate(raw)
            self._new(row.row_id, "row")
            validate_row(schema, row)
            self.rows[sheet_id][row.row_id] = copy.deepcopy(raw)
        self.affected.add(sheet_id)

    def _patch_cells(self, operation: dict[str, Any]) -> None:
        sheet_id = operation["sheet_id"]
        schema = self._schema(sheet_id, operation["expected_schema_digest"])
        columns = {column.id: column for column in schema.columns}
        for cell in operation["cells"]:
            row_id, column_id = cell["row_id"], cell["column_id"]
            self._once("cell", sheet_id, row_id, column_id)
            row = self._row(sheet_id, row_id, cell["expected_row_digest"])
            column = columns.get(column_id)
            if column is None:
                _fail("target_type", "변경할 열이 시트에 없습니다.")
            if not column.editable or column.kind == "formula":
                _fail(
                    "readonly_column", "계산 열 또는 읽기 전용 열은 직접 수정할 수 없습니다.", 409
                )
            validate_cell(column, cell["value"])
            row["values"][column_id] = cell["value"]
        self.affected.add(sheet_id)

    def _archive_rows(self, operation: dict[str, Any]) -> None:
        sheet_id = operation["sheet_id"]
        self._schema(sheet_id)
        if len(set(operation["row_ids"])) != len(operation["row_ids"]):
            _fail("duplicate_target", "보관할 행 ID가 중복되어 있습니다.")
        for row_id in operation["row_ids"]:
            self._require_read(sheet_id, "row", row_id)
            self._once("row_status", sheet_id, row_id)
            self._row(sheet_id, row_id)["status"] = "archived"
        self.affected.add(sheet_id)

    def _update_sheet_schema(self, operation: dict[str, Any]) -> None:
        sheet_id = operation["sheet_id"]
        before = self._schema(sheet_id, operation["expected_digest"])
        after = SheetSchema.model_validate(operation["schema"])
        if after.id != sheet_id or after.module != before.module:
            _fail("schema_identity", "스키마 변경에서 시트 ID와 소유 모듈은 유지해야 합니다.")
        _status(before.status, after.status)
        migration = operation["migration"]
        if not migration["description"].strip():
            _fail("migration_plan", "스키마 마이그레이션의 설명이 필요합니다.")
        old = {column.id: column for column in before.columns}
        new = {column.id: column for column in after.columns}
        mapping = migration["column_mapping"]
        if set(mapping) - old.keys() or any(
            value is not None and value not in new for value in mapping.values()
        ):
            _fail("migration_plan", "열 매핑에 존재하지 않는 열이 있습니다.")
        effective = {key: mapping.get(key, key if key in new else None) for key in old}
        for key in old.keys() - new.keys():
            if key not in mapping:
                _fail("migration_plan", "제거되는 열의 명시적인 매핑이 필요합니다.")
        destinations = [value for value in effective.values() if value is not None]
        if len(destinations) != len(set(destinations)):
            _fail("migration_plan", "여러 열을 하나로 덮어쓰는 매핑은 허용되지 않습니다.")
        for column_id in new.keys() - old.keys():
            self._new(column_id, "col")
        changes: dict[str, dict[str, Any]] = {}
        affected: set[str] = set()
        data_shape_changed = (
            set(old) != set(new)
            or any(effective[key] != key for key in old)
            or any(old[key].kind != new[key].kind for key in old.keys() & new.keys())
        )
        for row_id, row in self.rows[sheet_id].items():
            values = {
                effective[key]: value
                for key, value in row["values"].items()
                if effective[key] is not None and new[effective[key]].kind != "formula"
            }
            for column in after.columns:
                if column.kind != "formula" and column.id not in values:
                    values[column.id] = column.default
            candidate = {**row, "values": values}
            validate_row(after, SheetRow.model_validate(candidate))
            if candidate != row or data_shape_changed:
                affected.add(row_id)
                self._require_read(sheet_id, "row", row_id)
            changes[row_id] = candidate
        listed = migration["affected_row_ids"]
        if len(set(listed)) != len(listed) or set(listed) != affected:
            _fail("migration_plan", "마이그레이션의 영향 행 목록이 실제 변경 범위와 다릅니다.", 409)
        self.rows[sheet_id] = changes
        self.copied_rows.add(sheet_id)
        self.schemas[sheet_id] = copy.deepcopy(operation["schema"])
        for column_id in old.keys() - new.keys():
            self.kinds.pop(column_id, None)
        self.affected.add(sheet_id)

    def _set_media_layout(self, operation: dict[str, Any]) -> None:
        """Edit one media block while preserving its reference and any omitted fields."""
        resource_id, block_id = operation["resource_id"], operation["block_id"]
        block = self._block(resource_id, block_id)
        _check_digest(self._block_digest(resource_id, block_id), operation["expected_digest"])
        if block.kind != "gd-media":
            _fail("target_type", "미디어 블록의 배치·크기만 바꿀 수 있습니다.")
        changes: dict[str, str | None] = {key: operation[key] for key in ("align", "width") if key in operation}
        text_changes = {key: operation[key] or None for key in MEDIA_SECTION_TEXT_FIELDS if key in operation}
        if any(text_changes.values()) and self.raw.get(block.attrs.get("asset", ""), {}).get("kind") != "image":
            _fail("invalid_media_context", "이미지 블록에만 위·아래 텍스트를 입력할 수 있습니다.")
        changes.update(text_changes)
        if not changes and "body" not in operation:
            _fail("invalid_layout", "바꿀 배치, 크기 또는 텍스트가 필요합니다.")
        if changes:
            self._once("layout", block_id)
        source = self.docs[resource_id]
        opening = _media_layout_opening(source[block.start : block.body_start], changes)
        self.docs[resource_id] = source[: block.start] + opening + source[block.body_start :]
        after = self._block(resource_id, block_id, editable=False)
        expected = {key: value for key, value in block.attrs.items() if key not in changes}
        expected.update({key: value for key, value in changes.items() if value is not None})
        if after.kind != "gd-media" or after.body != block.body or after.attrs != expected:
            _fail("preservation", "미디어 블록의 배치만 안전하게 바꿀 수 없습니다.", 409)
        if "body" in operation:
            body = operation["body"]
            if body and self.raw.get(after.attrs.get("asset", ""), {}).get("kind") != "image":
                _fail("invalid_media_context", "이미지 블록에만 기본 텍스트를 입력할 수 있습니다.")
            self._once("body", block_id)
            try:
                self.docs[resource_id] = replace_block(
                    self.docs[resource_id], block_id, after.digest, body, allow_tables=True
                )
            except ValueError as error:
                raise ProjectError("invalid_media_context", "이미지 기본 텍스트에 블록 구분자를 넣을 수 없습니다.", 422) from error
        self.affected.add(resource_id)

    def _replace_media_reference(self, operation: dict[str, Any]) -> None:
        asset_id = operation["asset_id"]
        self._target(asset_id, "asset")
        self._asset_complete(asset_id)
        target = ReadSetEntry.model_validate(operation["target"])
        resource_id = target.resource_id
        if target.kind == "block" and target.block_id:
            block = self._block(resource_id, target.block_id)
            _check_digest(self._block_digest(resource_id, target.block_id), target.digest)
            if block.kind != "gd-media":
                _fail("target_type", "미디어 블록의 참조만 교체할 수 있습니다.")
            self._once("media", target.block_id)
            source = self.docs[resource_id]
            opening = source[block.start : block.body_start]
            span = media_attribute_spans(opening).get("asset")
            if span is None:
                _fail("invalid_block", "미디어 원문 참조를 안전하게 교체할 수 없습니다.")
            updated = _media_layout_opening(opening, {"asset": asset_id})
            self.docs[resource_id] = source[: block.start] + updated + source[block.body_start :]
        elif target.kind == "row" and target.row_id and target.column_id:
            schema = self._schema(resource_id)
            row = self._row(resource_id, target.row_id, target.digest)
            column = next((item for item in schema.columns if item.id == target.column_id), None)
            if column is None or column.kind != "asset_ref" or not column.editable:
                _fail("target_type", "편집 가능한 asset_ref 셀의 참조만 교체할 수 있습니다.")
            self._once("cell", resource_id, target.row_id, target.column_id)
            row["values"][target.column_id] = asset_id
        else:
            _fail("target_type", "교체 대상은 미디어 블록 또는 asset_ref 셀이어야 합니다.")
        self.affected.add(resource_id)

    def _update_asset_description(self, operation: dict[str, Any]) -> None:
        asset_id = operation["asset_id"]
        self._target(asset_id, "asset")
        _check_digest(self._resource_digest(asset_id), operation["expected_digest"])
        self._once("asset_description", asset_id)
        raw = copy.deepcopy(self.raw[asset_id])
        # Attachment provenance from removed planning records (ADR 0111) can be kept or cleared,
        # never pointed at another record.
        if operation["source_capture_id"] not in {None, raw.get("source_capture_id")}:
            _fail("source_capture_readonly", "미디어의 기록 출처는 새로 지정할 수 없습니다.", 409)
        raw.update({key: operation[key] for key in ("description", "tags", "source_capture_id")})
        raw["description_status"] = "provided" if raw["description"] else "missing"
        self.raw[asset_id] = raw
        self.affected.add(asset_id)

    def _upsert_view(self, operation: dict[str, Any]) -> None:
        view = View.model_validate(operation["view"])
        if not view.id.startswith("view_"):
            _fail("target_type", "보기 ID 종류가 올바르지 않습니다.")
        if view.id in self.kinds:
            self._target(view.id, "view")
            if self.raw[view.id]["sheet_id"] != view.sheet_id:
                _fail("view_identity", "기존 보기의 ID와 대상 시트는 유지해야 합니다.", 409)
            if operation.get("expected_digest") is None:
                _fail(
                    "expected_digest_required", "기존 보기를 변경하려면 기대 digest가 필요합니다."
                )
            _check_digest(self._resource_digest(view.id), operation["expected_digest"])
        else:
            if operation.get("expected_digest") is not None:
                _fail("resource_missing", "기대 digest를 지정한 보기가 없습니다.", 404)
            self._new(view.id, "view")
            self.paths[view.id] = f"views/{view.id}.json"
        self._schema(view.sheet_id)
        self._once("view", view.id)
        self.raw[view.id] = copy.deepcopy(operation["view"])
        self.affected.add(view.id)
        self.affected.add(view.sheet_id)

    def _update_settings(self, operation: dict[str, Any]) -> None:
        settings_id = operation["settings_id"]
        self._target(settings_id, "settings")
        _check_digest(self._resource_digest(settings_id), operation["expected_digest"])
        raw = copy.deepcopy(self.raw[settings_id])
        self.raw[settings_id] = raw
        for patch in operation["patches"]:
            keys = patch["path"].lstrip("/").split("/")
            if keys[0] in {"id", "format_version"} or any(
                key.lower() in _PROTECTED_SETTINGS for key in keys
            ):
                _fail(
                    "protected_settings",
                    "인증·보안·실행·저장 설정은 변경안으로 수정할 수 없습니다.",
                    403,
                )
            self._once("setting", settings_id, patch["path"])
            parent: Any = raw
            for key in keys[:-1]:
                if not isinstance(parent, dict) or key not in parent:
                    _fail("setting_missing", "원본에 정의된 기획 설정 키만 수정할 수 있습니다.")
                parent = parent[key]
            if not isinstance(parent, dict) or keys[-1] not in parent:
                _fail("setting_missing", "원본에 정의된 기획 설정 키만 수정할 수 있습니다.")
            previous = parent[keys[-1]]
            if isinstance(previous, (dict, list)):
                _fail("setting_type", "기획 설정의 scalar 값만 수정할 수 있습니다.")
            current = patch["value"]
            if previous is not None and current is not None and type(previous) is not type(current):
                _fail("setting_type", "기획 설정의 값 종류를 임의로 바꿀 수 없습니다.")
            if type(current) is int and not -9007199254740991 <= current <= 9007199254740991:
                _fail("setting_type", "기획 설정 정수는 JavaScript 안전 범위여야 합니다.")
            parent[keys[-1]] = current
        self.affected.add(settings_id)

    def _asset_complete(self, asset_id: str) -> None:
        asset = Asset.model_validate(self.raw[asset_id])
        if asset_id in self.uploaded_assets or asset_id in self.restored:
            return
        blob = asset.blob
        path = f"assets/blobs/{blob.sha256[:2]}/{blob.sha256}.{blob.extension}"
        self.required_files.add(path)
        try:
            self.index.verify_asset(asset_id)
        except ProjectError as error:
            if error.code in {"asset_incomplete", "resource_missing"}:
                raise ProjectError("attachment_incomplete", "첨부 저장 또는 해시 검증이 완료되지 않았습니다.", 409) from error
            raise

    def _reference(self, resource_id: str, kind: str | None = None) -> None:
        if resource_id in self.deleted:
            # A new or changed reference to something this plan removes (ADR 0120).
            if self.kinds.get(resource_id) == "asset":
                _fail("media_in_use", "같은 작업에서 지우는 미디어를 새로 참조할 수 없습니다.", 409,
                      {"asset_ids": [resource_id]})
            _fail("document_referenced", "같은 작업에서 지우는 문서를 새로 참조할 수 없습니다.", 409,
                  {"document_ids": [resource_id]})
        self._target(resource_id, kind)
        if self.kinds[resource_id] == "asset":
            self._asset_complete(resource_id)

    def _formula_graph(self) -> None:
        graph: dict[str, set[str]] = {}
        owners: dict[str, str] = {}
        for sheet_id, raw in self.schemas.items():
            if sheet_id in self.index.resources:
                self.required_files.add(self.index.resources[sheet_id].path)
            for column in SheetSchema.model_validate(raw).columns:
                owners[column.id] = sheet_id
                graph[column.id] = set()

        def walk(node: dict[str, Any], column_id: str, depth: int = 0) -> None:
            if depth > 32:
                _fail("formula_depth", "계산식 AST가 너무 깊습니다.")
            if node["op"] == "column":
                target = node["column_id"]
                if target not in owners:
                    _fail("formula_reference", "계산식에서 참조한 열이 없습니다.")
                graph[column_id].add(target)
            elif "args" in node:
                for child in node["args"]:
                    walk(child, column_id, depth + 1)

        for raw in self.schemas.values():
            for column in raw["columns"]:
                if column.get("formula"):
                    walk(column["formula"], column["id"])
        visiting: set[str] = set()
        done: set[str] = set()

        def visit(column_id: str) -> None:
            if column_id in visiting:
                _fail("formula_cycle", "계산 열에 순환 참조가 있습니다.", 409)
            if column_id in done:
                return
            visiting.add(column_id)
            for dependency in graph[column_id]:
                visit(dependency)
            visiting.remove(column_id)
            done.add(column_id)

        for column_id in graph:
            visit(column_id)

    def _view(self, raw: dict[str, Any]) -> None:
        # The query module imports MutationEngine, so resolve this shared
        # validation only after both modules have finished loading.
        from gdp.view_query import validated_view_query

        view = View.model_validate(raw)
        schema = self._schema(view.sheet_id)
        validated_view_query(view, schema)

    def _validate_final(self) -> None:
        blocks: set[str] = set()
        changed_schemas = {
            sheet_id
            for sheet_id, raw in self.schemas.items()
            if sheet_id not in self.index.schemas
            or raw["columns"] != self.index.schemas[sheet_id].raw["columns"]
        }
        for resource_id, source in self.docs.items():
            original = self.index.documents.get(resource_id)
            if original is not None and original.source == source:
                blocks.update(block.id for block in original.blocks if block.id)
        for resource_id, source in self.docs.items():
            original = self.index.documents.get(resource_id)
            if original is not None and original.source == source:
                continue
            document = parse_document(source, allow_tables=True)
            old_blocks = (
                {block.id: block for block in original.blocks if block.id} if original else {}
            )
            for block in document.blocks:
                if block.id:
                    if block.id in blocks:
                        _fail("duplicate_id", "블록 ID가 여러 문서에 중복되어 있습니다.", 409)
                    blocks.add(block.id)
                old = old_blocks.get(block.id)
                # Layout attributes (ADR 0117) are not references; only a new asset is checked.
                if block.kind == "gd-media" and (old is None or old.attrs.get("asset") != block.attrs.get("asset")):
                    self._reference(block.attrs["asset"], "asset")
                elif block.kind == "gd-sheet" and (old is None or old.attrs != block.attrs):
                    self._reference(block.attrs["sheet"], "sheet")
                    if block.attrs.get("view"):
                        self._reference(block.attrs["view"], "view")
                        if self.raw[block.attrs["view"]]["sheet_id"] != block.attrs["sheet"]:
                            _fail("target_type", "문서 내 보기와 시트 참조가 서로 다릅니다.")
            original_related = set(original.metadata.get("related_ids", [])) if original else set()
            for related_id in set(document.metadata.get("related_ids", [])) - original_related:
                self._reference(related_id)
        for sheet_id, raw in self.schemas.items():
            if sheet_id not in self.affected:
                continue
            schema = SheetSchema.model_validate(raw)
            original_schema = self.index.schemas.get(sheet_id)
            original_related = set(original_schema.schema.related_ids) if original_schema else set()
            for resource_id in set(schema.related_ids) - original_related:
                self._reference(resource_id)
            if sheet_id not in self.copied_rows and sheet_id not in changed_schemas:
                continue
            unique: dict[str, set[bytes]] = {
                column.id: set() for column in schema.columns if column.constraints.unique
            }
            for row in self.rows[sheet_id].values():
                original_row = self.index.rows.get(sheet_id, {}).get(row["row_id"])
                changed = (
                    original_row is None or row != original_row.raw or sheet_id in changed_schemas
                )
                model = SheetRow.model_validate(row) if changed else original_row.row
                if changed:
                    validate_row(schema, model)
                for column in schema.columns:
                    if column.kind == "formula":
                        continue
                    value = model.values[column.id]
                    if value is None:
                        continue
                    if column.id in unique:
                        if row["row_id"] in self.index.resources:
                            self.required_files.add(self.index.resources[row["row_id"]].path)
                        key = canonical_json(value)
                        if key in unique[column.id]:
                            _fail("unique_constraint", "unique 열에 중복 값이 있습니다.", 409)
                        unique[column.id].add(key)
                    if changed and column.kind in {"ref", "asset_ref"}:
                        self._reference(
                            str(value),
                            "asset" if column.kind == "asset_ref" else column.constraints.ref_kind,
                        )
        if changed_schemas:
            self._formula_graph()
        for resource_id, raw in self.raw.items():
            kind = self.kinds[resource_id]
            if kind == "view" and (
                resource_id not in self.index.resources
                or raw != self.index.resources[resource_id].raw
                or raw["sheet_id"] in changed_schemas
            ):
                if resource_id in self.index.resources:
                    self.required_files.add(self.index.resources[resource_id].path)
                self._view(raw)
            elif kind == "asset" and resource_id in self.affected and resource_id not in self.deleted:
                Asset.model_validate(raw)
                self._asset_complete(resource_id)
        if not any(path.startswith("redirects/") for path in self.files):
            return
        redirects: dict[str, str] = {}
        for path in self.index._paths("redirects", ".json"):
            self.required_files.add(path)
            raw = load_json(self.files.get(path) or self.index.read(path))
            redirects[raw["id"]] = raw["redirect_id"]
        for path, source in self.files.items():
            if path.startswith("redirects/") and source:
                raw = load_json(source)
                redirects[raw["id"]] = raw["redirect_id"]
        for start in redirects:
            visited: set[str] = set()
            current = start
            while current in redirects:
                if current in visited:
                    _fail("redirect_cycle", "보관 자료 연결에 순환이 있습니다.", 409)
                visited.add(current)
                self._target(current)
                target = redirects[current]
                self._target(target, self.kinds[current])
                current = target


class MutationEngine:
    def __init__(self, storage: WorkspaceStorage) -> None:
        self.storage = storage
        self._cached_index: ResourceIndex | None = None

    def _index(self) -> ResourceIndex:
        # An unchanged file stamp can hide durable intent from another process
        # that stopped before publishing its first file. Recover before deciding
        # whether to reuse the cache; callers retain their lock through the read.
        with self.storage.read_batch():
            if self._cached_index is None or not self._cached_index.is_current():
                try:
                    self._cached_index = ResourceIndex(self.storage, self._cached_index)
                except ValidationError as error:
                    raise ProjectError("invalid_original", "원본 자료의 계약을 확인해 주세요. 원본은 변경하지 않았습니다.", 409) from error
            return self._cached_index

    def _document_open_index(self) -> ResourceIndex:
        # The selected view's complete validation is the initial observation.
        # Recovery still precedes cache reuse, including a standalone call.
        with self.storage.read_batch():
            index = self._cached_index
            if index is not None and index.is_current():
                return index
            try:
                self._cached_index = ResourceIndex(self.storage, index)
            except ValidationError as error:
                raise ProjectError("invalid_original", "원본 자료의 계약을 확인해 주세요. 원본은 변경하지 않았습니다.", 409) from error
            index = self._cached_index
            # A completed scan alone does not validate a newly built view.
            if not index.is_current():
                raise ProjectError("revision_conflict", "문서 열기의 원본 관측이 변경되었습니다. 다시 열어 주세요.", 412)
            return index

    def _registry(self) -> dict[str, Any]:
        path = safe_path(self.storage.state / "ids.json")
        if not path.exists():
            return {"format_version": 1, "issued": {}, "normalizations": {}}
        raw = load_json(path.read_bytes())
        if not isinstance(raw, dict) or raw.get("format_version") != 1:
            _fail("id_registry", "앱 ID 발급 상태를 확인할 수 없습니다.", 503)
        return raw

    def _write_registry(self, registry: dict[str, Any]) -> None:
        content = pretty_json(registry)
        self.storage.require_current_write()
        path = safe_path(self.storage.state / "ids.json")
        descriptor, temporary = tempfile.mkstemp(prefix="ids-", dir=self.storage.state)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            self.storage.require_current_write()
            os.replace(temporary, path)
            if os.name != "nt":
                directory = os.open(self.storage.state, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def issue_ids(self, kinds: list[str], *, idempotency_key: str | None = None) -> list[str]:
        if not kinds or len(kinds) > 10000 or any(kind not in _ID_KINDS for kind in kinds):
            _fail("id_kind", "지원되는 종류의 ID를 1~10,000개 요청해 주세요.")
        with self.storage.locked():
            self.storage.require_current_write()
            registry = self._registry()
            issuance_key = None
            if idempotency_key is not None:
                if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 200:
                    _fail("idempotency_key", "유효한 Idempotency-Key가 필요합니다.")
                issuance_key = hashlib.sha256(idempotency_key.encode()).hexdigest()
                existing = registry.setdefault("issuance", {}).get(issuance_key)
                if existing is not None:
                    if existing["kinds"] != kinds:
                        _fail(
                            "idempotency_conflict",
                            "같은 Idempotency-Key에 다른 ID 발급 요청이 있습니다.",
                            409,
                        )
                    return list(existing["ids"])
            ids = [new_id(kind) for kind in kinds]
            registry["issued"].update(dict(zip(ids, kinds, strict=True)))
            if issuance_key:
                registry["issuance"][issuance_key] = {"kinds": kinds, "ids": ids}
            self._write_registry(registry)
            return ids

    def _generation(self) -> int:
        return int(self.storage.status()["generation"])

    def resource(self, resource_id: str) -> dict[str, Any]:
        with self.storage.locked():
            index = self._index()
            if resource_id in index.blocks:
                owner, block = index.blocks[resource_id]
                return {
                    "id": resource_id,
                    "kind": "block",
                    "resource_id": owner,
                    "digest": block.digest,
                    "generation": self._generation(),
                }
            resource = index.get(resource_id)
            result = {
                "id": resource.id,
                "kind": resource.kind,
                "path": resource.path,
                "digest": resource.digest,
                "generation": self._generation(),
            }
            if resource.kind == "row":
                result["resource_id"] = index.row_sheets[resource_id]
            elif resource.kind == "col":
                result["resource_id"] = resource.raw["sheet_id"]
            return result

    def resources(
        self,
        *,
        kind: str | None = None,
        module: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
        expected_digest: str | None = None,
    ) -> dict[str, Any]:
        if (
            type(limit) is not int
            or type(offset) is not int
            or not 1 <= limit <= 1000
            or offset < 0
            or kind not in {None, "doc", "sheet", "asset"}
            or status not in {None, "idea", "draft", "review", "approved", "archived"}
        ):
            _fail("resource_range", "자료 조회 범위가 올바르지 않습니다.")
        with self.storage.locked():
            index = self._index()
            selected = sorted(
                (
                    resource
                    for resource in index.resources.values()
                    if resource.kind in {"doc", "sheet", "asset"}
                    and (kind is None or resource.kind == kind)
                    and (module is None or resource.raw.get("module") == module)
                    and (status is None or resource.raw.get("status") == status)
                ),
                key=lambda resource: resource.id,
            )
            # Bind later pages to this filtered set and its original byte digests.
            # Generation alone does not change for edits by an external editor.
            manifest = json_digest(
                {
                    "kind": kind,
                    "module": module,
                    "status": status,
                    "resources": [
                        {"id": item.id, "path": item.path, "digest": item.digest}
                        for item in selected
                    ],
                }
            )
            if expected_digest is not None:
                _check_digest(manifest, expected_digest)
            items = [
                {
                    "id": item.id,
                    "kind": item.kind,
                    "path": item.path,
                    "digest": item.digest,
                    "title": item.raw["title"],
                    "module": item.raw["module"],
                    "status": item.raw["status"],
                    "summary": item.raw.get("summary", item.raw.get("description", "")),
                    "tags": item.raw.get("tags", []),
                    "aliases": item.raw.get("aliases", []),
                    "related_ids": item.raw.get("related_ids", []),
                }
                for item in selected[offset : offset + limit]
            ]
            return {
                "items": items,
                "digest": manifest,
                "generation": self._generation(),
                "total": len(selected),
                "offset": offset,
                "limit": limit,
                "diagnostics": list(index.diagnostics),
            }

    def document_open(self, resource_id: str) -> dict[str, Any]:
        from gdp.document_open_query import build_document_open

        with self.storage.read_observation() as observation:
            index = self._document_open_index()
            result = build_document_open(self.storage, index, observation, resource_id)
            if not index.is_current():
                raise ProjectError("revision_conflict", "문서 열기의 원본 관측이 변경되었습니다. 다시 열어 주세요.", 412)
            return result

    def document(self, resource_id: str) -> dict[str, Any]:
        with self.storage.locked():
            index = self._index()
            index.get(resource_id, "doc")
            document = index.documents[resource_id]
            return {
                "metadata": document.metadata,
                "source": document.source.decode("utf-8"),
                "blocks": [asdict(block) for block in document.blocks],
                "digest": document.digest,
                "diagnostics": list(document.diagnostics),
                "generation": self._generation(),
            }

    def sheet_schema(self, sheet_id: str) -> dict[str, Any]:
        with self.storage.locked():
            index = self._index()
            index.get(sheet_id, "sheet")
            schema = index.schemas[sheet_id]
            return {"schema": schema.raw, "digest": schema.digest, "generation": self._generation()}

    def rows(self, sheet_id: str, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        if (
            type(limit) is not int
            or type(offset) is not int
            or not 1 <= limit <= 10000
            or offset < 0
        ):
            _fail("row_range", "행 조회 범위가 올바르지 않습니다.")
        with self.storage.locked():
            index = self._index()
            index.get(sheet_id, "sheet")
            rows = index.rows[sheet_id]
            selected = sorted(rows)[offset : offset + limit]
            return {
                "rows": [{"row": rows[key].raw, "digest": rows[key].digest} for key in selected],
                "generation": self._generation(),
                "offset": offset,
                "limit": limit,
                "total": len(rows),
                "schema_digest": index.schemas[sheet_id].digest,
            }

    def row(self, sheet_id: str, row_id: str) -> dict[str, Any]:
        with self.storage.locked():
            index = self._index()
            index.get(sheet_id, "sheet")
            record = index.rows[sheet_id].get(row_id)
            if record is None:
                _fail("resource_missing", "이 시트에서 행을 찾을 수 없습니다.", 404)
            return {
                "sheet_id": sheet_id,
                "row": record.raw,
                "digest": record.digest,
                "schema_digest": index.schemas[sheet_id].digest,
                "generation": self._generation(),
            }

    def _payload(self, changes: ChangeSet | dict[str, Any]) -> tuple[dict[str, Any], str]:
        raw = (
            changes.model_dump(mode="json", by_alias=True, exclude_unset=True)
            if isinstance(changes, ChangeSet)
            else copy.deepcopy(changes)
        )
        try:
            source = canonical_json(raw)
        except (ValueError, TypeError, RecursionError) as exc:
            raise ProjectError("invalid_change_set", "변경안 JSON을 읽을 수 없습니다.") from exc
        if len(source) > _MAX_BYTES:
            _fail("operation_size", "변경안은 16 MiB 이하여야 합니다.", 413)
        return raw, hashlib.sha256(source).hexdigest()

    def _normalize(
        self, raw: dict[str, Any], fingerprint: str, index: ResourceIndex
    ) -> tuple[ChangeSet, dict[str, str], set[str]]:
        registry = self._registry()
        mapping = dict(registry["normalizations"].get(fingerprint, {}))
        declarations: dict[str, str] = {}

        def declare(value: Any, kind: str) -> None:
            if not isinstance(value, str):
                return
            if value.startswith("tmp:"):
                if not re.fullmatch(r"tmp:[A-Za-z0-9][A-Za-z0-9_-]{0,99}", value):
                    _fail("temporary_id", "임시 ID에는 짧은 영문·숫자 label을 사용해 주세요.")
                if value in declarations and declarations[value] != kind:
                    _fail("temporary_id", "같은 임시 ID를 여러 자료 종류에 사용할 수 없습니다.")
                declarations[value] = kind

        for operation in raw.get("operations", []):
            name = operation.get("op")
            if name == "create_document":
                declare(operation.get("metadata", {}).get("id"), "doc")
                for block in operation.get("blocks", []):
                    declare(block.get("id"), "blk")
            elif name == "insert_block":
                declare(operation.get("block", {}).get("id"), "blk")
            elif name in {"create_sheet", "update_sheet_schema"}:
                schema = operation.get("schema", {})
                if name == "create_sheet":
                    declare(schema.get("id"), "sheet")
                for column in schema.get("columns", []):
                    if column.get("id") not in index.resources:
                        declare(column.get("id"), "col")
            elif name == "insert_rows":
                for row in operation.get("rows", []):
                    declare(row.get("row_id"), "row")
            elif name == "upsert_view":
                declare(operation.get("view", {}).get("id"), "view")
        for temporary, kind in declarations.items():
            if temporary not in mapping:
                mapping[temporary] = new_id(kind)
                registry["issued"][mapping[temporary]] = kind
        id_fields = {
            "id",
            "row_id",
            "column_id",
            "resource_id",
            "block_id",
            "sheet_id",
            "asset_id",
            "settings_id",
            "source_id",
            "target_id",
            "after_block_id",
            "link_block_id",
            "redirect_id",
            "source_capture_id",
            "related_ids",
            "block_ids",
            "row_ids",
            "affected_row_ids",
            "visible_columns",
            "asset",
            "sheet",
            "view",
            "column_mapping",
        }

        def walk(value: Any, field: str = "") -> Any:
            if isinstance(value, dict):
                return {
                    mapping.get(key, key) if field in {"values", "column_mapping"} else key: walk(
                        item, key if field != "column_mapping" else field
                    )
                    for key, item in value.items()
                }
            if isinstance(value, list):
                return [walk(item, field) for item in value]
            if isinstance(value, str) and field in id_fields and value.startswith("tmp:"):
                if value not in mapping:
                    _fail("temporary_id", "임시 참조에 대응하는 새 자료 선언이 없습니다.")
                return mapping[value]
            return value

        normalized = walk(raw)
        schema_digests = {
            json_digest(original["schema"]): json_digest(current["schema"])
            for original, current in zip(
                raw.get("operations", []), normalized.get("operations", []), strict=True
            )
            if original.get("op") == "create_sheet"
        }
        for operation in normalized.get("operations", []):
            if operation.get("expected_schema_digest") in schema_digests:
                operation["expected_schema_digest"] = schema_digests[
                    operation["expected_schema_digest"]
                ]
        # Cell strings are IDs only when the column contract says so. Text that
        # happens to begin with "tmp:" is ordinary user content.
        columns = {
            column.id: column.kind
            for schema in index.schemas.values()
            for column in schema.schema.columns
        }
        for operation in normalized.get("operations", []):
            if operation.get("op") in {"create_sheet", "update_sheet_schema"}:
                columns.update(
                    {column["id"]: column["kind"] for column in operation["schema"]["columns"]}
                )

        def reference_value(value: Any, column_id: str) -> Any:
            if (
                columns.get(column_id) in {"ref", "asset_ref"}
                and isinstance(value, str)
                and value.startswith("tmp:")
            ):
                if value not in mapping:
                    _fail("temporary_id", "임시 셀 참조에 대응하는 자료 선언이 없습니다.")
                return mapping[value]
            return value

        for operation in normalized.get("operations", []):
            name = operation.get("op")
            if name == "insert_rows":
                for row in operation["rows"]:
                    row["values"] = {
                        key: reference_value(value, key) for key, value in row["values"].items()
                    }
            elif name == "patch_cells":
                for cell in operation["cells"]:
                    cell["value"] = reference_value(cell["value"], cell["column_id"])
            elif name == "upsert_view":

                def filter_values(node: Any) -> None:
                    if not isinstance(node, dict):
                        return
                    if "children" in node:
                        for child in node["children"]:
                            filter_values(child)
                    elif "column_id" in node:
                        node["value"] = reference_value(node["value"], node["column_id"])

                filter_values(operation["view"].get("filter"))
            elif name in {"create_sheet", "update_sheet_schema"}:
                for column in operation["schema"]["columns"]:
                    if "default" in column:
                        column["default"] = reference_value(column["default"], column["id"])
        try:
            changes = ChangeSet.model_validate(normalized)
        except (ValidationError, ValueError, TypeError, RecursionError) as exc:
            raise ProjectError(
                "invalid_change_set", "변경안 계약 또는 값이 올바르지 않습니다."
            ) from exc
        if not changes.request_id.startswith("req_") or not changes.change_set_id.startswith(
            "changeset_"
        ):
            _fail("target_type", "요청 ID와 변경안 ID 종류가 올바르지 않습니다.")
        if mapping and registry["normalizations"].get(fingerprint) != mapping:
            registry["normalizations"][fingerprint] = mapping
            self._write_registry(registry)
        return changes, mapping, set(registry["issued"])

    def _plan(
        self, raw: dict[str, Any], fingerprint: str, mode: str, originals: ResourceIndex | None = None,
    ) -> tuple[_Plan, dict[str, str]]:
        if mode != "change":
            _fail("question_readonly", "질문 모드에서는 기획 원본을 변경할 수 없습니다.", 403)
        if originals is not None and (originals.storage.repo != self.storage.repo or originals.storage.state != self.storage.state):
            _fail("foreign_context", "다른 프로젝트의 원문 인덱스를 사용할 수 없습니다.", 409)
        index = originals if originals is not None else self._index()
        try:
            changes, mapping, issued = self._normalize(raw, fingerprint, index)
            plan = _Plan(index, changes, issued)
            plan.run()
        except ProjectError:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError) as exc:
            raise ProjectError(
                "invalid_change_set", "변경안이 원본 계약 또는 무결성을 위반합니다."
            ) from exc
        return plan, mapping

    def preview(
        self, changes: ChangeSet | dict[str, Any], *, mode: str = "change", originals: ResourceIndex | None = None,
    ) -> dict[str, Any]:
        raw, fingerprint = self._payload(changes)
        with self.storage.locked():
            plan, mapping = self._plan(raw, fingerprint, mode, originals)
            diffs = []
            for path, source in sorted(plan.files.items()):
                original = plan.index.files.get(path, b"")
                diff = "".join(
                    difflib.unified_diff(
                        original.decode("utf-8").splitlines(keepends=True),
                        (source or b"").decode("utf-8").splitlines(keepends=True),
                        fromfile=path,
                        tofile=path,
                    )
                )
                diffs.append({"path": path, "diff": diff})
            return {
                "change_set": plan.change_set.model_dump(
                    mode="json", by_alias=True, exclude_unset=True
                ),
                "id_map": mapping,
                "changed_paths": sorted(plan.files),
                "diffs": diffs,
                "resource_ids": sorted(plan.affected),
                "warnings": plan.warnings,
                "generation": self._generation(),
            }

    def preview_document_import(self, envelope: dict[str, Any], *, originals: ResourceIndex | None = None) -> dict[str, Any]:
        from gdp.document_import_mutation import preview_document_import
        return preview_document_import(self, envelope, originals=originals)

    def apply_document_import(self, envelope: dict[str, Any], *, idempotency_key: str,
        authorize: Callable[[], None] | None = None, publish_authorize: Callable[[], None] | None = None) -> dict[str, Any]:
        from gdp.document_import_mutation import apply_document_import
        return apply_document_import(self, envelope, idempotency_key=idempotency_key,
            authorize=authorize, publish_authorize=publish_authorize)

    def apply(
        self,
        changes: ChangeSet | dict[str, Any],
        *,
        idempotency_key: str,
        mode: str = "change",
        authorize: Callable[[], None] | None = None,
        publish_authorize: Callable[[], None] | None = None,
        originals: ResourceIndex | None = None,
    ) -> dict[str, Any]:
        raw, fingerprint = self._payload(changes)
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 200:
            _fail("idempotency_key", "쓰기에는 유효한 Idempotency-Key가 필요합니다.")
        if mode != "change":
            _fail("question_readonly", "질문 모드에서는 기획 원본을 변경할 수 없습니다.", 403)
        request_id = raw.get("request_id")
        if not isinstance(request_id, str):
            _fail("invalid_change_set", "변경안의 요청 ID가 필요합니다.")
        with self.storage.locked():
            if authorize:
                authorize()
            previous = self.storage.lookup(idempotency_key, request_id, fingerprint)
            if previous is not None:
                return {
                    **previous,
                    "id_map": self._registry()["normalizations"].get(fingerprint, {}),
                }
            plan, mapping = self._plan(raw, fingerprint, mode, originals)
            operation_id = new_id("op")
            summary = plan.change_set.summary.replace("\r", " ").replace("\n", " ")[:500]
            message = (
                summary
                + "\n\nOperation-ID: "
                + operation_id
                + "\nRequest-ID: "
                + request_id
                + "\nActor: user\nResource-IDs: "
                + ",".join(sorted(plan.affected))
            )
            expected = {path: plan.index.file_digest(path) for path in plan.required_files}
            for path in plan.files:
                if path not in expected:
                    expected[path] = file_digest(
                        plan.index.files[path]
                        if path in plan.index.files
                        else self.storage.read_file(path)
                    )
                    if expected[path] is not None and path not in plan.index.files:
                        _fail("path_exists", "새 원본 경로에 기존 파일이 있습니다.", 409)
            result = self.storage.save(
                plan.files,
                expected,
                operation_id=operation_id,
                request_id=request_id,
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
                message=message,
                authorize=authorize,
                publish_authorize=publish_authorize,
            )
            return {**result, "id_map": mapping, "resource_ids": sorted(plan.affected)}

    def register_upload(
        self, asset: Asset, source: Path, *, storage_mode: str, request_id: str,
        idempotency_key: str, replace_target: ReadSetEntry | None = None,
        insert_target: dict[str, Any] | None = None,
        inherit_asset_id: str | None = None, inherit_asset_digest: str | None = None,
        authorize: Callable[[], None] | None = None,
        capture_scope: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> dict[str, Any]:
        """Publish one verified upload and optional reference as one transaction.

        This is an explicit upload action, deliberately absent from the public
        ChangeSet operation union. All document/cell edits still use the same
        planning, reference checks, coordinator and durable save path.
        """
        if not request_id.startswith("req_") or not 1 <= len(idempotency_key) <= 200:
            _fail("invalid_request", "유효한 업로드 요청 식별자가 필요합니다.")
        if replace_target and insert_target:
            _fail("invalid_target", "추가 또는 교체 위치 하나를 선택해 주세요.")
        envelope = {
            "asset": asset.model_dump(mode="json"), "storage_mode": storage_mode,
            "request_id": request_id,
            "replace_target": replace_target.model_dump(mode="json") if replace_target else None,
            "insert_target": insert_target, "inherit_asset_id": inherit_asset_id,
            "inherit_asset_digest": inherit_asset_digest,
        }
        fingerprint = hashlib.sha256(canonical_json(envelope)).hexdigest()
        with self.storage.locked():
            if authorize:
                authorize()
            previous = self.storage.lookup(idempotency_key, request_id, fingerprint)
            if previous is not None:
                return {**previous, "asset_id": asset.id, "resource_ids": [asset.id]}
            index = self._index()
            operations: list[dict[str, Any]] = []
            reads: list[dict[str, Any]] = []
            if inherit_asset_id:
                original = index.get(inherit_asset_id, "asset")
                _check_digest(original.digest, inherit_asset_digest)
                reads.append({"resource_id": inherit_asset_id, "digest": original.digest})
                if replace_target is None:
                    _fail("invalid_target", "설명 계승에는 교체 위치가 필요합니다.")
                if replace_target.kind == "block" and replace_target.block_id:
                    location = index.blocks.get(replace_target.block_id)
                    current_asset = location[1].attrs.get("asset") if location else None
                elif replace_target.kind == "row" and replace_target.row_id and replace_target.column_id:
                    row = index.row_data.get(replace_target.resource_id, {}).get(replace_target.row_id)
                    current_asset = row["values"].get(replace_target.column_id) if row else None
                else:
                    current_asset = None
                if current_asset != inherit_asset_id:
                    _fail("revision_conflict", "교체 위치의 미디어가 변경됐습니다.", 412)
            if replace_target:
                operations.append({"op": "replace_media_reference",
                                   "target": replace_target.model_dump(mode="json"),
                                   "asset_id": asset.id})
            if insert_target:
                operations.append({
                    "op": "insert_block", "resource_id": insert_target["document_id"],
                    "expected_digest": insert_target["expected_digest"],
                    "after_block_id": insert_target.get("after_block_id"),
                    "block": {"id": insert_target["block_id"], "kind": "gd-media",
                              "body": insert_target.get("body", ""),
                              # MCP completion may set the layout of the new block (ADR 0118).
                              "attrs": {"asset": asset.id, **{key: insert_target[key] for key in ("align", "width")
                                                              if insert_target.get(key) is not None}}},
                })
            if not operations:
                # An unattached upload still has a metadata operation in its
                # private plan; the public ChangeSet contract remains nonempty.
                operations.append({"op": "patch_metadata", "resource_id": asset.id,
                                   "expected_digest": file_digest(pretty_json(asset.model_dump(mode="json"))),
                                   "patch": {}})
            changes = ChangeSet.model_validate({
                "format_version": 1, "change_set_id": new_id("changeset"),
                "request_id": request_id, "summary": "미디어 업로드 및 선택 위치 갱신",  # i18n-ignore: stored change-set summary, not shown as a message
                "reason": None, "read_set": reads, "operations": operations, "warnings": [],
            })
            plan = _Plan(index, changes, set(self._registry()["issued"]))
            plan._new(asset.id, "asset")
            plan.raw[asset.id] = asset.model_dump(mode="json")
            plan.paths[asset.id] = f"assets/meta/{asset.id}.json"
            plan.affected.add(asset.id)
            plan.uploaded_assets.add(asset.id)
            plan.run()
            blob = asset.blob
            path = f"assets/blobs/{blob.sha256[:2]}/{blob.sha256}.{blob.extension}"
            with capture_scope() if capture_scope is not None else nullcontext():
                snapshot = self.storage.capture_file(source, sha256=blob.sha256,
                                                     size=blob.size_bytes, storage_mode=storage_mode)
            try:
                # The private immutable capture verifies size/hash independently;
                # no upload bytes enter a JSON ChangeSet or the recovery journal.
                files: dict[str, bytes | FileSnapshot | None] = dict(plan.files)
                expected = {item: index.file_digest(item) for item in plan.required_files}
                for item in plan.files:
                    if item not in expected:
                        expected[item] = self.storage.file_digest(item)
                        if expected[item] is not None and item not in index.files:
                            _fail("path_exists", "새 원본 경로에 기존 파일이 있습니다.", 409)
                existing = self.storage.file_digest(path)
                if existing is not None and existing != blob.sha256:
                    _fail("attachment_incomplete", "기존 내용 해시 파일이 손상됐습니다.", 409)
                files[path] = snapshot
                expected[path] = existing
                attribute_files, attribute_expected = self.storage.media_attributes(path, storage_mode)
                files.update(attribute_files)
                expected.update(attribute_expected)
                result = self.storage.save(
                    files, expected, operation_id=new_id("op"), request_id=request_id,
                    idempotency_key=idempotency_key, fingerprint=fingerprint,
                    message=f"media: {asset.title.replace(chr(10), ' ').replace(chr(13), ' ')}\n\nActor: user\nResource-IDs: {','.join(sorted(plan.affected))}",
                    authorize=authorize,
                )
                return {**result, "asset_id": asset.id, "resource_ids": sorted(plan.affected)}
            finally:
                self.storage.release_capture(snapshot)
