"""Pure complete-row migration recipes; the ordinary Mutation remains authoritative."""
from __future__ import annotations

import difflib
import hashlib
from typing import Any

from gdp.contracts import ChangeSet, SheetRow, SheetSchema, json_digest, row_shard, validate_row
from gdp.project_config import ProjectError
from gdp.sheet_codec import parse_rows, parse_schema, pretty_json, serialize_rows
from gdp.sheet_import_checkpoint import source_files, validate_checkpoint_plan
from gdp.sheet_schema_review_contracts import (
    SheetSchemaReviewDecisionInput, SheetSchemaReviewPrepareInput, SheetSchemaReviewPreview, SheetSchemaReviewView,
)


def failure(code: str = "changed", message: str = "검토 후 시트 원문·열 매핑·저장 상태가 바뀌었습니다.", status: int = 409) -> ProjectError:
    return ProjectError("sheet_schema_review_" + code, message, status)


def sources(raw: dict[str, Any], key: str = "originals") -> dict[str, bytes | None]:
    return {path: value.encode("utf-8") if value is not None else None for path, value in raw[key].items()}


def prepare_fingerprint(project_id: str, payload: SheetSchemaReviewPrepareInput) -> str:
    return json_digest({"project_id": project_id, "storage": "local", "action": "schema_review",
                        "input": payload.model_dump(mode="json")})


def binding(raw: dict[str, Any]) -> dict[str, Any]:
    return {"fingerprint": raw["fingerprint"], "scope": raw["scope"], "issued": raw["issued"],
        "originals": source_files(raw["input"]["sheet_id"], sources(raw)),
        "projected": source_files(raw["input"]["sheet_id"], sources(raw, "projected")),
        "changes": raw["change_set"]}


