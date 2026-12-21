"""Generated HTTP DTOs preserve direction, references and strict scalar contracts."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Annotated, Literal

import pytest
from gdp.api import create_app
from gdp.project_config import ProjectSettings
from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import export_contracts
from http_types import (
    ResponseSchema,
    generate_http_types,
    generate_types,
    http_schemas,
    object_schema,
)

ROOT = Path(__file__).resolve().parents[1]


def test_complete_project_backup_http_keeps_closed_jobs_and_explicit_local_restore() -> None:
    from gdp.project_backup_archive import ArchiveManifest
    from gdp.project_backup_contracts import ProjectBackupStartInput, ProjectRestoreStartInput
    from jsonschema import Draft202012Validator
    document = openapi()
    prefix = "/api/v1/projects/{project_id}/backups"
    assert set(document["paths"][prefix]) == {"get", "post"}
    assert set(document["paths"][prefix + "/{job_id}/content"]) == {"get"}
    assert set(document["paths"]["/api/v1/project-restores/{job_id}/chunks"]) == {"put"}
    assert set(document["paths"]["/api/v1/projects/{project_id}/restore/activate"]) == {"post"}
    assert set(document["paths"]["/api/v1/projects/{project_id}/restore"]) == {"get"}
    schemas = http_schemas(document)
    for name in ("ProjectBackupView", "ProjectRestoreView", "ProjectRestoreActivation", "ProjectRestoreResumeView"):
        assert schemas[name]["additionalProperties"] is False
    assert set(schemas["ProjectRestoreApplyInput"]["properties"]) == {"request_id", "expected_review_digest"}
    generated = generate_http_types(document)
    assert "export type ProjectRestoreActivation" in generated and "paused: true;" in generated
    for name, model in (("backup-start", ProjectBackupStartInput), ("restore-start", ProjectRestoreStartInput)):
        sample = json.loads((ROOT / "examples/project-backup" / (name + ".json")).read_bytes())
        model.model_validate(sample)
        schema = json.loads((ROOT / "schemas" / ("project-" + name + ".schema.json")).read_bytes())
        Draft202012Validator(schema).validate(sample)
    manifest = json.loads((ROOT / "schemas/project-backup-manifest.schema.json").read_bytes())
    assert manifest["additionalProperties"] is False
    assert manifest["$defs"]["ArchiveState"]["additionalProperties"] is False
    assert ArchiveManifest.model_fields["profile"].default == "parkd-project-backup-v1"


def openapi() -> dict[str, object]:
    return create_app(
        project_settings=ProjectSettings()
    ).openapi()


def test_actual_http_types_are_current_deterministic_and_directional() -> None:
    document = openapi()
    original = copy.deepcopy(document)
    generated = generate_http_types(document)
    assert generated == generate_http_types(document)
    assert document == original
    assert generated == (ROOT / "packages/contracts/http-types.ts").read_text(encoding="utf-8")
    assert "synced: false;" in generated
    assert "synced?:" not in generated
    assert "description?: string;" in generated
    assert "items: Array<DirectoryEntry>;" in generated
    assert "export type ParseInput" not in generated
    assert "export type HTTPValidationError" not in generated


def test_history_http_exports_keep_git_only_read_scope_and_raw_source_contract() -> None:
    from gdp.history_contracts import DocumentHistoryList
    from jsonschema import Draft202012Validator

    example = json.loads((ROOT / "examples/document-history/unborn-list.json").read_text(encoding="utf-8"))
    view = DocumentHistoryList.model_validate(example)
    assert view.head_oid is None and not view.items and view.scanned_commits == 0
    schema = json.loads((ROOT / "schemas/document-history-list.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(example)
    assert schema["additionalProperties"] is False
    document = openapi()
    prefix = "/api/v1/projects/{project_id}/documents/{document_id}/history"
    assert set(document["paths"][prefix]) == {"get"}
    assert set(document["paths"][prefix + "/{commit_oid}"]) == {"get"}
    schemas = http_schemas(document)
    for name in ("DocumentHistoryList", "DocumentHistoryDetail"):
        assert schemas[name]["additionalProperties"] is False
    generated = generate_http_types(document)
    assert 'scope: "first_parent";' in generated
    assert "head_oid: string | null;" in generated
    assert "raw_diff: string;" in generated
    assert "max_blocks_per_document: 2000;" in generated


def test_history_revert_http_keeps_server_owned_body_and_closed_explicit_decisions() -> None:
    document = openapi()
    prefix = "/api/v1/projects/{project_id}"
    prepare = document["paths"][prefix + "/documents/{document_id}/history-reverts"]
    assert set(prepare) == {"get", "post"}
    assert set(document["paths"][prefix + "/history-reverts/{job_id}"]) == {"get"}
    for action in ("apply", "discard"):
        assert set(document["paths"][prefix + "/history-reverts/{job_id}/" + action]) == {"post"}
    schemas = http_schemas(document)
    assert set(schemas["BlockHistoryRevertPrepareInput"]["required"]) == {
        "request_id", "head_oid", "commit_oid", "block_id", "expected_document_digest",
    }
    decision = schemas["BlockHistoryRevertDecisionInput"]
    assert decision["additionalProperties"] is False
    assert set(decision["properties"]) == {"request_id", "expected_preview_digest"}
    view = schemas["BlockHistoryRevertView"]
    assert view["additionalProperties"] is False
    assert {"checkpoint_status", "checkpoint", "receipt", "error", "preview"}.issubset(view["required"])
    generated = generate_http_types(document)
    assert "export type BlockHistoryRevertPrepareResponse" in generated
    assert 'provider: "none";' in generated and "model_invoked: false;" in generated
    assert "current_source: string;" in generated and "projected_source: string;" in generated


def test_media_history_revert_http_closes_reference_authority_and_validates_examples() -> None:
    from gdp.media_history_revert_contracts import (
        MediaHistoryRevertDecisionInput,
        MediaHistoryRevertPrepareInput,
        MediaHistoryRevertUnavailable,
    )
    from jsonschema import Draft202012Validator

    document = openapi()
    prefix = "/api/v1/projects/{project_id}"
    path = prefix + "/documents/{document_id}/media-history-reverts"
    assert set(document["paths"][path]) == {"get", "post"}
    assert set(document["paths"][path + "/observation"]) == {"get"}
    assert set(document["paths"][prefix + "/media-history-reverts/{job_id}"]) == {"get"}
    for action in ("apply", "discard"):
        assert set(document["paths"][prefix + "/media-history-reverts/{job_id}/" + action]) == {"post"}
    schemas = http_schemas(document)
    observed = schemas["MediaHistoryRevertObservation"]
    assert observed["additionalProperties"] is False
    assert set(observed["properties"]) == {"project_id", "document_id", "digest"}
    prepare = schemas["MediaHistoryRevertPrepareInput"]
    assert prepare["additionalProperties"] is False
    assert set(prepare["properties"]) == {
        "request_id", "head_oid", "commit_oid", "block_id", "asset_id", "expected_document_digest",
    }
    decision = schemas["MediaHistoryRevertDecisionInput"]
    assert decision["additionalProperties"] is False
    assert set(decision["properties"]) == {"request_id", "expected_preview_digest"}
    for name, model, schema_name in (
        ("prepare", MediaHistoryRevertPrepareInput, "media-history-revert-prepare"),
        ("decision", MediaHistoryRevertDecisionInput, "media-history-revert-decision"),
        ("unavailable", MediaHistoryRevertUnavailable, "media-history-revert-prepare-result"),
    ):
        example = json.loads((ROOT / "examples/media-history-revert" / f"{name}.json").read_text(encoding="utf-8"))
        model.model_validate(example)
        schema = json.loads((ROOT / "schemas" / f"{schema_name}.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator(schema).validate(example)
    generated = generate_http_types(document)
    assert "export type MediaHistoryRevertPrepareResponse" in generated
    assert 'kind: "deterministic_media_history_revert";' in generated
    assert "historical_before_asset: AssetHistoryVersion;" in generated
    assert "target_asset: Asset;" in generated


def test_document_export_http_is_raw_md_get_only_and_info_example_matches_exact_bytes() -> None:
    import hashlib

    from gdp.codec import parse_document
    from gdp.document_export_contracts import DocumentExportInfo
    from jsonschema import Draft202012Validator

    document = openapi()
    path = "/api/v1/projects/{project_id}/documents/{document_id}/export"
    assert set(document["paths"][path]) == {"get"}
    route = document["paths"][path]["get"]
    assert "requestBody" not in route
    assert {item["name"] for item in route["parameters"]} == {"project_id", "document_id"}
    assert "text/markdown" in route["responses"]["200"]["content"]
    assert "application/json" not in route["responses"]["200"]["content"]
    payload = json.loads((ROOT / "examples/document-export/info.json").read_text(encoding="utf-8"))
    info = DocumentExportInfo.model_validate(payload)
    assert info.model_dump(mode="json") == payload
    schema = json.loads((ROOT / "schemas/document-export-info.schema.json").read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    Draft202012Validator(schema).validate(payload)
    raw = (ROOT / "examples/document-export/document.md").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw and not raw.endswith(b"\n")
    assert info.size_bytes == len(raw) and info.sha256 == hashlib.sha256(raw).hexdigest()
    parsed = parse_document(raw, allow_tables=True)
    assert parsed.metadata["id"] == info.document_id and parsed.to_bytes() == raw
    assert b"raw HTML" in raw and b"asset=asset_example" in raw and b"sheet=sheet_monsters" in raw
    assert "export type DocumentExportInfo" not in generate_http_types(document)


def test_document_import_http_keeps_raw_mutation_private_and_validates_source_examples() -> None:
    import hashlib

    from gdp.document_import_contracts import (
        DocumentImportDecisionInput,
        DocumentImportPrepareInput,
        DocumentImportSourceView,
    )
    from jsonschema import Draft202012Validator

    document = openapi()
    prefix = '/api/v1/projects/{project_id}/document-imports'
    for suffix, methods in (('', {'get', 'post'}), ('/sources', {'get', 'post'}),
                            ('/sources/{source_id}', {'get'}), ('/sources/{source_id}/content', {'get'}),
                            ('/{job_id}', {'get'}), ('/{job_id}/apply', {'post'}), ('/{job_id}/discard', {'post'}),
                            ('/targets', {'get'})):
        assert set(document['paths'][prefix + suffix]) == methods
    schemas = http_schemas(document)
    prepare = schemas['DocumentImportPrepareInput']
    assert prepare['additionalProperties'] is False
    assert set(prepare['properties']) == {'request_id', 'source_id', 'expected_source_sha256', 'mode',
        'target_document_id', 'title', 'module', 'status'}
    decision = schemas['DocumentImportDecisionInput']
    assert decision['additionalProperties'] is False
    assert set(decision['properties']) == {'request_id', 'expected_preview_digest'}
    for name, model in (('source', DocumentImportSourceView), ('prepare', DocumentImportPrepareInput), ('decision', DocumentImportDecisionInput)):
        payload = json.loads((ROOT / 'examples/document-import' / (name + '.json')).read_text(encoding='utf-8'))
        model.model_validate(payload)
        schema = json.loads((ROOT / 'schemas' / ('document-import-' + name + '.schema.json')).read_text(encoding='utf-8'))
        Draft202012Validator(schema).validate(payload)
        assert schema['additionalProperties'] is False
    raw = (ROOT / 'examples/document-import/document.md').read_bytes()
    source = DocumentImportSourceView.model_validate_json((ROOT / 'examples/document-import/source.json').read_text(encoding='utf-8'))
    assert raw.startswith(b'\xef\xbb\xbf') and b'\r\n' in raw and not raw.endswith(b'\n')
    assert source.sha256 == hashlib.sha256(raw).hexdigest() and source.size_bytes == len(raw)
    assert '<unknown' in raw.decode('utf-8-sig') and '001' in raw.decode('utf-8-sig')
    generated = generate_http_types(document)
    for name in ('DocumentImportSourceView', 'DocumentImportPrepareInput', 'DocumentImportDecisionInput', 'DocumentImportView'):
        assert 'export type ' + name + ' ' in generated
    assert 'source_base64' not in generated


def test_sheet_import_http_preserves_original_sources_and_closes_mapping_and_decision_authority() -> None:
    import csv
    import hashlib
    import io

    from gdp.sheet_import_contracts import (
        SheetImportDecisionInput,
        SheetImportPrepareInput,
        SheetImportSourceView,
    )
    from jsonschema import Draft202012Validator

    document = openapi()
    prefix = '/api/v1/projects/{project_id}/sheet-imports'
    for suffix, methods in (('', {'get', 'post'}), ('/sources', {'get', 'post'}),
                            ('/sources/{source_id}', {'get'}), ('/sources/{source_id}/content', {'get'}),
                            ('/{job_id}', {'get'}), ('/{job_id}/apply', {'post'}), ('/{job_id}/discard', {'post'}),
                            ('/targets', {'get'})):
        assert set(document['paths'][prefix + suffix]) == methods
    schemas = http_schemas(document)
    prepare = schemas['SheetImportPrepareInput']
    assert prepare['additionalProperties'] is False
    assert set(prepare['properties']) == {'request_id', 'source_id', 'expected_source_sha256', 'mode',
        'target_sheet_id', 'has_header', 'columns', 'row_id_position', 'title', 'module'}
    decision = schemas['SheetImportDecisionInput']
    assert decision['additionalProperties'] is False
    assert set(decision['properties']) == {'request_id', 'expected_preview_digest'}
    for name, model in (('source', SheetImportSourceView), ('prepare', SheetImportPrepareInput), ('decision', SheetImportDecisionInput)):
        payload = json.loads((ROOT / 'examples/sheet-import' / (name + '.json')).read_text(encoding='utf-8'))
        model.model_validate(payload)
        schema = json.loads((ROOT / 'schemas' / ('sheet-import-' + name + '.schema.json')).read_text(encoding='utf-8'))
        Draft202012Validator(schema).validate(payload)
        assert schema['additionalProperties'] is False
    raw = (ROOT / 'examples/sheet-import/data.csv').read_bytes()
    source = SheetImportSourceView.model_validate_json((ROOT / 'examples/sheet-import/source.json').read_text(encoding='utf-8'))
    assert raw.startswith(b'\xef\xbb\xbf') and b'\r\n' in raw
    assert source.sha256 == hashlib.sha256(raw).hexdigest() and source.size_bytes == len(raw)
    rows = list(csv.reader(io.StringIO(raw.decode('utf-8-sig'), newline='')))
    assert rows[1] == ['001', '두 줄\n원문'] and rows[2][1] == '\\N'
    assert rows[3][1] == '=1+1' and rows[4] == ["'004", ''] and rows[5][1] == '1234567890123456'
    generated = generate_http_types(document)
    for name in ('SheetImportSourceView', 'SheetImportPrepareInput', 'SheetImportDecisionInput', 'SheetImportView'):
        assert 'export type ' + name + ' ' in generated


def test_sheet_export_http_is_binary_get_only_and_manifest_example_preserves_mapping() -> None:
    import csv
    import hashlib
    import io

    from gdp.sheet_export_contracts import SheetExportManifest
    from jsonschema import Draft202012Validator

    document = openapi()
    path = "/api/v1/projects/{project_id}/sheets/{sheet_id}/export"
    assert set(document["paths"][path]) == {"get"}
    route = document["paths"][path]["get"]
    assert "requestBody" not in route
    assert {item["name"] for item in route["parameters"]} == {"project_id", "sheet_id", "format"}
    assert "application/zip" in route["responses"]["200"]["content"]
    payload = json.loads((ROOT / "examples/sheet-export/manifest.json").read_text(encoding="utf-8"))
    manifest = SheetExportManifest.model_validate(payload)
    assert manifest.model_dump(mode="json") == payload
    schema = json.loads((ROOT / "schemas/sheet-export-manifest.schema.json").read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    Draft202012Validator(schema).validate(payload)
    data = (ROOT / "examples/sheet-export/data.csv").read_bytes()
    assert data.startswith(b"\xef\xbb\xbf") and hashlib.sha256(data).hexdigest() == manifest.data_sha256
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline="")))
    assert len(rows) == manifest.row_count + 1
    assert rows[0] == ["'row_id", "'status", *("'" + column.label for column in manifest.columns)]
    raw_schema = json.loads(manifest.schema_source)
    assert [item.column_id for item in manifest.columns] == [item["id"] for item in raw_schema["columns"] if item["kind"] != "formula"]
    assert manifest.profile.null_token == "\\N" and manifest.row_order == "row_id"
    assert "export type SheetExportManifest" not in generate_http_types(document)


def test_project_diagnostics_http_is_get_only_closed_and_export_omits_private_fields() -> None:
    from gdp.project_diagnostics_contracts import ProjectDiagnosticsExport, ProjectDiagnosticsView
    from jsonschema import Draft202012Validator

    document = openapi()
    prefix = "/api/v1/projects/{project_id}/diagnostics"
    for suffix in ("", "/export"):
        assert set(document["paths"][prefix + suffix]) == {"get"}
        route = document["paths"][prefix + suffix]["get"]
        assert "requestBody" not in route
        assert {item["name"] for item in route["parameters"]} == {"project_id"}
    schemas = http_schemas(document)
    for name in ("ProjectDiagnosticsView", "ProjectDiagnosticsExport", "DiagnosticsStorage", "DiagnosticsExportGit", "DiagnosticsExportSource"):
        assert schemas[name]["additionalProperties"] is False
    assert "project_path" not in schemas["ProjectDiagnosticsExport"]["properties"]
    assert "branch" not in schemas["DiagnosticsExportGit"]["properties"]
    assert "issues" not in schemas["DiagnosticsExportSource"]["properties"]
    for example, model, schema_name in (("uninitialized", ProjectDiagnosticsView, "view"), ("export", ProjectDiagnosticsExport, "export")):
        payload = json.loads((ROOT / "examples/project-diagnostics" / f"{example}.json").read_text(encoding="utf-8"))
        assert model.model_validate(payload).model_dump(mode="json") == payload
        schema = json.loads((ROOT / "schemas" / f"project-diagnostics-{schema_name}.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator(schema).validate(payload)
    generated = generate_http_types(document)
    assert "export type ProjectDiagnosticsView" in generated
    assert "export type ProjectDiagnosticsExport" in generated
    assert 'ai_execution: "unverified";' in generated
    assert 'conflict_scope: "pending_paths";' in generated


def test_sheet_history_http_keeps_closed_get_only_git_source_and_typed_presence() -> None:
    from gdp.sheet_history_contracts import SheetHistoryList
    from jsonschema import Draft202012Validator

    example = json.loads((ROOT / "examples/sheet-history/unborn-list.json").read_text(encoding="utf-8"))
    view = SheetHistoryList.model_validate(example)
    assert view.head_oid is None and view.scanned_commits == 0 and not view.items
    schema = json.loads((ROOT / "schemas/sheet-history-list.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(example)
    document = openapi()
    prefix = "/api/v1/projects/{project_id}/sheets/{sheet_id}/history"
    assert set(document["paths"][prefix]) == {"get"}
    assert set(document["paths"][prefix + "/{commit_oid}"]) == {"get"}
    schemas = http_schemas(document)
    for name in ("SheetHistoryList", "SheetHistoryDetail", "SheetHistoryVersion", "SheetHistoryCellSide"):
        assert schemas[name]["additionalProperties"] is False
    side = schemas["SheetHistoryCellSide"]
    assert set(side["required"]) == {"present", "value", "column_kind", "column_label"}
    generated = generate_http_types(document)
    assert "export type SheetHistoryDetail" in generated
    assert "schema_file: SheetHistoryFile;" in generated
    assert "cell_changes: Array<SheetHistoryCellChange>;" in generated


def test_serialization_requires_default_fields_without_changing_input_schema() -> None:
    class Sample(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: int = 1
        nullable: str | None = None

    request = Sample.model_json_schema()
    response = Sample.model_json_schema(mode="serialization", schema_generator=ResponseSchema)
    assert "value?: number;" in generate_types({"Sample": request})
    assert "nullable?: string | null;" in generate_types({"Sample": request})
    assert "value: number;" in generate_types({"Sample": response})
    assert "nullable: string | null;" in generate_types({"Sample": response})
    assert Sample.model_json_schema() == request
    assert Sample().model_dump() == {"value": 1, "nullable": None}


def test_shared_nested_input_defaults_survive_response_serialization(monkeypatch: pytest.MonkeyPatch) -> None:
    import http_types

    class Shared(BaseModel):
        model_config = ConfigDict(extra="forbid")
        count: int = 1

    class SampleInput(BaseModel):
        model_config = ConfigDict(extra="forbid")
        child: Shared

    class SampleOutput(BaseModel):
        model_config = ConfigDict(extra="forbid")
        child: Shared

    input_schema = SampleInput.model_json_schema(ref_template="#/components/schemas/{model}")
    definitions = input_schema.pop("$defs")
    document = {"components": {"schemas": {**definitions, "SampleInput": input_schema}}, "paths": {
        "/api/v1/samples": {"post": {
            "requestBody": {"schema": {"$ref": "#/components/schemas/SampleInput"}},
            "responses": {"200": {"schema": {"$ref": "#/components/schemas/SampleOutput"}}},
        }},
    }}
    monkeypatch.setattr(http_types, "RESPONSE_MODELS", (SampleOutput,))
    before = copy.deepcopy(document)
    generated = generate_http_types(document)
    assert "child: Shared;" in generated
    assert "child: SharedOutput;" in generated
    assert "count?: number;" in generated and "count: number;" in generated
    assert document == before


def test_fastapi_direction_names_and_key_patterns_are_preserved() -> None:
    from http_types import component_name, rewrite_references

    assert component_name("SheetSchema-Input") == "SheetSchema"
    assert component_name("SheetSchema-Output") == "SheetSchemaOutput"
    with pytest.raises(ValueError):
        component_name("invented-name")
    renamed = rewrite_references({"$ref": "#/components/schemas/SheetSchema-Input"}, {})
    assert renamed == {"$ref": "#/components/schemas/SheetSchema"}
    generated = generate_types({"Values": {"type": "object", "propertyNames": {"pattern": "^col_"}, "additionalProperties": {"type": "string"}}})
    assert "{ [key: string]: string }" in generated
    with pytest.raises(ValueError):
        generate_types({"Values": {"type": "object", "propertyNames": {"enum": ["col_one"]}, "additionalProperties": {"type": "string"}}})
    pattern = generate_types({"Values": {"type": "object", "patternProperties": {"^col_[a-z]+$": {"type": "integer"}}}})
    assert "{ [key: string]: number }" in pattern
    with pytest.raises(ValueError):
        generate_types({"Values": {"type": "object", "patternProperties": {"a": {"type": "integer"}}}})


@pytest.mark.parametrize("independent_root", [False, True])
def test_response_output_alias_cannot_overwrite_an_independent_model(
    monkeypatch: pytest.MonkeyPatch, independent_root: bool,
) -> None:
    import http_types

    class Shared(BaseModel):
        model_config = ConfigDict(extra="forbid")
        count: int = 1

    class SharedOutput(BaseModel):
        model_config = ConfigDict(extra="forbid")
        label: str

    class SampleInput(BaseModel):
        model_config = ConfigDict(extra="forbid")
        child: Shared

    class Result(BaseModel):
        model_config = ConfigDict(extra="forbid")
        child: Shared
        independent: SharedOutput

    request_schema = SampleInput.model_json_schema(ref_template="#/components/schemas/{model}")
    response_schema = Result.model_json_schema(ref_template="#/components/schemas/{model}")
    components = {
        **request_schema.pop("$defs"), **response_schema.pop("$defs"),
        "SampleInput": request_schema, "Result": response_schema,
    }
    responses = {"200": {"schema": {"$ref": "#/components/schemas/Result"}}}
    if independent_root:
        responses["201"] = {"schema": {"$ref": "#/components/schemas/SharedOutput"}}
    document = {"components": {"schemas": components}, "paths": {
        "/api/v1/samples": {"post": {
            "requestBody": {"schema": {"$ref": "#/components/schemas/SampleInput"}},
            "responses": responses,
        }},
    }}
    monkeypatch.setattr(http_types, "RESPONSE_MODELS", (Result, SharedOutput))
    before = copy.deepcopy(document)
    with pytest.raises(ValueError, match="alias collides"):
        generate_http_types(document)
    assert document == before


def test_sheet_query_fixture_and_export_keep_the_actual_new_contract() -> None:
    from gdp.sheet_query import SheetQueryInput

    query = json.loads((ROOT / "examples/queries/monsters.json").read_text())
    parsed = SheetQueryInput.model_validate(query)
    assert parsed.limit == 100 and parsed.where is not None
    assert parsed.order_by[0].column_id == "col_drop_rate"
    assert json.loads((ROOT / "schemas/sheet-query.schema.json").read_text()) == {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        **SheetQueryInput.model_json_schema(),
    }


def test_saved_view_fixture_matches_document_reference_schema_and_query() -> None:
    from gdp.codec import parse_document
    from gdp.contracts import SheetSchema, View
    from gdp.view_query import validated_view_query
    from jsonschema import Draft202012Validator

    fixture = json.loads((ROOT / "examples/views/view_monsters.json").read_text())
    model = View.model_validate(fixture)
    schema = View.model_json_schema()
    Draft202012Validator(schema).validate(fixture)
    assert json.loads((ROOT / "schemas/saved-view.schema.json").read_text()) == {
        "$schema": "https://json-schema.org/draft/2020-12/schema", **schema,
    }
    document = parse_document((ROOT / "examples/documents/reference.md").read_bytes())
    reference = next(block for block in document.blocks if block.kind == "gd-sheet")
    assert reference.attrs["view"] == model.id
    assert reference.attrs["sheet"] == model.sheet_id
    sheet = SheetSchema.model_validate_json(
        (ROOT / "examples/sheets/sheet_monsters/schema.json").read_bytes()
    )
    query = validated_view_query(model, sheet)
    assert query.columns == model.visible_columns
    assert query.order_by[0].column_id == "col_hp"
    assert query.where is not None


def test_search_and_resolve_fixtures_match_independent_contracts_and_original_locations() -> None:
    from gdp.search_contracts import ResolveInput, SearchInput
    from gdp.sheet_codec import parse_rows, parse_schema
    from jsonschema import Draft202012Validator

    root = Path(__file__).resolve().parents[1]
    for name, model, fixture in (
        ("project-search", SearchInput, "search-monsters.json"),
        ("reference-resolve", ResolveInput, "resolve-monster-cell.json"),
    ):
        value = json.loads((root / "examples/search" / fixture).read_text())
        model.model_validate(value)
        exported = json.loads((root / "schemas" / f"{name}.schema.json").read_text())
        Draft202012Validator(exported).validate(value)
    reference = ResolveInput.model_validate_json((root / "examples/search/resolve-monster-cell.json").read_text()).reference
    schema = parse_schema((root / "examples/sheets/sheet_monsters/schema.json").read_bytes()).schema
    assert reference.resource_id == schema.id
    assert reference.column_id in {column.id for column in schema.columns}
    rows = {}
    for source in (root / "examples/sheets/sheet_monsters/rows").glob("*.jsonl"):
        rows.update(parse_rows(source.read_bytes(), schema, source.stem))
    assert reference.row_id in rows
    assert reference.digest_scope == "row"


def test_closed_objects_literals_nullable_arrays_and_references() -> None:
    schemas: dict[str, object] = {
        "Entry": {
            "type": "object",
            "additionalProperties": False,
            "required": ["choice", "fixed"],
            "properties": {
                "choice": {"type": "string", "enum": ["table", "gallery"]},
                "fixed": {"type": "boolean", "const": False},
                "label-name": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            },
        },
        "Page": {
            "type": "object",
            "additionalProperties": False,
            "required": ["items"],
            "properties": {
                "items": {"type": "array", "items": {"$ref": "#/components/schemas/Entry"}}
            },
        },
    }
    generated = generate_types(schemas)
    assert 'choice: "table" | "gallery";' in generated
    assert "fixed: false;" in generated
    assert '"label-name"?: string | null;' in generated
    assert "items: Array<Entry>;" in generated
    assert generated == generate_types(dict(reversed(list(schemas.items()))))


def test_recursive_json_maps_use_a_typescript_index_signature() -> None:
    generated = generate_types({
        "Json": {"anyOf": [
            {"type": "string"},
            {"type": "array", "items": {"$ref": "#/components/schemas/Json"}},
            {"type": "object", "additionalProperties": {"$ref": "#/components/schemas/Json"}},
        ]},
    })
    assert generated.endswith("export type Json = string | Array<Json> | { [key: string]: Json };\n")


def tagged_schemas() -> dict[str, object]:
    class Text(BaseModel):
        model_config = ConfigDict(extra="forbid")
        op: Literal["text"]
        value: str

    class Count(BaseModel):
        model_config = ConfigDict(extra="forbid")
        op: Literal["count", "total"]
        value: int

    class Choice(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: Annotated[Text | Count, Field(discriminator="op")]

    schema = Choice.model_json_schema(ref_template="#/components/schemas/{model}")
    definitions = object_schema(schema.pop("$defs"))
    return {**definitions, "Choice": schema}


def test_local_discriminated_objects_generate_exact_typed_unions() -> None:
    schemas = tagged_schemas()
    generated = generate_types(schemas)
    assert "value: Text | Count;" in generated
    assert 'op: "count" | "total";' in generated
    assert "value: number;" in generated
    assert generated == generate_types(dict(reversed(list(schemas.items()))))


@pytest.mark.parametrize("invalid", ["numeric_bool", "duplicate_bool", "wrong_mapping"])
def test_boolean_history_prepare_discriminator_rejects_widening(invalid: str) -> None:
    schemas = http_schemas(openapi())
    unavailable = object_schema(schemas["BlockHistoryRevertUnavailable"])
    tag = object_schema(object_schema(unavailable["properties"])["available"])
    if invalid == "numeric_bool":
        tag["const"] = 0
    elif invalid == "duplicate_bool":
        tag["const"] = True
    else:
        union = object_schema(schemas["BlockHistoryRevertPrepareResponse"])
        object_schema(union["discriminator"])["mapping"] = {"false": "#/components/schemas/BlockHistoryRevertUnavailable"}
    with pytest.raises(ValueError):
        generate_types(schemas)


@pytest.mark.parametrize("invalid", ["missing_tag", "duplicate_tag", "missing_mapping", "external_variant", "open_object"])
def test_discriminator_errors_fail_instead_of_widening(invalid: str) -> None:
    schemas = tagged_schemas()
    text = object_schema(schemas["Text"])
    count = object_schema(schemas["Count"])
    union = object_schema(object_schema(schemas["Choice"])["properties"])["value"]
    value = object_schema(union)
    if invalid == "missing_tag":
        text["required"] = ["value"]
    elif invalid == "duplicate_tag":
        object_schema(count["properties"])["op"] = {"type": "string", "const": "text"}
    elif invalid == "missing_mapping":
        object_schema(value["discriminator"])["mapping"] = {}
    elif invalid == "external_variant":
        value["oneOf"] = [{"$ref": "https://example.invalid/Text"}]
    else:
        text["additionalProperties"] = True
    with pytest.raises(ValueError):
        generate_types(schemas)


@pytest.mark.parametrize(
    "schema",
    [
        {},
        {"type": "object"},
        {"type": "array"},
        {"allOf": [{"type": "string"}]},
        {"oneOf": [{"type": "string"}, {"type": "integer"}]},
        {"type": "string", "not": {"const": "secret"}},
        {"$ref": "https://example.invalid/schema.json"},
        {"$ref": "#/components/schemas/Missing"},
        {"enum": [{"nested": "unsupported"}]},
        {"type": "array", "items": {}, "prefixItems": []},
    ],
)
def test_unsupported_schemas_fail_instead_of_widening(schema: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        generate_types({"Unsupported": schema})


def test_request_and_response_component_aliasing_is_rejected() -> None:
    document = openapi()
    # Supplying one named component in both directions needs an explicit naming policy.
    document["paths"] = {
        "/api/v1/example": {
            "post": {
                "requestBody": {"schema": {"$ref": "#/components/schemas/ProjectView"}},
                "responses": {"200": {"schema": {"$ref": "#/components/schemas/ProjectView"}}},
            }
        }
    }
    with pytest.raises(ValueError, match="distinct HTTP type names"):
        http_schemas(document)


def test_export_check_detects_types_only_drift_without_rewriting_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(export_contracts, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["scripts/export_contracts.py"])
    assert export_contracts.main() == 0
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    assert before
    types = tmp_path / "packages/contracts/http-types.ts"
    types.write_text(types.read_text() + "// stale generated types\n")
    monkeypatch.setattr(sys, "argv", ["scripts/export_contracts.py", "--check"])
    assert export_contracts.main() == 1
    assert "Contract drift: packages/contracts/http-types.ts" in capsys.readouterr().out
    assert {path: path.read_bytes() for path in tmp_path.rglob("*.json")} == before
    assert types.read_text().endswith("// stale generated types\n")
    assert json.loads((tmp_path / "packages/contracts/openapi.json").read_text()) == openapi()


@pytest.mark.parametrize("existing", [False, True])
def test_unsupported_http_schema_preserves_all_export_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    monkeypatch.setattr(export_contracts, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["scripts/export_contracts.py"])
    if existing:
        assert export_contracts.main() == 0
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    document = openapi()
    components = object_schema(object_schema(document["components"])["schemas"])
    properties = object_schema(object_schema(components["CreateProject"])["properties"])
    properties["name"] = {"oneOf": [{"type": "string"}, {"type": "integer"}]}

    class App:
        def openapi(self) -> dict[str, object]:
            return document

    def app(**kwargs: object) -> App:
        return App()

    monkeypatch.setattr(export_contracts, "create_app", app)
    with pytest.raises(ValueError, match="Unsupported HTTP schema keywords: oneOf"):
        export_contracts.main()
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before
