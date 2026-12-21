"""Independent disk archive round trips, unsafe input, races and bounded I/O."""
from __future__ import annotations

import hashlib
import os
import stat
import zipfile
from pathlib import Path

import pytest

from gdp.contracts import canonical_json
from gdp.project_backup_archive import BackupBudget, archive_path, failure
from gdp.project_backup_bundle import create_bundle, inspect_bundle, staged_file
from gdp.project_config import ProjectError
from test_project_backup_git import PROJECT_ID, git, historical_lfs, project as project, snapshot

pytestmark = pytest.mark.integration


def test_complete_raw_bundle_has_independent_git_state_and_manifest(project, tmp_path):
    (project.repo / "untracked.md").write_bytes(b"\xef\xbb\xbf# raw\r\n<unsupported>\r\nlast")
    (project.repo / ".ignored").write_bytes(b"unknown original")
    (project.state / "unknown-private.bin").write_bytes(b"private unfinished evidence")
    (project.state / "unknown-private.bin").chmod(0o600)
    source_before = snapshot(project.repo)
    proof = create_bundle(project, PROJECT_ID, tmp_path / "backup.zip")
    assert proof.sha256 == hashlib.sha256(proof.path.read_bytes()).hexdigest()
    assert proof.size_bytes == proof.path.stat().st_size
    restored = inspect_bundle(proof.path, tmp_path / "restored")
    assert restored.manifest == proof.manifest
    assert (restored.stage_path / "manifest.json").read_bytes() == canonical_json(proof.manifest.model_dump(mode="json"))
    for item in proof.manifest.files:
        path = staged_file(restored.stage_path, item.path)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == item.sha256
        assert stat.S_IMODE(path.stat().st_mode) == item.mode
    assert (restored.stage_path / "state/unknown-private.bin").read_bytes() == b"private unfinished evidence"
    assert snapshot(project.repo) == source_before


def test_past_lfs_and_staging_round_trip_without_source_mutation(project, tmp_path):
    sha, raw = historical_lfs(project)
    (project.repo / "original.txt").write_bytes(b"staged\r\n")
    git(project.repo, "add", "--", "original.txt")
    (project.repo / "original.txt").write_bytes(b"unstaged\n")
    before = snapshot(project.repo)
    proof = create_bundle(project, PROJECT_ID, tmp_path / "backup.zip")
    result = inspect_bundle(proof.path, tmp_path / "restored")
    assert (result.stage_path / "repo/.git/index").read_bytes() == before[".git/index"]
    assert (result.stage_path / "repo/original.txt").read_bytes() == b"unstaged\n"
    assert (result.stage_path / "repo/.git/lfs/objects" / sha[:2] / sha[2:4] / sha).read_bytes() == raw
    assert snapshot(project.repo) == before


def test_single_128mib_file_uses_chunked_streams(project, tmp_path, monkeypatch):
    path = project.repo / "large-media.bin"
    with path.open("wb") as output:
        output.truncate(128 * 1024**2)
    original_read_bytes = Path.read_bytes
    def bounded_read_bytes(self):
        assert self.stat().st_size < 2 * 1024**2, "large file must never use read_bytes"
        return original_read_bytes(self)
    monkeypatch.setattr(Path, "read_bytes", bounded_read_bytes)
    proof = create_bundle(project, PROJECT_ID, tmp_path / "backup.zip")
    assert next(f for f in proof.manifest.files if f.path == "repo/large-media.bin").size_bytes == 128 * 1024**2


@pytest.mark.parametrize("name", ["../escape", "/absolute", "repo/../escape", "repo\\escape", "repo/C:bad", "repo/NUL", "repo/trailing."])
def test_portable_paths_reject_escape_and_windows_aliases(name):
    with pytest.raises(ValueError):
        archive_path(name)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "case"])
def test_source_links_and_case_collisions_refuse_partial_success(project, tmp_path, kind):
    if kind == "symlink":
        (project.repo / "linked").symlink_to(project.repo / "original.txt")
    elif kind == "hardlink":
        os.link(project.repo / "original.txt", project.repo / "linked")
    else:
        (project.repo / "ORIGINAL.txt").write_bytes(b"collision")
    with pytest.raises((ProjectError, ValueError)):
        create_bundle(project, PROJECT_ID, tmp_path / "backup.zip")
    assert not (tmp_path / "backup.zip").exists()