def recipe(payload: SheetSchemaReviewPrepareInput, originals: dict[str, bytes | None],
           issued: list[str]) -> tuple[dict[str, Any], dict[str, bytes | None], dict[str, Any]]:
    source_files(payload.sheet_id, originals)
    schema_path = f"sheets/{payload.sheet_id}/schema.json"
    raw_schema = originals[schema_path]
    if raw_schema is None:
        raise failure("missing", "현재 시트 전체 원문이 필요합니다.", 404)
    before = parse_schema(raw_schema)
    if before.digest != payload.expected_schema_digest:
        raise failure("stale", "작성 기준 시트 스키마가 바뀌었습니다. 원래 입력은 보존됩니다.", 412)
    old = {column.id: column for column in before.schema.columns}
    new = {column.id: column for column in payload.columns}
    mapping = payload.column_mapping
    if (set(mapping) - old.keys() or any(value is not None and value not in new for value in mapping.values())
            or any(key not in mapping for key in old.keys() - new.keys())):
        raise failure("mapping", "제거되는 열은 명시 매핑이 필요하며 실제 열 ID만 사용할 수 있습니다.", 422)
    effective = {key: mapping.get(key, key if key in new else None) for key in old}
    destinations = [value for value in effective.values() if value is not None]
    if len(destinations) != len(set(destinations)):
        raise failure("mapping", "여러 열의 원값을 한 열로 덮어쓰는 매핑은 허용하지 않습니다.", 422)
    if not set(new.keys() - old.keys()).issubset(set(issued)):
        raise failure("unissued_id", "새 열은 명시적으로 발급받은 고정 ID가 필요합니다.", 422)
    raw_columns = {column["id"]: column for column in before.raw["columns"]}
    after_raw = {**before.raw, "columns": [raw_columns[column.id] if old.get(column.id) == column
        else column.model_dump(mode="json") for column in payload.columns]}
    after = SheetSchema.model_validate(after_raw)
    rows: dict[str, Any] = {}
    for path, source in sorted(originals.items()):
        if path != schema_path and source is not None:
            for row_id, record in parse_rows(source, before.schema, path.rsplit("/", 1)[1][:-6]).items():
                if row_id in rows:
                    raise failure("originals", "같은 행 ID의 원문이 중복돼 있습니다.")
                rows[row_id] = record
    shape_changed = (set(old) != set(new) or any(effective[key] != key for key in old)
        or any(old[key].kind != new[key].kind for key in old.keys() & new.keys()))
    projected_rows: dict[str, dict[str, Any]] = {}
    affected, discarded = [], 0
    for row_id, record in sorted(rows.items()):
        values = {}
        for key, value in record.raw["values"].items():
            target = effective[key]
            if target is None or new[target].kind == "formula":
                discarded += 1
            else:
                values[target] = value
        for column in after.columns:
            if column.kind != "formula" and column.id not in values:
                values[column.id] = column.default
        candidate = {**record.raw, "values": values}
        try:
            validate_row(after, SheetRow.model_validate(candidate))
        except (ValueError, TypeError) as error:
            raise failure("values", "기존 값·기본값이 새 열 정의에 맞지 않아 전체 변경을 보류했습니다. 자동 변환하지 않습니다.", 422) from error
        if candidate != record.raw or shape_changed:
            affected.append(row_id)
        projected_rows[row_id] = candidate
    if discarded and not payload.allow_value_loss:
        raise failure("value_loss", "기존 저장값을 제거하는 변경입니다. 열 매핑과 제거 영향을 명시적으로 확인해 주세요.", 422)
    projected = dict(originals)
    if after_raw != before.raw:
        projected[schema_path] = pretty_json(after_raw)
    for path, source in originals.items():
        if path == schema_path or source is None:
            continue
        shard = path.rsplit("/", 1)[1][:-6]
        selected = {key: value for key, value in projected_rows.items() if row_shard(key) == shard}
        if any(projected_rows[key] != rows[key].raw for key in selected):
            projected[path] = serialize_rows(selected)
    changed = sorted(path for path in originals if projected[path] != originals[path])
    reads = [{"resource_id": payload.sheet_id, "kind": "schema", "digest": before.digest},
        *[{"resource_id": payload.sheet_id, "kind": "row", "row_id": key, "digest": record.digest}
          for key, record in sorted(rows.items())]]
    change = {"format_version": 1, "change_set_id": "changeset_" + json_digest({"sheet": payload.sheet_id, "request": payload.request_id})[:32],
        "request_id": payload.request_id, "summary": "검토한 시트 열·계산식 변경", "reason": payload.description,  # i18n-ignore: change-set summary stored in history, not a response message
        "read_set": reads, "operations": [{"op": "update_sheet_schema", "sheet_id": payload.sheet_id,
            "expected_digest": payload.expected_schema_digest, "schema": after_raw,
            "migration": {"description": payload.description, "column_mapping": mapping, "affected_row_ids": affected}}], "warnings": []}
    ChangeSet.model_validate(change)
    diff = "".join("".join(difflib.unified_diff((originals[path] or b"").decode().splitlines(keepends=True),
        (projected[path] or b"").decode().splitlines(keepends=True), fromfile=path, tofile=path)) for path in changed)
    if len(diff) > 262144 or len(diff.encode()) > 1048576:
        raise failure("size", "전체 변경 차이가 검토 표시 한도를 넘었습니다. 변경 범위를 나누어 검토해 주세요.", 413)
    base = {"before_schema": before.schema.model_dump(mode="json"), "after_schema": after.model_dump(mode="json"),
        "total_rows": len(rows), "affected_row_ids": affected, "added_column_ids": sorted(new.keys() - old.keys()),
        "removed_column_ids": sorted(old.keys() - new.keys()), "discarded_values": discarded, "changed_files": changed,
        "diff": diff, "warnings": [f"기존 저장값 {discarded}개를 명시적으로 제거합니다. 적용 전 Git 원문을 보존합니다."] if discarded else []}
    return change, projected, base


