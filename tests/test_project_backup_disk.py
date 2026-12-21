"""Disk admission counts physical output writes, independently of read work."""
from __future__ import annotations

import pytest

from gdp.contracts import canonical_json
from gdp.project_backup_archive import BackupBudget, copy_file, hash_file, inventory
from gdp.project_backup_bundle import create_bundle, inspect_bundle
from gdp.project_config import ProjectError
from test_project_backup_git import PROJECT_ID, project as project, snapshot

pytestmark = pytest.mark.integration


def test_read_hash_inventory_and_progress_do_not_consume_disk_reservation(tmp_path):
    source = tmp_path / "input"
    raw = b"read and copy\0" * 200000
    source.write_bytes(raw)
    writes, progress = [], []
    budget = BackupBudget(disk=writes.append, progress=lambda *args: progress.append(args))
    budget.account(100)
    assert hash_file(source, budget)[1] == len(raw)
    inventory(tmp_path, budget)
    assert writes == [] and progress
    assert copy_file(source, tmp_path / "output", budget)[1] == len(raw)
    assert sum(writes) == len(raw)
    assert (tmp_path / "output").read_bytes() == raw


def test_create_zip_and_independent_extraction_propagate_disk_admission(project, tmp_path):
    create_writes = []
    proof = create_bundle(project, PROJECT_ID, tmp_path / "bundle.zip", disk=create_writes.append)
    total_originals = sum(item.size_bytes for item in proof.manifest.files)
    manifest_size = len(canonical_json(proof.manifest.model_dump(mode="json")))
    # Capture, the complete ZIP including structural bytes, and independent
    # extraction coexist before create publication. Hash rereads spend zero.
    assert sum(create_writes) >= 2 * total_originals + proof.size_bytes + manifest_size
    extraction_writes = []
    inspect_bundle(proof.path, tmp_path / "verified", disk=extraction_writes.append)
    assert sum(extraction_writes) == total_originals + manifest_size


def test_disk_denial_happens_before_write_and_never_publishes(project, tmp_path):
    before = snapshot(project.repo), snapshot(project.state)
    denied = []
    def reserve(size):
        denied.append(size)
        raise ProjectError("project_backup_capacity", "reserved disk capacity exceeded", 413)
    with pytest.raises(ProjectError) as error:
        create_bundle(project, PROJECT_ID, tmp_path / "denied.zip", disk=reserve)
    assert error.value.status == 413 and denied and denied[0] > 0
    assert not (tmp_path / "denied.zip").exists()
    assert (snapshot(project.repo), snapshot(project.state)) == before
    copied = tmp_path / "empty-output"
    with pytest.raises(ProjectError):
        copy_file(project.repo / "project.yaml", copied, BackupBudget(disk=reserve))
    assert copied.read_bytes() == b""
