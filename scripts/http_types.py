"""Generate directional TypeScript contracts for the implemented HTTP API."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import cast

from gdp.project_contracts import DirectoryList, ProjectConfig, ProjectList, ProjectView
from gdp.agent_guidance import AgentGuidance
from gdp.assets import AssetView, MediaCapabilities, MediaMutationResult, MediaUpload
from gdp.sheet_api import SheetMutationResult, SheetRowView, SheetRowsPage, SheetSchemaView
from gdp.sheet_query import SheetQueryResult
from gdp.view_api import SavedView, ViewList, ViewMutationResult
from gdp.view_query import ViewQueryResult
from gdp.search_contracts import ResolveResult, SearchResult, SearchRebuildResult
from gdp.reference_contracts import ReferenceQueryResult
from gdp.base_world import BaseWorldView
from gdp.project_structure import ProjectStructure
from gdp.recent_changes import RecentChanges
from gdp.resource_history import ResourceHistory
from gdp.document_file_names import FileNamesPreview
from gdp.git_changes import GitCommitDetail, GitCommitResult, GitFileDiff, GitLog, GitWorkingChanges
from gdp.history_contracts import DocumentHistoryList, DocumentHistoryDetail
from gdp.sheet_history_contracts import SheetHistoryList, SheetHistoryDetail
from gdp.block_history_revert_contracts import BlockHistoryRevertView, BlockHistoryRevertPrepareResponse
from gdp.cell_history_revert_contracts import CellHistoryRevertView, CellHistoryRevertPrepareResponse
from gdp.asset_history_contracts import AssetHistoryList, AssetHistoryDetail
from gdp.media_history_revert_contracts import MediaHistoryRevertView, MediaHistoryRevertPrepareResponse, MediaHistoryRevertObservation
from gdp.project_diagnostics_contracts import ProjectDiagnosticsView, ProjectDiagnosticsExport
from gdp.sheet_import_contracts import SheetImportSourceView, SheetImportTargets, SheetImportView
from gdp.document_import_contracts import DocumentImportSourceView, DocumentImportTargets, DocumentImportView
from gdp.project_backup_contracts import ProjectBackupView, ProjectRestoreView, ProjectRestoreActivation, ProjectRestoreResumeView
from gdp.sheet_schema_review_contracts import SheetSchemaReviewView, SheetSchemaReviewList
from gdp.workspace_api import DocumentOpenSnapshot, FileNamesResult, LocalContributorView, ProjectNameView, ResourceList
from gdp.git_message_search_contracts import GitMessageSearchResult, GitMessageSourceView
from gdp.summary_contracts import SummaryView
from gdp.workspace_status_contracts import WorkspaceStatusSnapshot, WorkspaceEvent
from pydantic import BaseModel
from pydantic.json_schema import GenerateJsonSchema
from pydantic_core import core_schema

REFERENCE = "#/components/schemas/"
IDENTIFIER = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*\Z")
ANNOTATIONS = {
    "title",
    "description",
    "default",
    "examples",
    "deprecated",
    "readOnly",
    "writeOnly",
    "$schema",
    "$id",
    "minLength",
    "maxLength",
    "pattern",
    "format",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
}
STRUCTURE = {
    "$ref",
    "type",
    "enum",
    "const",
    "anyOf",
    "oneOf",
    "discriminator",
    "items",
    "properties",
    "required",
    "additionalProperties",
    "propertyNames",
    "patternProperties",
}
RESPONSE_MODELS: tuple[type[BaseModel], ...] = (
    AgentGuidance,
    GitMessageSearchResult,
    GitMessageSourceView,
    SummaryView,
    WorkspaceStatusSnapshot,
    WorkspaceEvent,
    ProjectBackupView,
    ProjectRestoreView,
    ProjectRestoreActivation,
    ProjectRestoreResumeView,
    DocumentImportSourceView,
    DocumentImportTargets,
    DocumentImportView,
    SheetImportSourceView,
    SheetImportTargets,
    SheetImportView,
    DirectoryList,
    ProjectConfig,
    ProjectList,
    ProjectView,
    ResourceList,
    DocumentOpenSnapshot,
    LocalContributorView,
    ProjectNameView,
    AssetView,
    MediaCapabilities,
    MediaMutationResult,
    MediaUpload,
    SheetSchemaView,
    SheetRowsPage,
    SheetRowView,
    SheetMutationResult,
    SheetQueryResult,
    SavedView,
    ViewList,
    ViewMutationResult,
    ViewQueryResult,
    SearchResult,
    ReferenceQueryResult,
    ProjectStructure,
    BaseWorldView,
    RecentChanges,
    ResourceHistory,
    FileNamesPreview, FileNamesResult,
    GitWorkingChanges, GitFileDiff, GitCommitResult, GitLog, GitCommitDetail,
    SearchRebuildResult,
    ResolveResult,
    DocumentHistoryList,
    DocumentHistoryDetail,
    SheetHistoryList,
    SheetHistoryDetail,
    BlockHistoryRevertView,
    BlockHistoryRevertPrepareResponse,
    CellHistoryRevertView,
    CellHistoryRevertPrepareResponse,
    AssetHistoryList,
    AssetHistoryDetail,
    MediaHistoryRevertView,
    MediaHistoryRevertPrepareResponse,
    MediaHistoryRevertObservation,
    ProjectDiagnosticsView,
    ProjectDiagnosticsExport,
    SheetSchemaReviewView,
    SheetSchemaReviewList,
)


class ResponseSchema(GenerateJsonSchema):
    """Default model fields are present in these API responses, not optional input."""

    def field_is_required(
        self,
        field: core_schema.ModelField | core_schema.DataclassField | core_schema.TypedDictField,
        total: bool,
    ) -> bool:
        if self.mode == "serialization" and field["type"] != "typed-dict-field":
            return field.get("serialization_exclude_if") is None
        return super().field_is_required(field, total)


def object_schema(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError("Expected an HTTP schema object.")
    return cast(dict[str, object], value)


def reference_name(value: object) -> str:
    if not isinstance(value, str) or not value.startswith(REFERENCE):
        raise ValueError("Only local OpenAPI component references are supported.")
    name = value.removeprefix(REFERENCE)
    if not IDENTIFIER.fullmatch(name):
        raise ValueError(f"Unsupported TypeScript component name: {name}")
    return name


def references(value: object) -> set[str]:
    if isinstance(value, dict):
        result = {reference_name(value["$ref"])} if "$ref" in value else set()
        for child in value.values():
            result.update(references(child))
        return result
    if isinstance(value, list):
        return set().union(*(references(child) for child in value))
    return set()


def component_name(name: str) -> str:
    """Normalize only FastAPI's explicit input/output suffixes."""
    if IDENTIFIER.fullmatch(name):
        return name
    match = re.fullmatch(r"([A-Za-z_$][A-Za-z0-9_$]*)-(Input|Output)", name)
    if match:
        return match[1] + ("Output" if match[2] == "Output" else "")
    raise ValueError(f"Unsupported TypeScript component name: {name}")