def validate_record(raw: dict[str, Any], *, project_id: str, job_id: str, scope: dict[str, Any]) -> None:
    try:
        if set(raw) != {"format_version", "project_id", "scope", "view", "input", "fingerprint", "key_hash", "issued",
                        "originals", "projected", "change_set", "actions", "apply_intent"}:
            raise ValueError("record fields")
        view = SheetSchemaReviewView.model_validate(raw["view"])
        payload = SheetSchemaReviewPrepareInput.model_validate(raw["input"])
        if (raw["format_version"] != 1 or raw["project_id"] != project_id or raw["scope"] != scope
                or view.project_id != project_id or view.id != job_id or view.sheet_id != payload.sheet_id
                or view.request_id != payload.request_id or view.expected_schema_digest != payload.expected_schema_digest
                or view.storage != scope["storage_mode"]
                or job_id != "sreview_" + json_digest({"project_id": project_id, "request_id": payload.request_id})[:32]
                or raw["fingerprint"] != prepare_fingerprint(project_id, payload)
                or not isinstance(raw["key_hash"], str) or len(raw["key_hash"]) != 64
                or not isinstance(raw["issued"], list) or len(raw["issued"]) > 256
                or len(set(raw["issued"])) != len(raw["issued"])):
            raise ValueError("fixed review identity")
        change, projected, base = recipe(payload, sources(raw), raw["issued"])
        if raw["change_set"] != change or sources(raw, "projected") != projected:
            raise ValueError("actual source projection")
        # Terminal conflicts hide their preview, while the original recipe remains signed.
        original = raw["view"]["preview"]
        if original is not None:
            preview = SheetSchemaReviewPreview.model_validate(original)
            review = {**base, "head_oid": preview.head_oid, "read_digest": preview.read_digest}
            expected = json_digest({"binding": binding(raw), "review": review})
            if preview.model_dump(mode="json") != {**review, "digest": expected} or view.preview_digest != expected:
                raise ValueError("fixed complete preview")
        if not isinstance(raw["actions"], dict) or len(raw["actions"]) > 32:
            raise ValueError("bounded original actions")
        for request_id, action in raw["actions"].items():
            decision = SheetSchemaReviewDecisionInput(request_id=request_id, expected_preview_digest=view.preview_digest)
            if (set(action) != {"fingerprint", "key_hash"} or len(action["key_hash"]) != 64
                    or action["fingerprint"] not in {json_digest({"action": verb, "job_id": job_id,
                        "input": decision.model_dump(mode="json")}) for verb in ("apply", "discard")}):
                raise ValueError("original decision identity")
        intent = raw["apply_intent"]
        if intent is not None:
            # Records written before ADR 0111 also carry their Git checkpoint plan.
            if set(intent) not in ({"request_id", "key", "fingerprint"},
                                   {"request_id", "key", "fingerprint", "checkpoint_plan"}):
                raise ValueError("durable apply intent")
            decision = SheetSchemaReviewDecisionInput(request_id=intent["request_id"], expected_preview_digest=view.preview_digest)
            if (not isinstance(intent["key"], str) or not 1 <= len(intent["key"]) <= 200
                    or intent["fingerprint"] != json_digest({"action": "apply", "job_id": job_id, "input": decision.model_dump(mode="json")})
                    or raw["actions"].get(intent["request_id"]) != {"fingerprint": intent["fingerprint"],
                        "key_hash": hashlib.sha256(intent["key"].encode()).hexdigest()}):
                raise ValueError("original apply identity")
            if "checkpoint_plan" in intent:
                validate_checkpoint_plan(intent["checkpoint_plan"], expected_head_oid=intent["checkpoint_plan"]["initial_head_oid"],
                    sheet_id=payload.sheet_id, sources=sources(raw))
            elif view.checkpoint is not None:
                raise ValueError("a legacy checkpoint requires its durable plan")
            if view.checkpoint is not None and (view.checkpoint.initial_head_oid != intent["checkpoint_plan"]["initial_head_oid"]
                    or view.checkpoint.sheet_id != payload.sheet_id
                    or [item.model_dump(mode="json") for item in view.checkpoint.files] != intent["checkpoint_plan"]["files"]):
                raise ValueError("public original checkpoint")
        if view.status == "applied" and intent is None:
            raise ValueError("applied migration requires its durable apply intent")
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as error:
        raise failure("invalid", "열 정의 검토·원문·명시 결정의 인증 연결을 확인하지 못했습니다.") from error
