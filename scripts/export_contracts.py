"""Export spec-derived schemas and the implemented API contract, or check drift."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from http_types import generate_http_types
from gdp.agent_guidance import AGENT_GUIDANCE_SCHEMAS
from gdp.api import create_app
from gdp.contracts import View, export_schemas
from gdp.project_config import ProjectSettings
from gdp.project_contracts import PROJECT_SCHEMAS
from gdp.sheet_query import SheetQueryInput
from gdp.search_contracts import ResolveInput, SearchInput, SearchReference
from gdp.reference_contracts import REFERENCE_SCHEMAS
from gdp.project_structure import PROJECT_STRUCTURE_SCHEMAS
from gdp.recent_changes import RECENT_CHANGES_SCHEMAS
from gdp.resource_history import RESOURCE_HISTORY_SCHEMAS
from gdp.git_changes import GIT_CHANGES_SCHEMAS
from gdp.decision_contracts import DECISION_SCHEMAS
from gdp.history_contracts import HISTORY_SCHEMAS
from gdp.sheet_history_contracts import SHEET_HISTORY_SCHEMAS
from gdp.block_history_revert_contracts import BLOCK_HISTORY_REVERT_SCHEMAS
from gdp.cell_history_revert_contracts import CELL_HISTORY_REVERT_SCHEMAS
from gdp.asset_history_contracts import ASSET_HISTORY_SCHEMAS
from gdp.asset_thumbnail_contracts import THUMBNAIL_SCHEMAS
from gdp.media_history_revert_contracts import MEDIA_HISTORY_REVERT_SCHEMAS
from gdp.project_diagnostics_contracts import PROJECT_DIAGNOSTICS_SCHEMAS
from gdp.sheet_export_contracts import SHEET_EXPORT_SCHEMAS
from gdp.document_export_contracts import DOC_EXPORT_SCHEMAS
from gdp.sheet_import_contracts import SHEET_IMPORT_SCHEMAS
from gdp.document_import_contracts import DOCUMENT_IMPORT_SCHEMAS
from gdp.project_backup_contracts import PROJECT_BACKUP_SCHEMAS
from gdp.project_backup_archive import PROJECT_BACKUP_ARCHIVE_SCHEMAS
from gdp.git_message_search_contracts import (
    GitMessageSearchInput, GitMessageSearchReference, GitMessageSearchResult, GitMessageSourceView,
)
from gdp.summary_contracts import SUMMARY_SCHEMAS
from gdp.workspace_status_contracts import WORKSPACE_STATUS_SCHEMAS
from gdp.sheet_schema_review_contracts import SHEET_SCHEMA_REVIEW_SCHEMAS

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Compare without modifying files")
    args = parser.parse_args()
    documents = {
        ROOT / "schemas" / f"{name}.schema.json": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            **schema,
        }
        for name, schema in {
            **export_schemas(),
            "saved-view": View.model_json_schema(),
            "sheet-query": SheetQueryInput.model_json_schema(),
            "project-search": SearchInput.model_json_schema(),
            "search-reference": SearchReference.model_json_schema(),
            "reference-resolve": ResolveInput.model_json_schema(),
            **{name: model.model_json_schema() for name, model in REFERENCE_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in PROJECT_STRUCTURE_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in RECENT_CHANGES_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in RESOURCE_HISTORY_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in GIT_CHANGES_SCHEMAS.items()},
            "git-message-search": GitMessageSearchInput.model_json_schema(),
            "git-message-search-reference": GitMessageSearchReference.model_json_schema(),
            "git-message-search-result": GitMessageSearchResult.model_json_schema(),
            "git-message-source-view": GitMessageSourceView.model_json_schema(),
            **{name: model.model_json_schema() for name, model in SUMMARY_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in WORKSPACE_STATUS_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in SHEET_SCHEMA_REVIEW_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in HISTORY_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in SHEET_HISTORY_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in BLOCK_HISTORY_REVERT_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in CELL_HISTORY_REVERT_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in ASSET_HISTORY_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in THUMBNAIL_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in MEDIA_HISTORY_REVERT_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in PROJECT_DIAGNOSTICS_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in SHEET_EXPORT_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in DOC_EXPORT_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in SHEET_IMPORT_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in DOCUMENT_IMPORT_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in PROJECT_BACKUP_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in PROJECT_BACKUP_ARCHIVE_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in DECISION_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in AGENT_GUIDANCE_SCHEMAS.items()},
            **{name: model.model_json_schema() for name, model in PROJECT_SCHEMAS.items()},
        }.items()
    }
    documents[ROOT / "packages/contracts/openapi.json"] = create_app(
        project_settings=ProjectSettings()
    ).openapi()
    # Unsupported HTTP schemas or JSON encoding errors must fail before any output changes.
    types = ROOT / "packages/contracts/http-types.ts"
    generated = generate_http_types(documents[ROOT / "packages/contracts/openapi.json"])
    encoded = {
        path: json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        for path, document in documents.items()
    }
    different = False
    for path, document in documents.items():
        if args.check:
            if not path.is_file() or json.loads(path.read_text(encoding="utf-8")) != document:
                print(f"Contract drift: {path.relative_to(ROOT)}")
                different = True
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(encoded[path], encoding="utf-8")
    if args.check:
        if not types.is_file() or types.read_text(encoding="utf-8") != generated:
            print(f"Contract drift: {types.relative_to(ROOT)}")
            different = True
    else:
        types.write_text(generated, encoding="utf-8")
    return int(different)


if __name__ == "__main__":
    raise SystemExit(main())
