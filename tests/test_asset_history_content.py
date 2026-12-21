"""Actual Git/LFS content proof, bounded lookup and owned stream closure."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from unittest.mock import patch

import pytest

from asset_history_http_fixture import ASSET, PNG, commit_files, git, make_case, media_history_case, snapshot
from gdp.asset_history_content import _matches, historical_filter, verified_content
from gdp.asset_history_git import AssetHistoryGitReader
from gdp.project_config import ProjectError
from gdp.sheet_codec import pretty_json

pytestmark = pytest.mark.integration


def open_case(case, authorize=None):
    return verified_content(AssetHistoryGitReader(case.engine.storage), case.asset_id, case.head_oid, case.head_oid, authorize)


def test_verified_plain_git_uses_only_that_commit_even_when_current_file_is_other_bytes(media_history_case):
    case = media_history_case
    (case.engine.storage.repo / case.blob_path).write_bytes(b"current file must never be fallback")
    before = snapshot(case)
    with patch.object(case.engine.storage, "_recover", side_effect=AssertionError("no recovery")):
        opened = open_case(case)
        assert opened.stream.read() == PNG and opened.sha256 == hashlib.sha256(PNG).hexdigest()
        assert opened.storage_mode == "plain_git" and opened.media_type(False) == ("image/png", True)
        opened.close()
        assert opened.stream.closed
    assert snapshot(case) == before and not getattr(case.engine.storage._read_context, "readonly", False)


def test_actual_local_lfs_object_is_hashed_without_lfs_process_or_current_payload(tmp_path):
    case = make_case(tmp_path, mode="lfs")
    (case.engine.storage.repo / case.blob_path).write_bytes(b"not the historical object")
    git(case.engine.storage.repo, "config", "filter.lfs.clean", "unavailable-sentinel-must-not-run")
    git(case.engine.storage.repo, "config", "filter.lfs.smudge", "unavailable-sentinel-must-not-run")
    before = snapshot(case)
    opened = open_case(case)
    assert opened.storage_mode == "lfs" and opened.stream.read() == PNG
    opened.close()
    assert snapshot(case) == before


@pytest.mark.parametrize("problem", ["missing", "size", "same_size_corruption", "symlink"])
def test_missing_or_corrupt_local_lfs_is_closed_without_current_fallback(tmp_path, problem):
    case = make_case(tmp_path, mode="lfs")
    if problem == "missing": case.object_path.unlink()
    elif problem == "size": case.object_path.write_bytes(PNG + b"x")
    elif problem == "same_size_corruption": case.object_path.write_bytes(bytes([PNG[0] ^ 1]) + PNG[1:])
    else:
        case.object_path.unlink()
        target = tmp_path / "foreign-file"
        target.write_bytes(PNG)
        case.object_path.symlink_to(target)
    (case.engine.storage.repo / case.blob_path).write_bytes(PNG)
    before = snapshot(case)
    with pytest.raises(ProjectError): open_case(case)
    assert snapshot(case) == before


@pytest.mark.parametrize("problem", ["attributes_missing", "attributes_filter", "pointer_sha", "pointer_size", "plain_mismatch"])
def test_only_actual_committed_attributes_and_exact_pointer_metadata_are_authority(tmp_path, problem):
    case = make_case(tmp_path, mode="plain_git" if problem == "plain_mismatch" else "lfs")
    repo = case.engine.storage.repo
    attribute = str(__import__("pathlib").PurePosixPath(case.blob_path).parent / ".gitattributes")
    if problem == "attributes_missing": files = {attribute: None}
    elif problem == "attributes_filter": files = {attribute: b"* filter=foreign\n"}
    elif problem == "pointer_sha": files = {case.blob_path: b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + f"\nsize {len(PNG)}\n".encode()}
    elif problem == "pointer_size": files = {case.blob_path: (repo / case.blob_path).read_bytes().replace(f"size {len(PNG)}".encode(), b"size 1")}
    else: files = {case.blob_path: b"bad plain content"}
    case.head_oid = commit_files(repo, files)
    before = snapshot(case)
    with pytest.raises(ProjectError): open_case(case)
    assert snapshot(case) == before


def test_current_info_attributes_cannot_reinterpret_historical_plain_source(media_history_case):
    case = media_history_case
    info = case.engine.storage.repo / ".git/info/attributes"
    info.parent.mkdir(exist_ok=True)
    info.write_bytes(b"assets/blobs/** filter=foreign\n")
    opened = open_case(case)
    assert opened.storage_mode == "plain_git" and opened.stream.read() == PNG
    opened.close()


def test_external_lfs_storage_is_rejected_without_reading_it(tmp_path):
    case = make_case(tmp_path, mode="lfs")
    git(case.engine.storage.repo, "config", "lfs.storage", str(tmp_path / "other-project-lfs"))
    before = snapshot(case)
    with pytest.raises(ProjectError) as error: open_case(case)
    assert error.value.code == "asset_history_unsupported_lfs_storage" and snapshot(case) == before


@pytest.mark.parametrize("rule,expected", [(b"assets/blobs/* filter=lfs\n", "plain_git"),
    (b"assets/blobs/** filter=lfs\n", "lfs"), (b"* text=auto eol=lf\n", "plain_git")])
def test_historical_glob_slash_semantics_and_safe_scaffold_are_exact(tmp_path, rule, expected):
    case = make_case(tmp_path, mode=expected)
    attr = str(__import__("pathlib").PurePosixPath(case.blob_path).parent / ".gitattributes")
    case.head_oid = commit_files(case.engine.storage.repo, {".gitattributes": rule, attr: None})
    opened = open_case(case)
    assert opened.storage_mode == expected and opened.stream.read() == PNG
    opened.close()


@pytest.mark.parametrize("pattern,candidate,expected", [
    ("/assets/blobs/**", "assets/blobs/aa/file.bin", True),
    ("assets/blobs/*", "assets/blobs/aa/file.bin", False),
    ("**/file.bin", "file.bin", True),
    ("assets/**/file.bin", "assets/file.bin", True),
    ("assets/**/file.bin", "assets/blobs/aa/file.bin", True),
    ("assets/**", "assets", False),
    ("assets/", "assets/file.bin", False),
    ("*a*a*b", "aaaaaaa.bin", False),
    ("*a", "*ba", True),
])
def test_bounded_glob_preserves_supported_component_and_double_star_semantics(pattern, candidate, expected):
    assert _matches(pattern, candidate) is expected


@pytest.mark.parametrize("kind", ["component", "segments"])
def test_adversarial_repeated_wildcard_nonmatch_terminates_in_bounded_child(kind):
    # The hard child timeout prevents a future regexp regression from hanging
    # pytest; the child imports the actual implementation, not a test copy.
    code = """
