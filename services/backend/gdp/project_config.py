"""Explicit runtime/storage configuration, with no startup filesystem writes."""

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


class ProjectError(ValueError):
    def __init__(self, code: str, message: str, status: int = 422, *,
                 details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
        self.details = details


def safe_path(value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or any(ord(char) < 32 for char in str(value)):
        raise ProjectError("invalid_path", "상위 이동이 없는 전체 폴더 경로를 입력해 주세요.")
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ProjectError(
                "linked_path", "바로가기나 연결 폴더 대신 실제 폴더를 선택해 주세요."
            )
    return path


def make_private(path: Path) -> None:
    """Create a folder and its missing parents for this user only.

    ``mkdir(parents=True)`` gives the parents the umask's mode, and those are checked as private later too.
    """
    missing = [path]
    while not missing[-1].parent.exists():
        missing.append(missing[-1].parent)
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)


def private_directory(path: Path) -> None:
    safe_path(path)
    make_private(path)
    if not path.is_dir():
        raise ProjectError("invalid_directory", "전용 저장 폴더를 사용할 수 없습니다.", 503)
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise ProjectError(
            "directory_permissions", "전용 상태 폴더의 접근 권한을 확인해 주세요.", 503
        )


@dataclass(frozen=True)
class ProjectSettings:
    state_dir: Path = ROOT / ".runtime" / "project-state"
    default_parent: Path = field(default_factory=Path.home)

    @classmethod
    def from_env(cls) -> "ProjectSettings":
        state = os.environ.get("GDP_PROJECT_STATE_DIR")
        return cls(
            state_dir=Path(state) if state else ROOT / ".runtime" / "project-state",
            default_parent=Path(os.environ.get("GDP_LOCAL_PROJECTS_PARENT", str(Path.home()))),
        )

    def validate(self) -> None:
        safe_path(self.state_dir)
        safe_path(self.default_parent)
