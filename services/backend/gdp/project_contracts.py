"""Initial project metadata and the closed onboarding API contract."""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
)


class ProjectModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class BaseWorldLink(ProjectModel):
    """Another project whose modules this project builds on (ADR 0127)."""

    project_id: str = Field(pattern=r"^proj_[a-f0-9]{32}$")
    modules: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(min_length=1, max_length=10)

    @field_validator("modules")
    @classmethod
    def unique_modules(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("duplicate base world module")
        return value


class ProjectMetadata(ProjectModel):
    format_version: Literal[1] = 1
    id: str = Field(pattern=r"^proj_[a-f0-9]{32}$")
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=2000)
    created_at: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T.*Z$")
    base_world: BaseWorldLink | None = None

    @model_serializer(mode="wrap")
    def without_empty_link(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A project without a base world keeps the exact project.yaml it had before ADR 0127."""
        value: dict[str, Any] = handler(self)
        if value.get("base_world") is None:
            value.pop("base_world", None)
        return value

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        if not value.strip() or any(ord(char) < 32 for char in value):
            raise ValueError("A project name must be a nonempty single line")
        return value.strip()

    @field_validator("created_at")
    @classmethod
    def valid_time(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value


class CreateProject(ProjectModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=2000)
    parent_path: str = Field(min_length=1, max_length=4096)
    folder_name: str = Field(min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        return ProjectMetadata.valid_name(value)


class ConnectProject(ProjectModel):
    path: str = Field(min_length=1, max_length=4096)


class ProjectView(ProjectModel):
    id: str
    name: str
    description: str
    local_path: str
    created_at: str
    last_opened_at: str
    availability: Literal["available", "unavailable"]
    saved: bool
    has_git_history: bool
    synced: Literal[False] = False


class ProjectList(ProjectModel):
    items: list[ProjectView]


class ProjectConfig(ProjectModel):
    default_parent: str


class EmptyInput(ProjectModel):
    pass


class DirectoryEntry(ProjectModel):
    name: str
    path: str


class DirectoryList(ProjectModel):
    path: str
    parent: str | None
    items: list[DirectoryEntry]
    has_more: bool


PROJECT_SCHEMAS: dict[str, type[BaseModel]] = {
    "project": ProjectMetadata,
    "project-create": CreateProject,
    "project-connect": ConnectProject,
    "project-view": ProjectView,
    "project-list": ProjectList,
    "project-config": ProjectConfig,
    "project-directories": DirectoryList,
}