from gdp.asset_history_content import _matches
import sys
if sys.argv[1] == 'component':
    assert not _matches('*a' * 30000 + 'b', 'a' * 64 + '.bin')
    assert not _matches('*a' * 30 + 'b', 'a' * 64 + '.bin')
else:
    assert not _matches('**/' * 20000 + 'missing.bin', 'assets/blobs/aa/' + 'a' * 64 + '.bin')
"""
    result = subprocess.run([sys.executable, "-c", code, kind], capture_output=True, timeout=5, check=False)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")


def test_historical_rules_recheck_shared_budget_after_each_match(media_history_case):
    case = media_history_case
    reader = AssetHistoryGitReader(case.engine.storage)
    original = _matches
    def expire(pattern, candidate):
        result = original(pattern, candidate)
        reader._deadline = 0
        return result
    with patch("gdp.asset_history_content._matches", expire), pytest.raises(ProjectError) as error:
        historical_filter(reader, case.head_oid, case.blob_path)
    assert error.value.status == 413 and error.value.code == "history_budget"


@pytest.mark.parametrize("rule", [b"[attr]media filter=lfs\n", b'"assets/blobs/**" filter=lfs\n', b"!assets/blobs/** filter=lfs\n",
    b"//assets/blobs/** filter=lfs\n", "assets/blobs/** filter=lfs\u00a0\n".encode("utf-8")])
def test_unsupported_attribute_syntax_is_explicitly_refused(media_history_case, rule):
    case = media_history_case
    case.head_oid = commit_files(case.engine.storage.repo, {".gitattributes": rule})
    with pytest.raises(ProjectError) as error: open_case(case)
    assert error.value.code == "asset_history_unsupported_attributes"


def test_binary_limit_and_expired_shared_deadline_fail_before_opening_bytes(media_history_case):
    case = media_history_case
    with patch("gdp.asset_history_content.MAX_PLAIN_BYTES", 1):
        with pytest.raises(ProjectError) as error: open_case(case)
    assert error.value.status == 413
    reader = AssetHistoryGitReader(case.engine.storage)
    reader._deadline = 0
    with pytest.raises(ProjectError) as error:
        verified_content(reader, ASSET, case.head_oid, case.head_oid)
    assert error.value.status == 413 and not case.engine.storage._journal.exists()


def test_current_authority_loss_during_hashing_closes_spooled_snapshot(media_history_case):
    import tempfile
    streams = []
    original = tempfile.SpooledTemporaryFile
    def create(*args, **kwargs):
        stream = original(*args, **kwargs)
        streams.append(stream)
        return stream
    calls = 0
    def authorize():
        nonlocal calls
        calls += 1
        if calls > 1: raise ProjectError("denied", "permission revoked while verifying", 403)
    with patch("gdp.asset_history_content.tempfile.SpooledTemporaryFile", side_effect=create):
        with pytest.raises(ProjectError) as error: open_case(media_history_case, authorize)
    assert error.value.status == 403 and streams and all(stream.closed for stream in streams)


def test_late_stream_authority_loss_stops_before_next_chunk_and_closes(tmp_path):
    case = make_case(tmp_path, source=PNG + b"x" * 300000)
    denied = False
    def authorize():
        if denied: raise ProjectError("denied", "late stream permission loss", 403)
    opened = open_case(case, authorize)
    iterator = opened.chunks(0, opened.size)
    assert next(iterator)
    denied = True
    with pytest.raises(ProjectError): next(iterator)
    assert opened.closed and opened.stream.closed


def test_empty_plain_file_is_verified_and_unsafe_filename_type_never_becomes_inline(tmp_path):
    case = make_case(tmp_path, source=b"", kind="file", mime="text/html", extension="html")
    opened = open_case(case)
    assert opened.size == 0 and opened.stream.read() == b""
    assert opened.media_type(False) == ("application/octet-stream", False)
    opened.close()
