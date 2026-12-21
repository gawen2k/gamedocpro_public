"""IDs and scope of the signed evidence records a project backup carries."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal, cast

if TYPE_CHECKING:
    from gdp.storage import WorkspaceStorage

EvidenceFamily = Literal["sheet-import-sources", "document-import-sources", "sheet-imports", "document-imports", "sheet-schema-reviews"]
FAMILY_PREFIXES = {"sheet-import-sources": "isource_", "document-import-sources": "idsource_",
                   "sheet-imports": "simport_", "document-imports": "dimport_", "sheet-schema-reviews": "sreview_"}
JOB_PREFIXES = {"question-jobs": "qjob_", "summary-jobs": "sgen_", "proposals": "prop_", "row-proposals": "rowprop_",
    "simple-command-proposals": "scprop_",
    "sheet-schema-reviews": "sreview_",
    "codex-tag-proposals": "ctag_", "codex-row-proposals": "crp_", "document-proposals": "dprop_",
    "block-proposals": "bprop_", "document-merges": "mmerge_", "document-splits": "msplit_",
    "block-transfers": "transfer_", "block-history-reverts": "hrevert_", "cell-history-reverts": "crevert_",
    "media-history-reverts": "mrevert_", "sheet-imports": "simport_", "document-imports": "dimport_"}


def evidence_scope(storage: WorkspaceStorage) -> dict[str, str]:
    """The signed scope of this project's saved records; a restore keeps the original one."""
    return {"storage_mode": "local", "repo": storage.proof_repo, "state": storage.proof_state}


def evidence_ids(paths: list[str]) -> list[tuple[EvidenceFamily, str]]:
    result: set[tuple[EvidenceFamily, str]] = set()
    for path in paths:
        parts = path.split("/")
        family = parts[0]
        if family not in FAMILY_PREFIXES or len(parts) < 2:
            continue
        identity = parts[1].removesuffix(".json") if family.endswith("imports") else parts[1]
        if re.fullmatch(re.escape(FAMILY_PREFIXES[family]) + r"[a-f0-9]{32}", identity):
            result.add((cast(EvidenceFamily, family), identity))
    return sorted(result)


def legacy_ids(paths: list[str]) -> list[str]:
    """Typed job/source folder IDs; ledgers and settings are not job IDs."""
    result = {identity for _, identity in evidence_ids(paths)}
    for path in paths:
        parts = path.split("/")
        if len(parts) < 2:
            continue
        prefix = JOB_PREFIXES.get(parts[0])
        if prefix and len(parts) == 2 and re.fullmatch(re.escape(prefix) + r"[a-f0-9]{32}\.json", parts[1]):
            result.add(parts[1][:-5])
        elif parts[0] == "uploads" and re.fullmatch(r"upload_[a-f0-9]{32}", parts[1]):
            result.add(parts[1])
        elif parts[0] == "contexts" and re.fullmatch(r"ctx_[a-f0-9]{32}\.json", parts[1]):
            result.add(parts[1][:-5])
    return sorted(result)