def rewrite_references(value: object, names: Mapping[str, str]) -> object:
    if isinstance(value, list):
        return [rewrite_references(item, names) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: rewrite_references(item, names) for key, item in value.items()}
    if "$ref" in value:
        reference = value["$ref"]
        if not isinstance(reference, str) or not reference.startswith(REFERENCE):
            raise ValueError("Only local OpenAPI component references are supported.")
        name = reference.removeprefix(REFERENCE)
        result["$ref"] = REFERENCE + names.get(name, component_name(name))
    discriminator = result.get("discriminator")
    if isinstance(discriminator, dict) and isinstance(discriminator.get("mapping"), dict):
        rewritten = {}
        for tag, reference in discriminator["mapping"].items():
            if not isinstance(reference, str) or not reference.startswith(REFERENCE):
                raise ValueError("Only local discriminator references are supported.")
            name = reference.removeprefix(REFERENCE)
            rewritten[tag] = REFERENCE + names.get(name, component_name(name))
        discriminator["mapping"] = rewritten
    return result


def http_schemas(openapi: Mapping[str, object]) -> dict[str, object]:
    """Select named HTTP inputs and serialize response contracts in their own direction."""
    raw_components = object_schema(object_schema(openapi["components"])["schemas"])
    normalized = {name: component_name(name) for name in raw_components}
    components: dict[str, object] = {}
    for name, raw in raw_components.items():
        value = rewrite_references(raw, normalized)
        target = normalized[name]
        if target in components and components[target] != value:
            raise ValueError("HTTP component normalization collision")
        components[target] = value
    request_roots: set[str] = set()
    response_roots: set[str] = set()
    for path, methods in object_schema(openapi["paths"]).items():
        if not path.startswith("/api/v1/"):
            continue
        for method, operation in object_schema(methods).items():
            if method not in {"get", "post", "patch", "put", "delete"}:
                continue
            route = object_schema(rewrite_references(operation, normalized))
            request_roots.update(references(route.get("requestBody", {})))
            for status, response in object_schema(route["responses"]).items():
                if status.isdigit() and 200 <= int(status) < 300:
                    response_roots.update(references(response))
    if request_roots & response_roots:
        raise ValueError("Shared input/output components need distinct HTTP type names.")
    # Responses serialize defaults while inputs may omit them. Retain the
    # entire input graph before rebuilding required response definitions.
    request_names: set[str] = set()
    pending = set(request_roots)
    while pending:
        name = pending.pop()
        if name not in components:
            raise ValueError(f"Missing HTTP schema reference: {name}")
        request_names.add(name)
        pending.update(references(components[name]) - request_names)
    models = {model.__name__: model for model in RESPONSE_MODELS}
    native_outputs = {
        normalized[name] for name in raw_components if name.endswith("-Output")
    }
    generated_definitions: dict[str, str] = {}
    for name in sorted(response_roots):
        if name not in models:
            raise ValueError(f"Unsupported HTTP response model: {name}")
        schema = models[name].model_json_schema(
            mode="serialization",
            schema_generator=ResponseSchema,
            ref_template=REFERENCE + "{model}",
        )
        definitions = object_schema(schema.pop("$defs", {}))
        renames = {key: key + "Output" if key in request_names else key for key in definitions}
        for key, definition in definitions.items():
            target = renames[key]
            rewritten = rewrite_references(definition, renames)
            if target in request_names:
                raise ValueError("Response definition would overwrite an input schema")
            owner = generated_definitions.get(target)
            if target != key and (
                target in response_roots
                or (target in components and target not in native_outputs and owner != key)
            ):
                raise ValueError("Response output alias collides with an independent schema")
            if owner is not None and (owner != key or components[target] != rewritten):
                raise ValueError("Conflicting response schema definitions")
            # Only native FastAPI -Output definitions may be rebuilt with
            # serialized defaults required. A naturally named FooOutput is
            # an independent contract, never a disposable generated alias.
            generated_definitions[target] = key
            components[target] = rewritten
        components[name] = rewrite_references(schema, renames)
    selected: dict[str, object] = {}
    pending = request_roots | response_roots
    while pending:
        name = min(pending)
        pending.remove(name)
        if name not in components:
            raise ValueError(f"Missing HTTP schema reference: {name}")
        selected[name] = components[name]
        pending.update(references(components[name]) - selected.keys())
    return selected