def test_source_inventory_race_rejects_completed_output(project, tmp_path, monkeypatch):
    import gdp.project_backup_bundle as bundle
    original = bundle.capture_git
    def race(*args, **kwargs):
        result = original(*args, **kwargs)
        (project.repo / "late-file").write_bytes(b"late")
        return result
    monkeypatch.setattr(bundle, "capture_git", race)
    with pytest.raises(ProjectError) as error:
        create_bundle(project, PROJECT_ID, tmp_path / "backup.zip")
    assert error.value.code == "project_backup_source_changed"
    assert not (tmp_path / "backup.zip").exists()


def rewrite(path, destination, transform):
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(destination, "w") as output:
        for info in source.infolist():
            data = source.read(info)
            info, data = transform(info, data)
            output.writestr(info, data)


@pytest.mark.parametrize("attack", ["bytes", "path", "mode", "compressed", "hook"])
def test_independent_archive_verifier_rejects_forged_bytes_paths_and_authority(project, tmp_path, attack):
    proof = create_bundle(project, PROJECT_ID, tmp_path / "backup.zip")
    def transform(info, data):
        if info.filename == "repo/original.txt":
            if attack == "bytes":
                data = b"forged"
            elif attack == "path":
                info.filename = "../escape"
            elif attack == "mode":
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            elif attack == "compressed":
                info.compress_type = zipfile.ZIP_DEFLATED
            else:
                info.filename = "git/hooks/pre-commit"
        return info, data
    malformed = tmp_path / "bad.zip"
    rewrite(proof.path, malformed, transform)
    with pytest.raises(ProjectError):
        inspect_bundle(malformed, tmp_path / "bad-stage")
    assert not (tmp_path / "escape").exists()


def test_archive_duplicate_entries_are_rejected(project, tmp_path):
    proof = create_bundle(project, PROJECT_ID, tmp_path / "backup.zip")
    with zipfile.ZipFile(proof.path, "a") as archive:
        archive.writestr("manifest.json", b"{}")
    with pytest.raises(ProjectError):
        inspect_bundle(proof.path, tmp_path / "bad-stage")


def test_explicit_cancellation_preserves_originals_and_no_complete_output(project, tmp_path):
    before = snapshot(project.repo)
    with pytest.raises(ProjectError) as error:
        create_bundle(project, PROJECT_ID, tmp_path / "backup.zip", cancel=lambda: True)
    assert error.value.code == "project_backup_cancelled"
    assert snapshot(project.repo) == before
    assert not (tmp_path / "backup.zip").exists()


def test_late_authorization_wins_and_does_not_publish(project, tmp_path):
    calls = 0
    def authorize():
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ProjectError("project_missing", "denied", 404)
    with pytest.raises(ProjectError) as error:
        create_bundle(project, PROJECT_ID, tmp_path / "backup.zip", authorize=authorize)
    assert error.value.code == "project_missing"
    assert not (tmp_path / "backup.zip").exists()


def test_existing_destination_and_wrong_project_preserve_all_data(project, tmp_path):
    output = tmp_path / "existing.zip"
    output.write_bytes(b"user data")
    with pytest.raises(ProjectError):
        create_bundle(project, PROJECT_ID, output)
    assert output.read_bytes() == b"user data"
    with pytest.raises(ProjectError):
        create_bundle(project, "proj_" + "b" * 32, tmp_path / "wrong.zip")


def test_archive_size_limit_is_explicit_without_partial_publication(project, tmp_path, monkeypatch):
    import gdp.project_backup_bundle as bundle
    monkeypatch.setattr(bundle, "MAX_ARCHIVE_BYTES", 1024)
    with pytest.raises(ProjectError) as error:
        create_bundle(project, PROJECT_ID, tmp_path / "backup.zip")
    assert error.value.status == 413
    assert not (tmp_path / "backup.zip").exists()


def test_phase_deadline_has_a_safe_bounded_error(monkeypatch):
    import gdp.project_backup_archive as records
    budget = BackupBudget()
    monkeypatch.setattr(records.time, "monotonic", lambda: budget.deadline + 1)
    with pytest.raises(ProjectError) as error:
        budget.check()
    assert error.value.code == "project_backup_budget"
