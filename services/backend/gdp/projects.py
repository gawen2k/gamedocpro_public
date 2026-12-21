"""Registered project spaces and safe, idempotent empty-project initialization."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import yaml

from gdp.project_config import ProjectError, ProjectSettings, private_directory, safe_path
from gdp.project_restore_binding import VerifiedProofIdentity
from gdp.project_contracts import (
    CreateProject,
    DirectoryEntry,
    DirectoryList,
    ProjectMetadata,
    ProjectView,
)

APP_ID = 0x50445052
REGISTRY_VERSION = 3
_REGISTRY_COLUMNS = {
    "projects": {"id", "repo", "metadata", "opened"},
    "creations": {"key", "digest", "space", "metadata"},
}
_REGISTRY_SCHEMA = (
    "CREATE TABLE projects (id TEXT PRIMARY KEY, repo TEXT NOT NULL UNIQUE, metadata TEXT NOT NULL, opened TEXT NOT NULL)",
    "CREATE TABLE creations (key TEXT PRIMARY KEY, digest TEXT NOT NULL, space TEXT NOT NULL UNIQUE, metadata TEXT NOT NULL)",
)
_DIRECTORIES = (
    "docs",
    "sheets",
    "settings",
    "assets/meta",
    "assets/blobs",
    "summaries/modules",
    "catalog/modules",
    "views",
    "redirects",
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _registry_error() -> ProjectError:
    return ProjectError("invalid_registry", "지원하는 프로젝트 목록 저장소가 아닙니다.", 503)


def _check_registry(connection: sqlite3.Connection) -> None:
    objects = connection.execute(
        "SELECT name,type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
    ).fetchall()
    if (
        connection.execute("PRAGMA application_id").fetchone()[0] != APP_ID
        or connection.execute("PRAGMA user_version").fetchone()[0] != REGISTRY_VERSION
        or {row[0] for row in objects if row[1] == "table"} != set(_REGISTRY_COLUMNS)
        or any(row[1] not in {"table", "index"} for row in objects)
        or any(
            {row[1] for row in connection.execute(f"PRAGMA table_info({table})")} != columns
            for table, columns in _REGISTRY_COLUMNS.items()
        )
    ):
        raise _registry_error()


def _upgrade_registry(connection: sqlite3.Connection) -> None:
    """Carry a version 1 or 2 list over in one transaction.

    Only lists whose every row belongs to this computer are rewritten. Any other
    file is refused and stays untouched.
    """
    if connection.execute("PRAGMA user_version").fetchone()[0] not in {1, 2}:
        return
    try:
        connection.execute("BEGIN IMMEDIATE")
        # Another process may have finished the upgrade while this one waited.
        if connection.execute("PRAGMA user_version").fetchone()[0] in {1, 2}:
            if (
                connection.execute("PRAGMA application_id").fetchone()[0] != APP_ID
                or connection.execute("SELECT 1 FROM projects WHERE storage<>'local'").fetchone()
                or connection.execute("SELECT 1 FROM creations WHERE actor<>'local'").fetchone()
            ):
                raise _registry_error()
            projects = connection.execute("SELECT id,repo,metadata,opened FROM projects").fetchall()
            creations = connection.execute("SELECT key,digest,space,metadata FROM creations").fetchall()
            # Children first: older lists hold tables that refer to projects.
            tables = [row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            for table in sorted(tables, key=lambda name: name == "projects"):
                connection.execute(f'DROP TABLE "{table}"')
            for statement in _REGISTRY_SCHEMA:
                connection.execute(statement)
            connection.executemany("INSERT INTO projects VALUES (?,?,?,?)", map(tuple, projects))
            connection.executemany("INSERT INTO creations VALUES (?,?,?,?)", map(tuple, creations))
            connection.execute(f"PRAGMA user_version={REGISTRY_VERSION}")
        connection.commit()
    except sqlite3.Error as error:
        connection.rollback()
        raise _registry_error() from error
    except BaseException:
        connection.rollback()
        raise


def folder_name(value: str | None) -> str:
    if (
        not value
        or len(value) > 100
        or value != value.strip()
        or value.startswith(".")
        or value.endswith(".")
        or any(char in value for char in '/\\:*?"<>|')
        or any(ord(char) < 32 for char in value)
        or value.split(".")[0].upper()
        in {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            *(f"COM{i}" for i in range(10)),
            *(f"LPT{i}" for i in range(10)),
        }
    ):
        raise ProjectError(
            "invalid_folder", "폴더 이름에 경로·특수문자·예약 이름을 사용할 수 없습니다."
        )
    return value


def _git(repo: Path, *args: str) -> str:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_LITERAL_PATHSPECS": "1",
        }
    )
    try:
        result = subprocess.run(
            [
                "git",
                "--no-pager",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "commit.gpgSign=false",
                "-c",
                "user.name=GameDocPro",
                "-c",
                "user.email=parkd@localhost",
                *args,
            ],
            cwd=repo,
            env=environment,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ProjectError(
            "git_unavailable", "Git 실행을 확인하고 다시 시도해 주세요.", 503
        ) from error
    if result.returncode:
        raise ProjectError("git_failed", "Git 초기화 또는 이력 확인을 완료하지 못했습니다.", 503)
    return result.stdout.decode("utf-8").strip()


def _write(path: Path, content: str) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def _flush_directory(path: Path) -> None:
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def read_metadata(repo: Path) -> ProjectMetadata:
    safe_path(repo)
    metadata = safe_path(repo / "project.yaml")
    git = safe_path(repo / ".git")
    if not git.is_dir() or not metadata.is_file() or metadata.stat().st_size > 16_384:
        raise ProjectError(
            "invalid_project", "프로젝트 설정과 Git 저장소가 있는 GameDocPro 폴더를 선택해 주세요."
        )
    try:
        return ProjectMetadata.model_validate(yaml.safe_load(metadata.read_text(encoding="utf-8")))
    except (ValueError, yaml.YAMLError) as error:
        raise ProjectError(
            "invalid_project", "프로젝트 설정 형식을 확인할 수 없습니다. 원본은 유지됩니다."
        ) from error


class ProjectStore:
    def __init__(self, settings: ProjectSettings) -> None:
        self.settings = settings
        self.database = settings.state_dir / "projects.sqlite3"
        self.lock = threading.RLock()

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        private_directory(self.settings.state_dir)
        safe_path(self.database)
        try:
            fd = os.open(self.database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            new = False
        else:
            os.close(fd)
            new = True
        if os.name != "nt" and self.database.stat().st_mode & 0o077:
            raise ProjectError(
                "registry_permissions", "프로젝트 목록 저장소의 접근 권한을 확인해 주세요.", 503
            )
        connection = sqlite3.connect(self.database, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            if new:
                connection.execute(f"PRAGMA application_id={APP_ID}")
                for statement in _REGISTRY_SCHEMA:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={REGISTRY_VERSION}")
                connection.commit()
            _upgrade_registry(connection)
            _check_registry(connection)
            with connection:
                yield connection
        finally:
            connection.close()

    def _local_path(self, value: str) -> Path:
        path = safe_path(value)
        if path.is_relative_to(self.settings.state_dir):
            raise ProjectError(
                "protected_path", "서비스 전용 공간 밖의 로컬 폴더를 선택해 주세요.", 403
            )
        return path

    def directories(self, value: str | None) -> DirectoryList:
        path = self._local_path(value or str(self.settings.default_parent))
        if not path.is_dir():
            raise ProjectError("directory_missing", "폴더가 없거나 열 수 없습니다.", 404)
        entries = []
        with os.scandir(path) as iterator:
            for item in iterator:
                if item.name.startswith(".") or not item.is_dir(follow_symlinks=False):
                    continue
                try:
                    child = self._local_path(item.path)
                except ProjectError:
                    continue
                entries.append(DirectoryEntry(name=item.name, path=str(child)))
                if len(entries) > 500:
                    break
        entries.sort(key=lambda item: item.name.casefold())
        return DirectoryList(
            path=str(path),
            parent=str(path.parent) if path.parent != path else None,
            items=entries[:500],
            has_more=len(entries) > 500,
        )

    def _view(self, row: sqlite3.Row) -> ProjectView:
        metadata = ProjectMetadata.model_validate_json(str(row["metadata"]))
        available, committed = False, False
        try:
            repo = safe_path(str(row["repo"]))
            current = read_metadata(repo)
            if current.id == metadata.id:
                metadata = current
                available = True
                committed = bool(
                    re.fullmatch(r"[a-f0-9]{40,64}", _git(repo, "rev-parse", "--verify", "HEAD"))
                )
        except (OSError, ProjectError):
            pass
        return ProjectView(
            id=metadata.id,
            name=metadata.name,
            description=metadata.description,
            created_at=metadata.created_at,
            last_opened_at=str(row["opened"]),
            local_path=str(row["repo"]),
            availability="available" if available else "unavailable",
            saved=available,
            has_git_history=committed,
        )

    def list(self) -> list[ProjectView]:
        if not self.database.exists() and not self.database.is_symlink():
            return []
        with self.lock, self._db() as db:
            rows = db.execute("SELECT * FROM projects ORDER BY opened DESC,id").fetchall()
            return [self._view(row) for row in rows]

    def get(self, project_id: str, *, opened: bool = False) -> ProjectView:
        if not self.database.exists() and not self.database.is_symlink():
            raise ProjectError("project_missing", "프로젝트를 찾을 수 없습니다.", 404)
        with self.lock, self._db() as db:
            row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                raise ProjectError("project_missing", "프로젝트를 찾을 수 없습니다.", 404)
            result = self._view(row)
            if result.availability != "available":
                raise ProjectError(
                    "project_unavailable",
                    "프로젝트 폴더를 열 수 없습니다. 경로와 연결 상태를 확인해 주세요.",
                    409,
                )
            if opened:
                now = utc_now()
                db.execute("UPDATE projects SET opened=? WHERE id=?", (now, project_id))
                result.last_opened_at = now
            return result

    def workspace_paths(self, project_id: str) -> tuple[Path, Path]:
        """Resolve registered originals and isolated runtime state.

        An externally connected repository stays in place. Its state belongs to
        this registry rather than to an assumed sibling directory.
        """
        self.get(project_id)
        with self.lock, self._db() as db:
            row = db.execute("SELECT repo FROM projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                raise ProjectError("project_missing", "프로젝트를 찾을 수 없습니다.", 404)
            repo = safe_path(str(row["repo"]))
            if read_metadata(repo).id != project_id:
                raise ProjectError(
                    "project_identity_changed", "프로젝트 식별자가 변경됐습니다.", 409
                )
            state = self.settings.state_dir / "workspaces" / project_id
            from gdp.project_restore_registration import read_registration
            restored = read_registration(self, project_id)
            if restored is not None:
                if restored["status"] != "published" or restored["repo"] != str(repo):
                    raise ProjectError("restore_incomplete", "원래 복원 요청에서 등록을 완료해 주세요.", 409)
                state = Path(restored["state"])
            creation = db.execute(
                "SELECT metadata, space FROM creations WHERE space=?", (str(repo.parent),)
            ).fetchone()
            if (
                restored is None and creation is not None
                and ProjectMetadata.model_validate_json(str(creation["metadata"])).id == project_id
                and repo == Path(str(creation["space"])) / "repo"
            ):
                state = repo.parent / "state" / "workspace"
            state = safe_path(state)
            if state.is_relative_to(repo) or repo.is_relative_to(state):
                raise ProjectError(
                    "workspace_state_overlap", "원본과 작업 상태를 분리해 주세요.", 409
                )
            return repo, state

    def review_restore(self, parent_path: str, folder_name: str, project_id: str) -> dict[str, object]:
        from gdp.project_restore_registration import review_restore
        return review_restore(self, parent_path, folder_name, project_id)

    def publish_restored(self, stage_path: Path, *, project_id: str, parent_path: str, folder_name: str,
                         source_sha256: str, manifest_digest: str, restore_id: str, request_id: str,
                         idempotency_key: str, authorize: Callable[[], None] | None = None,
                         expected_parent: tuple[int, int] | None = None,
                         disk: Callable[[int], None] | None = None) -> ProjectView:
        from gdp.project_restore_registration import publish_restored
        return publish_restored(self, stage_path, project_id=project_id, parent_path=parent_path, folder_name=folder_name,
            source_sha256=source_sha256, manifest_digest=manifest_digest, restore_id=restore_id,
            request_id=request_id, idempotency_key=idempotency_key, authorize=authorize, expected_parent=expected_parent, disk=disk)

    def verified_state_binding(self, project_id: str) -> VerifiedProofIdentity | None:
        from gdp.project_restore_registration import verified_state_binding
        return verified_state_binding(self, project_id)

    def activate_restored(self, project_id: str, *, expected_restore_id: str,
                         authorize: Callable[[], None] | None = None) -> ProjectView:
        from gdp.project_restore_registration import activate_restored
        return activate_restored(self, project_id, expected_restore_id=expected_restore_id, authorize=authorize)

    def create(
        self,
        payload: CreateProject,
        key: str,
        *,
        authorize: Callable[[], None] | None = None,
    ) -> ProjectView:
        metadata = ProjectMetadata(
            id=f"proj_{uuid.uuid4().hex}",
            name=payload.name,
            description=payload.description,
            created_at=utc_now(),
        )
        digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
        with self.lock:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                if authorize:
                    authorize()
                previous = db.execute(
                    "SELECT * FROM creations WHERE key=?", (key,)
                ).fetchone()
                if previous:
                    if previous["digest"] != digest:
                        raise ProjectError(
                            "idempotency_conflict",
                            "같은 생성 요청의 내용이 변경됐습니다. 새 요청으로 시도해 주세요.",
                            409,
                        )
                    metadata = ProjectMetadata.model_validate_json(str(previous["metadata"]))
                    space = safe_path(str(previous["space"]))
                else:
                    parent = self._local_path(payload.parent_path)
                    if not parent.is_dir():
                        raise ProjectError(
                            "directory_missing", "먼저 존재하는 상위 폴더를 선택해 주세요."
                        )
                    if any(
                        (part / "project.yaml").exists()
                        or (part / "repo/project.yaml").exists()
                        for part in (parent, *parent.parents)
                    ):
                        raise ProjectError(
                            "nested_project",
                            "기존 프로젝트 밖에 새 프로젝트 폴더를 만들어 주세요.",
                        )
                    space = safe_path(parent / folder_name(payload.folder_name))
                    if space.exists():
                        raise ProjectError(
                            "path_exists",
                            "이미 있는 폴더입니다. 다른 이름을 쓰거나 기존 프로젝트를 열어 주세요.",
                            409,
                        )
                    try:
                        db.execute(
                            "INSERT INTO creations VALUES (?, ?, ?, ?)",
                            (key, digest, str(space), metadata.model_dump_json()),
                        )
                    except sqlite3.IntegrityError as error:
                        raise ProjectError(
                            "path_reserved", "해당 폴더의 생성 요청이 이미 있습니다.", 409
                        ) from error
            # Reservation is durable before touching a project. This second transaction
            # also serializes initialization across multiple store instances.
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                if authorize:
                    authorize()
                existing = db.execute(
                    "SELECT * FROM projects WHERE id=?", (metadata.id,)
                ).fetchone()
                if existing is not None:
                    result = self._view(existing)
                    if result.availability != "available":
                        raise ProjectError(
                            "project_unavailable",
                            "이전에 생성한 프로젝트 폴더를 확인해 주세요.",
                            409,
                        )
                    return result
                if space.exists():
                    marker = safe_path(space / "state/creation.json")
                    if not marker.is_file() or marker.stat().st_size > 4096:
                        raise ProjectError(
                            "creation_incomplete",
                            "이전 생성 상태를 확인해야 합니다. 기존 폴더는 보존했습니다.",
                            409,
                        )
                    try:
                        value = json.loads(marker.read_text(encoding="utf-8"))
                    except ValueError as error:
                        raise ProjectError(
                            "creation_incomplete", "이전 생성 상태를 확인해야 합니다.", 409
                        ) from error
                    if (
                        value != {"project_id": metadata.id, "request_digest": digest}
                        or read_metadata(space / "repo") != metadata
                    ):
                        raise ProjectError(
                            "creation_conflict",
                            "폴더 내용이 생성 요청과 다릅니다. 기존 폴더는 보존했습니다.",
                            409,
                        )
                    _git(space / "repo", "rev-parse", "--verify", "HEAD")
                else:
                    self._initialize(space, metadata, digest)
                if authorize:
                    authorize()
                self._register(db, space / "repo", metadata)
            return self.get(metadata.id)

    def _initialize(self, space: Path, metadata: ProjectMetadata, digest: str) -> None:
        stage = safe_path(space.parent / f".parkd-create-{metadata.id}")
        try:
            stage.mkdir(mode=0o700)
        except FileExistsError as error:
            raise ProjectError(
                "creation_incomplete",
                "이전에 중단된 생성 폴더가 있습니다. 복구 확인이 필요합니다.",
                409,
            ) from error
        try:
            repo = stage / "repo"
            for name in ("repo", "state", "cache"):
                (stage / name).mkdir(mode=0o700)
            files = {
                "project.yaml": yaml.safe_dump(
                    metadata.model_dump(), allow_unicode=True, sort_keys=True
                ),
                ".gitignore": "*.tmp\n.DS_Store\nThumbs.db\n",
                ".gitattributes": "* text=auto eol=lf\n",
                "catalog/root.json": json.dumps(
                    {"format_version": 1, "modules": [], "project_id": metadata.id},
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                # i18n-ignore: file content written into the new project
                "summaries/project.md": "# 프로젝트 요약\n\n아직 등록된 기획이 없습니다.\n",
            }
            for directory in _DIRECTORIES:
                (repo / directory).mkdir(parents=True, exist_ok=True)
                files[f"{directory}/.gitkeep"] = ""
            for name, content in files.items():
                _write(repo / name, content)
            template = stage / "state/empty-git-template"
            template.mkdir()
            _git(repo, "init", f"--template={template}", "--initial-branch=main")
            _git(repo, "add", "--", *sorted(files))
            _git(
                repo,
                "commit",
                "-m",
                f"project: initialize empty workspace\n\nProject-ID: {metadata.id}\nActor: GameDocPro project initialization",
            )
            _write(
                stage / "state/creation.json",
                json.dumps({"project_id": metadata.id, "request_digest": digest}, sort_keys=True)
                + "\n",
            )
            for directory_path in sorted(
                (item for item in stage.rglob("*") if item.is_dir()), reverse=True
            ):
                _flush_directory(directory_path)
            _flush_directory(stage)
            if space.exists():
                raise ProjectError("path_exists", "선택한 폴더가 생성 중에 변경됐습니다.", 409)
            # mkdir reserves the destination without replacing even an empty user folder.
            # Rename into that reservation only while it still belongs to this call.
            space.mkdir(mode=0o700)
            try:
                if os.name == "nt":
                    # Windows rename refuses every existing destination, even empty
                    # directories. After releasing our reservation it still cannot
                    # replace a directory created by another caller.
                    space.rmdir()
                stage.rename(space)
            except OSError:
                if os.name != "nt":
                    space.rmdir()
                raise
            _flush_directory(space.parent)
        except BaseException:
            # Only this invocation's unpublished temporary files are disposable.
            if stage.is_dir() and not stage.is_symlink():
                shutil.rmtree(stage)
            raise

    @staticmethod
    def _register(db: sqlite3.Connection, repo: Path, metadata: ProjectMetadata) -> None:
        db.execute(
            "INSERT INTO projects VALUES (?, ?, ?, ?)",
            (metadata.id, str(repo), metadata.model_dump_json(), utc_now()),
        )

    def connect(self, value: str) -> ProjectView:
        path = self._local_path(value)
        repo = path / "repo" if (path / "repo/project.yaml").exists() else path
        metadata = read_metadata(repo)
        # A copied restored folder cannot mint a new logical proof binding.
        if (repo.parent / "restore-publication.json").exists():
            from gdp.project_restore_registration import read_registration
            restored = read_registration(self, metadata.id)
            if restored is None or restored["repo"] != str(repo) or restored["status"] != "published":
                raise ProjectError("restore_binding_invalid", "원래 백업으로 검증된 복원 절차를 사용해 주세요.", 409)
        _git(repo, "rev-parse", "--verify", "HEAD")
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM projects WHERE id=? OR repo=?", (metadata.id, str(repo))
            ).fetchone()
            if existing:
                if existing["id"] != metadata.id or existing["repo"] != str(repo):
                    raise ProjectError(
                        "project_conflict",
                        "같은 ID의 프로젝트가 다른 위치에 등록되어 있습니다.",
                        409,
                    )
            else:
                self._register(db, repo, metadata)
        return self.get(metadata.id, opened=True)