def literal(value: object) -> str:
    if value is None or isinstance(value, str | bool | int | float):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    raise ValueError("Only scalar JSON enum/const values are supported.")


def schema_type(
    value: object, names: set[str], depth: int = 0,
    definitions: Mapping[str, object] | None = None,
) -> str:
    schema = object_schema(value)
    unsupported = schema.keys() - ANNOTATIONS - STRUCTURE
    if unsupported:
        raise ValueError(f"Unsupported HTTP schema keywords: {', '.join(sorted(unsupported))}")
    if "$ref" in schema:
        if schema.keys() - ANNOTATIONS != {"$ref"}:
            raise ValueError("OpenAPI reference siblings need an explicit supported type.")
        name = reference_name(schema["$ref"])
        if name not in names:
            raise ValueError(f"Missing HTTP schema reference: {name}")
        return name
    if "oneOf" in schema:
        if schema.keys() - ANNOTATIONS != {"oneOf", "discriminator"}:
            raise ValueError("Unsupported HTTP schema keywords: oneOf without a closed discriminator")
        discriminator = object_schema(schema["discriminator"])
        if set(discriminator) != {"propertyName", "mapping"}:
            raise ValueError("Unsupported discriminator structure")
        property_name = discriminator["propertyName"]
        if not isinstance(property_name, str) or not property_name:
            raise ValueError("A discriminator property name is required")
        variants = schema["oneOf"]
        if not isinstance(variants, list) or not variants or definitions is None:
            raise ValueError("Discriminator variants require local object definitions")
        tags: dict[str, str] = {}
        variants_seen: set[str] = set()
        for variant in variants:
            item = object_schema(variant)
            if set(item) != {"$ref"}:
                raise ValueError("Discriminator variants must be local references")
            name = reference_name(item["$ref"])
            if name not in names or name not in definitions or name in variants_seen:
                raise ValueError("Missing or duplicate discriminator variant")
            variants_seen.add(name)
            definition = object_schema(definitions[name])
            properties = object_schema(definition.get("properties", {}))
            if (definition.get("type") != "object" or definition.get("additionalProperties") is not False
                    or property_name not in definition.get("required", []) or property_name not in properties):
                raise ValueError("Discriminator variants must require a tag on closed objects")
            tag = object_schema(properties[property_name])
            values = tag.get("enum", [tag["const"]] if "const" in tag else [])
            kind = tag.get("type")
            if kind not in {"string", "boolean"} or not isinstance(values, list) or not values:
                raise ValueError("Discriminator tags must be literal strings or booleans")
            for value in values:
                if (kind == "string" and not isinstance(value, str)) or (kind == "boolean" and type(value) is not bool):
                    raise ValueError("Discriminator values must match their strict literal type")
                # Pydantic/OpenAPI mapping keys stringify boolean tags as
                # True/False; TypeScript retains the actual true/false literal.
                mapping_key = str(value)
                if mapping_key in tags:
                    raise ValueError("Discriminator tag mapping keys must be unique")
                tags[mapping_key] = REFERENCE + name
        if object_schema(discriminator["mapping"]) != tags:
            raise ValueError("Discriminator mapping must match all variant tags")
        return " | ".join(schema_type(item, names, depth, definitions) for item in variants)
    if "anyOf" in schema:
        if schema.keys() - ANNOTATIONS != {"anyOf"}:
            raise ValueError("Schema unions with structural siblings are unsupported.")
        variants = schema["anyOf"]
        if not isinstance(variants, list) or not variants:
            raise ValueError("A schema union must contain supported alternatives.")
        return " | ".join(dict.fromkeys(schema_type(item, names, depth, definitions) for item in variants))
    if "const" in schema:
        if schema.keys() - ANNOTATIONS - {"const", "type"}:
            raise ValueError("Unsupported const schema structure.")
        return literal(schema["const"])
    if "enum" in schema:
        if schema.keys() - ANNOTATIONS - {"enum", "type"}:
            raise ValueError("Unsupported enum schema structure.")
        values = schema["enum"]
        if not isinstance(values, list) or not values:
            raise ValueError("A schema enum must contain scalar values.")
        return " | ".join(dict.fromkeys(literal(item) for item in values))
    kind = schema.get("type")
    if kind in ("string", "boolean", "integer", "number", "null"):
        if schema.keys() - ANNOTATIONS - {"type"}:
            raise ValueError("Unsupported primitive schema structure.")
        return {"integer": "number"}.get(kind, kind)
    if kind == "array":
        if schema.keys() - ANNOTATIONS - {"type", "items"} or "items" not in schema:
            raise ValueError("Arrays must have one supported item schema.")
        return f"Array<{schema_type(schema['items'], names, depth, definitions)}>"
    if kind == "object":
        if schema.keys() - ANNOTATIONS - {"type", "properties", "required", "additionalProperties", "propertyNames", "patternProperties"}:
            raise ValueError("Unsupported object schema structure.")
        if "propertyNames" in schema:
            key_schema = object_schema(schema["propertyNames"])
            if key_schema.keys() - ANNOTATIONS - {"type"} or key_schema.get("type", "string") != "string":
                raise ValueError("Only constrained string object keys are supported")
        properties = object_schema(schema.get("properties", {}))
        required = schema.get("required", [])
        if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
            raise ValueError("Object required fields must be property names.")
        if not set(required).issubset(properties):
            raise ValueError("Required object field is absent from properties.")
        additional = schema.get("additionalProperties")
        if "patternProperties" in schema:
            patterns = object_schema(schema["patternProperties"])
            if properties or required or len(patterns) != 1 or (additional is not None and additional is not False):
                raise ValueError("Only one constrained object-key pattern is supported")
            pattern, item = next(iter(patterns.items()))
            if not pattern.startswith("^") or not pattern.endswith("$") or len(pattern) > 256:
                raise ValueError("Object-key patterns must be bounded and anchored")
            re.compile(pattern)
            return "{ [key: string]: " + schema_type(item, names, depth, definitions) + " }"
        if not properties and isinstance(additional, dict):
            # An inline index signature allows recursive JSON unions. The
            # Record mapped alias eagerly expands them and TypeScript rejects
            # legitimate WorkspaceJson objects as circular type aliases.
            return "{ [key: string]: " + schema_type(additional, names, depth, definitions) + " }"
        if additional is not False:
            raise ValueError("Named HTTP objects must explicitly forbid additional properties.")
        if not properties:
            return "Record<string, never>"
        lines = []
        for name, item in sorted(properties.items()):
            label = name if IDENTIFIER.fullmatch(name) else json.dumps(name, ensure_ascii=False)
            optional = "" if name in required else "?"
            lines.append(
                "  " * (depth + 1) + f"{label}{optional}: {schema_type(item, names, depth + 1, definitions)};"
            )
        return "{\n" + "\n".join(lines) + "\n" + "  " * depth + "}"
    raise ValueError(f"Unsupported HTTP schema type: {kind!r}")


def generate_types(schemas: Mapping[str, object]) -> str:
    names = set(schemas)
    if any(not IDENTIFIER.fullmatch(name) for name in names):
        raise ValueError("HTTP component names must be TypeScript identifiers.")
    output = [
        "// Generated by scripts/export_contracts.py; do not edit.",
        "// HTTP requests use validation schemas; responses use serialization schemas.",
        "// Runtime validation, authentication and authorization remain server responsibilities.",
        "",
    ]
    output.extend(
        f"export type {name} = {schema_type(schema, names, definitions=schemas)};\n"
        for name, schema in sorted(schemas.items())
    )
    return "\n".join(output)


def generate_http_types(openapi: Mapping[str, object]) -> str:
    return generate_types(http_schemas(openapi))
