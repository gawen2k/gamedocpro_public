"""State folders stay private with the usual umask 022, not only with a strict 077."""

import os
import stat
from pathlib import Path

import pytest

from gdp.project_backup_archive import BackupBudget, copy_file
from gdp.project_config import ProjectError, private_directory


@pytest.fixture
def usual_umask():
    previous = os.umask(0o022)
    yield
    os.umask(previous)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_every_created_parent_is_private(tmp_path: Path, usual_umask: None) -> None:
    state = tmp_path / "state"
    private_directory(state / "uploads" / "upload_a")
    assert [mode(path) for path in (state, state / "uploads", state / "uploads/upload_a")] == [0o700] * 3
    private_directory(state)  # Opening the state folder afterwards used to be refused.

    source = tmp_path / "source"
    source.write_bytes(b"original")
    copy_file(source, tmp_path / "copy/uploads/upload_a/content", BackupBudget())
    assert mode(tmp_path / "copy") == mode(tmp_path / "copy/uploads") == 0o700


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_an_existing_open_folder_is_still_refused_and_left_alone(tmp_path: Path, usual_umask: None) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    with pytest.raises(ProjectError) as refused:
        private_directory(shared)
    assert refused.value.code == "directory_permissions" and mode(shared) == 0o755
