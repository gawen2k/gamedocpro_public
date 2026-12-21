"""External AI document tools of the shared planning catalog (ADR 0111 C).

``create_document`` and ``edit_document`` save through the Mutation Engine's common planner
(``document_edit_mutation``) exactly like manual edits: the result is saved, not committed,
and the user commits it on the changes screen. ``list_working_changes`` reads the same
uncommitted files and diffs as the web's ``GET /git/changes``.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from gdp import document_edit_mutation, resource_restore
from gdp.contracts import (
    MEDIA_SECTION_TEXT_FIELDS, MEDIA_SECTION_TEXT_LIMIT, Digest, Id, MediaAlign, MediaWidth,
    StrictModel, json_digest, new_id, require_prefix,
)
from gdp.document_aliases import MAX_ALIASES, resolve_document_target
from gdp.document_sections import plan_append_to_section, plan_replace_section, resolve_section
from gdp.git_changes import (
    GitFileDiff,
    GitWorkingChanges,
    build_working_changes,
    build_working_diff,
    link_groups,
)
from gdp.markdown_outline import markdown_headings
from gdp.markdown_split import split_markdown_by_heading
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError

Json = dict[str, object]
RequestKey = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{16,100}$",
                                  description="멱등 키입니다. 응답을 잃으면 같은 키와 같은 입력으로 다시 부릅니다.")]
BlockBody = Annotated[str, Field(max_length=1_048_576)]
Title = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\r\n]*\S[^\r\n]*$")]
Summary = Annotated[str, Field(max_length=2000)]
Tag = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[^\r\n]*\S[^\r\n]*$")]
Tags = Annotated[list[Tag], Field(max_length=50)]
Alias = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^\S(?:[^\r\n]*\S)?$")]
Aliases = Annotated[list[Alias], Field(max_length=MAX_ALIASES)]
SplitLevel = Annotated[int, Field(ge=1, le=6)]
MAX_NEW_BLOCKS = 200
MAX_DIFF_PATHS = 10


def _unique_tags(tags: list[str] | None) -> None:
    if tags is not None and len(set(tags)) != len(tags):
        raise ValueError("duplicate tag")


def _unique_aliases(aliases: list[str] | None) -> None:
    if aliases is not None and len(set(aliases)) != len(aliases):
        raise ValueError("duplicate alias")


Module = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")]
# The server this write is meant for (serverInfo.name, e.g. gamedocpro-local). A different server refuses
# the write with environment_mismatch, so a write meant for another server saves nothing.
ExpectedServer = Annotated[str, Field(
    pattern=r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$",
    description="이 쓰기를 보낼 서버 이름(serverInfo.name, open_project의 server.name, 예: gamedocpro-local)입니다. "
    "넣으면 연결된 서버와 다를 때 environment_mismatch(409)로 거부합니다.")]


class CreateDocumentTool(StrictModel):
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    title: Title
    module: Annotated[Module, Field(description="문서를 둘 모듈입니다. 기본값은 general입니다.")] = "general"
    status: Annotated[Literal["idea", "draft", "review"],
                      Field(description="새 문서의 기획 상태입니다. 기본값은 draft입니다.")] = "draft"
    summary: Summary = ""
    tags: Tags = Field(default_factory=list)
    aliases: Aliases = Field(
        default_factory=list,
        description="선택. 문서를 짧은 고정 이름(예: kb-tools, face-spec)으로 찾을 별칭 목록입니다(최대 20개).")
    blocks: list[BlockBody] | None = Field(
        default=None, min_length=1, max_length=MAX_NEW_BLOCKS,
        description="본문을 순서대로 나눈 Markdown 텍스트 블록입니다(markdown과 둘 중 하나만 지정). "
        "다른 문서 내부 링크는 [제목](gd://doc/<doc_id>) 또는 [제목](doc:<doc_id>)를 씁니다. "
        "지원: 제목(H1~H6)·문단·줄바꿈·강조·목록/중첩 목록·인용문·인라인/펜스 코드·단순 표·링크·구분선. "
        "strict가 true면 HTML·자동 링크·이미지·각주·수식·체크 목록·단독 대괄호·들여쓰기 코드 블록을 거부하며, "
        "strict가 false면 지시문(:::·{{gd-)과 닫히지 않은 코드 펜스만 막고 원문 글자 그대로 저장합니다.")
    markdown: BlockBody | None = Field(
        default=None,
        description="선택. 한 덩어리 Markdown 본문입니다(blocks와 둘 중 하나만 지정). "
        "split_heading_level 단계 이하 최상위 제목마다 블록을 자동으로 나눕니다.")
    split_heading_level: SplitLevel | None = Field(
        default=2,
        description="markdown 입력 시 이 단계 이하 최상위 제목(기본 2 = H1·H2)마다 블록을 나눕니다. "
        "null이면 나누지 않고 블록 하나로 둡니다.")
    strict: bool = Field(
        default=True,
        description="true(기본): 표준 편집기 Markdown만 허용합니다. false: 지시문(:::·{{gd-)과 닫히지 않은 코드 펜스만 막고 "
        "<ID>·[x, z]·체크 목록·각주 등 일반 Markdown을 원문 글자 그대로 저장합니다.")
    dry_run: bool = Field(
        default=False,
        description="true면 저장하지 않고 블록 분할 결과와 Markdown 검증 오류 전체(issues)만 돌려줍니다. request_key를 쓰지 않습니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        _unique_tags(self.tags)
        _unique_aliases(self.aliases)
        if (self.blocks is None) == (self.markdown is None):
            raise ValueError("provide exactly one of blocks or markdown")
        return self


class CreateDocumentItem(StrictModel):
    """One document entry inside ``create_documents`` (ADR 0125)."""
    title: Title
    module: Module = "general"
    status: Literal["idea", "draft", "review"] = "draft"
    summary: Summary = ""
    tags: Tags = Field(default_factory=list)
    aliases: Aliases = Field(default_factory=list)
    blocks: list[BlockBody] | None = Field(default=None, min_length=1, max_length=MAX_NEW_BLOCKS)
    markdown: BlockBody | None = Field(default=None)
    split_heading_level: SplitLevel | None = Field(default=2)
    strict: bool = Field(default=True)

    @model_validator(mode="after")
    def valid(self) -> Self:
        _unique_tags(self.tags)
        _unique_aliases(self.aliases)
        if (self.blocks is None) == (self.markdown is None):
            raise ValueError("provide exactly one of blocks or markdown")
        return self


class CreateDocumentsTool(StrictModel):
    """Create several documents atomically in one save, or validate them with ``dry_run`` (ADR 0125)."""
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    dry_run: bool = Field(
        default=False,
        description="true면 저장하지 않고 모든 문서의 블록 분할·Markdown 검증 결과만 돌려줍니다. request_key를 쓰지 않습니다.")
    documents: list[CreateDocumentItem] = Field(
        min_length=1, max_length=50,
        description="한 번에 만들 문서 목록입니다(1~50개, 전체 새 블록 합계 1,000개 이하). "
        "하나라도 검증에 실패하면 어떤 문서도 저장하지 않습니다.")


class ReplaceSectionTool(StrictModel):
    """Replace one heading-addressed section of a document, preserving fixed IDs and digest checks (ADR 0125)."""
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    document_id: Id | None = Field(default=None, description="고칠 문서의 고정 ID입니다(document_alias와 둘 중 하나 필수).")
    document_alias: Alias | None = Field(default=None, description="고칠 문서의 별칭입니다(document_id와 둘 중 하나 필수).")
    heading: Annotated[str, Field(min_length=1, max_length=300, pattern=r"^[^\r\n]*\S[^\r\n]*$")] = Field(
        description="교체할 장의 제목 글 또는 '상위 > 하위' 경로입니다.")
    level: SplitLevel | None = Field(default=None, description="선택. 같은 이름의 제목이 여러 단계에 있을 때 제목 단계(1~6)로 좁힙니다.")
    expected_digest: Digest = Field(description="read_section·read_source·get_document_outline으로 읽은 문서 digest입니다.")
    body: BlockBody = Field(description="장을 대체할 새 Markdown 본문입니다.")
    include_subsections: bool = Field(
        default=True,
        description="true(기본): 하위 제목까지 장 전체를 교체합니다. false: 다음 어떤 제목이 나오기 직전 본문만 교체합니다.")
    preserve_heading: bool = Field(
        default=True,
        description="true(기본): 새 body가 제목 줄로 시작하지 않으면 기존 제목 줄을 자동으로 유지합니다.")
    split_heading_level: SplitLevel | None = Field(
        default=None,
        description="선택. 새 body를 이 단계 이하 제목마다 여러 블록으로 나눕니다. 기본 null은 블록 하나입니다.")
    strict: bool = Field(
        default=True,
        description="true(기본): 표준 편집기 Markdown만 허용합니다. false: 일반 Markdown을 원문 그대로 저장합니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        if (self.document_id is None) == (self.document_alias is None):
            raise ValueError("provide exactly one of document_id or document_alias")
        if self.document_id is not None:
            require_prefix(self.document_id, "doc")
        return self


class AppendToSectionTool(StrictModel):
    """Append Markdown content to the end of a heading-addressed section (ADR 0125)."""
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    document_id: Id | None = Field(default=None, description="고칠 문서의 고정 ID입니다(document_alias와 둘 중 하나 필수).")
    document_alias: Alias | None = Field(default=None, description="고칠 문서의 별칭입니다(document_id와 둘 중 하나 필수).")
    heading: Annotated[str, Field(min_length=1, max_length=300, pattern=r"^[^\r\n]*\S[^\r\n]*$")] = Field(
        description="내용을 덧붙일 장의 제목 글 또는 '상위 > 하위' 경로입니다.")
    level: SplitLevel | None = Field(default=None, description="선택. 제목 단계(1~6)로 좁힙니다.")
    expected_digest: Digest = Field(description="read_section·read_source·get_document_outline으로 읽은 문서 digest입니다.")
    body: BlockBody = Field(description="장 끝에 덧붙일 Markdown 내용입니다.")
    include_subsections: bool = Field(
        default=True,
        description="true(기본): 하위 절이 끝난 장 맨 뒤에 붙입니다. false: 이 제목의 직속 본문 끝(첫 하위 제목 앞)에 붙입니다.")
    as_new_block: bool = Field(
        default=True,
        description="true(기본): 기존 블록을 건드리지 않고 새 블록으로 장 끝에 추가합니다. false: 마지막 텍스트 블록 끝에 이어 붙입니다.")
    strict: bool = Field(
        default=True,
        description="true(기본): 표준 편집기 Markdown만 허용합니다. false: 일반 Markdown을 원문 그대로 저장합니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        if (self.document_id is None) == (self.document_alias is None):
            raise ValueError("provide exactly one of document_id or document_alias")
        if self.document_id is not None:
            require_prefix(self.document_id, "doc")
        return self


class ReplaceBlockEdit(StrictModel):
    op: Literal["replace_block"]
    block_id: Id
    body: BlockBody = Field(
        description="교체할 Markdown 블록 본문입니다. 다른 문서 링크는 [제목](gd://doc/<doc_id>) 또는 [제목](doc:<doc_id>)를 씁니다. "
        "strict가 true면 HTML·이미지·각주·수식·체크 목록·단독 대괄호·들여쓰기 코드를 거부하고, false면 지시문과 닫히지 않은 펜스만 막습니다.")
    expected_block_digest: Digest | None = Field(
        default=None, description="선택. 블록만 읽었다면 read_source가 준 그 블록의 digest입니다.")
    strict: bool = Field(default=True, description="false면 지시문·미닫힘 펜스 외의 일반 Markdown을 원문 그대로 저장합니다.")


class InsertBlocksEdit(StrictModel):
    op: Literal["insert_blocks"]
    after_block_id: Id | None = Field(description="이 블록 바로 뒤에 넣습니다. null이면 문서 맨 앞에 넣습니다.")
    blocks: list[BlockBody] = Field(
        min_length=1, max_length=MAX_NEW_BLOCKS,
        description="순서대로 넣을 새 Markdown 텍스트 블록입니다. create_document.blocks와 같은 Markdown 지원 범위를 따릅니다.")
    strict: bool = Field(default=True, description="false면 지시문·미닫힘 펜스 외의 일반 Markdown을 원문 그대로 저장합니다.")


class DeleteBlockEdit(StrictModel):
    op: Literal["delete_block"]
    block_id: Id
    expected_block_digest: Digest | None = None


class SetMediaLayoutEdit(StrictModel):
    """Edit the layout or accompanying text of a media block."""
    op: Literal["set_media_layout"]
    block_id: Id = Field(description="배치를 바꿀 미디어 삽입 블록(:::gd-media{#blk_...})의 고정 ID입니다.")
    align: MediaAlign | None = Field(
        default=None, description="left·center·right. left·right면 뒤따르는 텍스트가 이미지 옆에 놓입니다. "
        "null이면 속성을 지워 자동(가운데)으로 둡니다. 이 필드를 빼면 지금 값을 그대로 둡니다.")
    width: MediaWidth | None = Field(
        default=None, description="문서 본문 폭 기준 1~100% (소수점 둘째 자리까지). null이면 속성을 지워 자동 크기로 둡니다. "
        "이 필드를 빼면 지금 값을 그대로 둡니다.")
    body: str = Field(
        default="", max_length=2000,
        description="이미지 기본 텍스트. 좌우 배치에서는 이미지 옆에, 가운데·자동 배치에서는 아래에 표시합니다. 빈 문자열은 지우고 생략하면 보존합니다.",
    )
    text_above: str = Field(default="", max_length=MEDIA_SECTION_TEXT_LIMIT, description="이미지 위에 표시할 평문입니다. 빈 문자열로 지웁니다.")
    text_below: str = Field(default="", max_length=MEDIA_SECTION_TEXT_LIMIT, description="이미지 아래에 표시할 평문입니다. 빈 문자열로 지웁니다.")
    expected_block_digest: Digest | None = Field(
        default=None, description="선택. 블록만 읽었다면 read_source가 준 그 블록의 digest입니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        if not {"align", "width", "body", *MEDIA_SECTION_TEXT_FIELDS} & self.model_fields_set:
            raise ValueError("set layout or image text")
        return self


MAX_MEDIA_CONTEXT = 2000


class InsertMediaEdit(StrictModel):
    """Insert an existing media asset as a new media block (ADR 0118). The asset itself is unchanged."""
    op: Literal["insert_media"]
    after_block_id: Id | None = Field(description="이 블록 바로 뒤에 넣습니다. null이면 문서 맨 앞에 넣습니다.")
    asset_id: Id = Field(description="넣을 미디어의 고정 ID(asset_...)입니다. search_project·get_project_structure로 찾은 "
                         "현재 프로젝트의 미디어여야 하며, 지어내지 않습니다.")
    context: Annotated[str, Field(max_length=MAX_MEDIA_CONTEXT)] = Field(
        default="", description="선택. 이 문서에서 이 미디어를 쓰는 이유(미디어 블록 본문)입니다. 2,000자 이하이며 "
        "':::'로 시작하는 줄은 쓸 수 없습니다.")
    align: MediaAlign | None = Field(default=None, description="선택. left·center·right. 사용자가 요청했을 때만 정합니다.")
    width: MediaWidth | None = Field(default=None, description="선택. 1~100% (소수점 둘째 자리까지). 사용자가 요청했을 때만 정합니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        require_prefix(self.asset_id, "asset")
        return self


def _new_block_count(operations: list[object]) -> int:
    """New block IDs an operation list needs: text blocks and inserted media blocks."""
    return sum(len(item.blocks) if isinstance(item, InsertBlocksEdit) else 1
               for item in operations if isinstance(item, (InsertBlocksEdit, InsertMediaEdit)))


def _media_operation(item: InsertMediaEdit, block_id: str) -> dict[str, object]:
    return {"op": "insert_media", "after_block_id": item.after_block_id, "block_id": block_id,
            "asset_id": item.asset_id, "context": item.context, "align": item.align, "width": item.width}


class UpdateMetadataEdit(StrictModel):
    op: Literal["update_metadata"]
    title: Title | None = None
    summary: Summary | None = None
    tags: Tags | None = Field(default=None, description="태그 전체를 이 목록으로 바꿉니다.")
    aliases: Aliases | None = Field(default=None, description="문서 별칭 전체를 이 목록으로 바꿉니다(최대 20개).")
    status: Annotated[Literal["idea", "draft", "review", "approved", "archived"],
                      Field(description="허용된 상태 전이만 됩니다.")] | None = None
    module: Annotated[Module, Field(
        description="문서를 이 모듈로 옮깁니다(파일이 docs/<module>/로 이동). 고정 ID와 링크는 그대로입니다. "
        "상대 경로 링크가 있으면 거부됩니다.")] | None = None

    @model_validator(mode="after")
    def valid(self) -> Self:
        _unique_tags(self.tags)
        _unique_aliases(self.aliases)
        if not self.model_dump(exclude_none=True, exclude={"op"}):
            raise ValueError("update at least one field")
        return self


DocumentEdit = Annotated[ReplaceBlockEdit | InsertBlocksEdit | DeleteBlockEdit | UpdateMetadataEdit | SetMediaLayoutEdit
                         | InsertMediaEdit, Field(discriminator="op")]
_BLOCK_EDITS = (ReplaceBlockEdit, DeleteBlockEdit, SetMediaLayoutEdit)


class EditDocumentTool(StrictModel):
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    document_id: Id
    expected_digest: Digest = Field(description="read_source로 문서 전체를 읽었을 때 reference.digest 값입니다.")
    operations: list[DocumentEdit] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def valid(self) -> Self:
        require_prefix(self.document_id, "doc")
        targets = [item.block_id for item in self.operations if isinstance(item, _BLOCK_EDITS)]
        if len(set(targets)) != len(targets):
            raise ValueError("one operation per block")
        if sum(isinstance(item, UpdateMetadataEdit) for item in self.operations) > 1:
            raise ValueError("one metadata update")
        if _new_block_count(list(self.operations)) > MAX_NEW_BLOCKS:
            raise ValueError("too many new blocks")
        return self


MAX_BATCH_DOCUMENTS = 50
MAX_BATCH_OPERATIONS = 500
MAX_BATCH_NEW_BLOCKS = 1000
MAX_MOVED_BLOCKS = 50


class MoveBlocksEdit(StrictModel):
    """Move fixed blocks from another listed document (or reorder within this one), keeping IDs and bytes."""
    op: Literal["move_blocks"]
    source_document_id: Id = Field(description="출발 문서입니다. documents에 expected_digest와 함께 있어야 합니다. "
                                   "이 문서와 같으면 문서 안 순서 바꾸기입니다.")
    block_ids: list[Id] = Field(min_length=1, max_length=MAX_MOVED_BLOCKS,
                                description="옮길 고정 블록 ID입니다. 출발 문서의 본문 순서대로 옮깁니다.")
    after_block_id: Id | None = Field(description="이 문서에서 이 블록 바로 뒤에 넣습니다. null이면 문서 맨 앞입니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        require_prefix(self.source_document_id, "doc")
        if len(set(self.block_ids)) != len(self.block_ids):
            raise ValueError("duplicate moved block")
        if self.after_block_id is not None and self.after_block_id in self.block_ids:
            raise ValueError("after_block_id is a moved block")
        return self


MAX_DELETED_DOCUMENTS = 20
MAX_DELETED_MEDIA = 100
MAX_RESTORED_DOCUMENTS = resource_restore.MAX_RESTORED_DOCUMENTS
MAX_RESTORED_MEDIA = resource_restore.MAX_RESTORED_MEDIA


class DeleteDocumentEdit(StrictModel):
    """Delete this whole document (ADR 0120): its file goes; nothing else changes."""
    op: Literal["delete_document"] = Field(description=(
        "이 문서 전체를 지웁니다. 사용자가 이 문서의 삭제를 명시적으로 요청한 경우에만 씁니다. 이 문서의 연산은 "
        "이것 하나만 둡니다. 다른 문서가 같은 호출의 move_blocks로 가져간 블록은 남고 나머지 블록은 함께 지워집니다."))


class DeleteMediaItem(StrictModel):
    """One asset to delete (ADR 0120)."""
    asset_id: Id = Field(description="지울 미디어의 고정 ID입니다.")
    expected_digest: Digest | None = Field(
        default=None, description="선택. 미디어 메타 digest(get_project_structure·find_references 등으로 읽은 값)입니다. "
        "넣으면 읽은 뒤 바뀐 미디어는 stale_digest(412)로 거부합니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        require_prefix(self.asset_id, "asset")
        return self


class RestoreDeletedItem(StrictModel):
    """One document or asset deleted before a commit, to restore from HEAD (ADR 0120 되살리기)."""
    kind: Literal["document", "media"] = Field(description="document(문서) 또는 media(미디어)입니다.")
    id: Id = Field(description="되살릴 문서(doc_…)·미디어(asset_…)의 고정 ID입니다. list_working_changes의 "
                   "files[].restorable에 나옵니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        require_prefix(self.id, "doc" if self.kind == "document" else "asset")
        return self


class SyncFileNameEdit(StrictModel):
    """Rename this document's file after its current title (ADR 0126); nothing else changes."""
    op: Literal["sync_file_name"] = Field(description=(
        "이 문서의 저장 파일명을 현재 제목에 맞춥니다(<제목>--<짧은 ID>.md). 본문·고정 ID·모듈은 그대로입니다. 사용자가 "
        "파일명 정리를 요청한 경우에만 쓰고, 이 문서의 연산은 이것 하나만 둡니다. 제목을 바꿔도 파일명은 자동으로 "
        "바뀌지 않습니다. 파일 경로로 이 문서를 가리키는 링크가 있으면 relative_links(409)입니다."))
    style: Literal["title", "id"] = Field(
        default="title", description="title은 제목 이름, id는 예전 방식의 고정 ID 이름(되돌리기용)입니다.")


BatchEdit = Annotated[ReplaceBlockEdit | InsertBlocksEdit | DeleteBlockEdit | UpdateMetadataEdit | MoveBlocksEdit
                      | SetMediaLayoutEdit | InsertMediaEdit | DeleteDocumentEdit | SyncFileNameEdit,
                      Field(discriminator="op")]


class BatchDocument(StrictModel):
    document_id: Id
    expected_digest: Digest = Field(description="이 문서를 read_source(문서 전체)나 get_document_outline으로 읽었을 때의 digest입니다.")
    operations: list[BatchEdit] = Field(
        default_factory=list, max_length=100,
        description="이 문서에 적힌 순서대로 적용할 연산입니다. 블록 이동의 출발 문서일 때만 비워 둘 수 있습니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        require_prefix(self.document_id, "doc")
        if sum(isinstance(item, UpdateMetadataEdit) for item in self.operations) > 1:
            raise ValueError("one metadata update per document")
        if any(isinstance(item, DeleteDocumentEdit) for item in self.operations) and len(self.operations) != 1:
            raise ValueError("delete_document is the document's only operation")
        if any(isinstance(item, SyncFileNameEdit) for item in self.operations) and len(self.operations) != 1:
            raise ValueError("sync_file_name is the document's only operation")
        return self


class EditDocumentsTool(StrictModel):
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    dry_run: bool = Field(default=False, description="true면 저장과 같은 검사를 하고 아무것도 저장하지 않습니다. "
                          "request_key를 쓰지 않으며, 같은 키로 이어서 실제 저장을 할 수 있습니다.")
    include_diff: bool = Field(default=False, description="true면 바뀌는 파일의 줄 diff를 결과 크기 안에서 함께 줍니다.")
    documents: list[BatchDocument] = Field(
        default_factory=list, max_length=MAX_BATCH_DOCUMENTS,
        description="고칠·옮길·지울 문서입니다. delete_media만 할 때는 비워 둘 수 있습니다.")
    delete_media: list[DeleteMediaItem] = Field(
        default_factory=list, max_length=MAX_DELETED_MEDIA,
        description="이 호출에서 함께 지울 미디어입니다(ADR 0120). 사용자가 그 미디어의 삭제를 명시적으로 요청한 경우에만 "
        "넣습니다. 문서의 미디어 블록에서 쓰이면 media_in_use(409)이고, 그 블록이나 문서를 같은 호출에서 지우면 통과합니다.")
    restore_deleted: list[RestoreDeletedItem] = Field(
        default_factory=list, max_length=MAX_RESTORED_DOCUMENTS + MAX_RESTORED_MEDIA,
        description="커밋 전에 지운 문서·미디어를 HEAD 내용 그대로 되살립니다(ADR 0120). 사용자가 되살리기를 명시적으로 "
        "요청한 경우에만 쓰며 documents·delete_media와 함께 쓰지 않습니다. 이미 커밋한 삭제는 되살리지 않습니다"
        "(restore_not_pending). 함께 지운 자료를 참조하면 restore_requires(409)의 details.items를 함께 넣습니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.restore_deleted:
            if self.documents or self.delete_media:
                raise ValueError("restore_deleted is used alone")
            ids = [item.id for item in self.restore_deleted]
            if len(set(ids)) != len(ids):
                raise ValueError("one entry per restored resource")
            if (sum(item.kind == "document" for item in self.restore_deleted) > MAX_RESTORED_DOCUMENTS
                    or sum(item.kind == "media" for item in self.restore_deleted) > MAX_RESTORED_MEDIA):
                raise ValueError("too many restored resources")
            return self
        if not self.documents and not self.delete_media:
            raise ValueError("documents, delete_media or restore_deleted")
        ids = [item.document_id for item in self.documents]
        if len(set(ids)) != len(ids):
            raise ValueError("one entry per document")
        assets = [item.asset_id for item in self.delete_media]
        if len(set(assets)) != len(assets):
            raise ValueError("one entry per asset")
        if sum(isinstance(op, DeleteDocumentEdit) for item in self.documents for op in item.operations) > MAX_DELETED_DOCUMENTS:
            raise ValueError("too many deleted documents")
        operations = [operation for item in self.documents for operation in item.operations]
        if len(operations) > MAX_BATCH_OPERATIONS:
            raise ValueError("too many operations")
        if _new_block_count(list(operations)) > MAX_BATCH_NEW_BLOCKS:
            raise ValueError("too many new blocks")
        targets = [item.block_id for item in operations if isinstance(item, _BLOCK_EDITS)]
        targets += [block_id for item in operations if isinstance(item, MoveBlocksEdit) for block_id in item.block_ids]
        if len(set(targets)) != len(targets):
            raise ValueError("one operation per block")
        sources = {item.source_document_id for item in operations if isinstance(item, MoveBlocksEdit)}
        if sources - set(ids):
            raise ValueError("a move source must be listed in documents")
        if any(not item.operations and item.document_id not in sources for item in self.documents):
            raise ValueError("operations may be empty only for a move source")
        return self


class ListWorkingChanges(StrictModel):
    project_id: Id
    include_diff_for: list[Annotated[str, Field(min_length=1, max_length=4096)]] = Field(
        default_factory=list, max_length=MAX_DIFF_PATHS,
        description="줄 diff를 함께 받을 커밋 전 파일 경로입니다(최대 10개).")
    linked_paths_format: Literal["full", "groups"] = Field(
        default="full", description="full(기본)은 파일마다 함께 커밋할 파일(linked_paths)을 모두 적습니다. groups는 묶음을 "
        "link_groups에 한 번만 적고 파일은 link_group(묶음 ID, 혼자면 null)만 가리켜 응답이 작습니다(ADR 0121).")
    max_result_chars: Annotated[int, Field(
        ge=8_000, le=120_000, description="구조화 값과 텍스트 사본을 합친 최대 글자 수입니다. MCP 기본값은 40,000자입니다.",
    )] | None = None

    @model_validator(mode="after")
    def unique_paths(self) -> Self:
        if len(set(self.include_diff_for)) != len(self.include_diff_for):
            raise ValueError("duplicate path")
        return self


def _scoped(key_scope: str, project_id: str, tool: str, request_key: str) -> tuple[str, str]:
    """Storage idempotency key and request ID bound to the connection, project and tool."""
    scoped = "planning-document:" + json_digest({"scope": key_scope, "project_id": project_id, "tool": tool,
                                                 "request_key": request_key})
    return scoped, "req_" + json_digest({"scoped": scoped})[:32]


def _link(origin: str, project_id: str, document_id: str) -> str:
    return f"{origin}/p/{project_id}/docs/{document_id}"


def _output(engine: MutationEngine, project_id: str, document_id: str, receipt: dict[str, object],
            saved_source: bytes | None, *, origin: str) -> Json:
    """Saved receipt with the document's digest and fixed blocks right after this save.

    A replayed request returns the original receipt; its digest and blocks are then read from
    the current document, which another save may have changed since."""
    if saved_source is not None:
        digest, blocks = document_edit_mutation.block_listing(saved_source)
    else:
        try:
            current = engine.document(document_id)
        except ProjectError:
            digest, blocks = None, []
        else:
            digest, blocks = document_edit_mutation.block_listing(str(current["source"]).encode("utf-8"))
    return {
        "project_id": project_id, "document_id": document_id, "digest": digest, "blocks": blocks,
        "saved": bool(receipt.get("saved")), "committed": bool(receipt.get("committed")), "synced": False,
        "changed": bool(receipt.get("changed_paths")), "changed_paths": receipt.get("changed_paths", []),
        "operation_id": receipt.get("operation_id"), "generation": receipt.get("generation"),
        "replayed": saved_source is None, "link": _link(origin, project_id, document_id),
    }


def _resolve_blocks(blocks: list[str] | None, markdown: str | None, split_heading_level: int | None) -> list[str]:
    if blocks is not None:
        return list(blocks)
    assert markdown is not None
    return split_markdown_by_heading(markdown, max_level=split_heading_level, max_blocks=MAX_NEW_BLOCKS)


def _dry_run_blocks_report(chunks: list[str], *, strict: bool) -> tuple[list[Json], list[Json], list[Json]]:
    issues: list[Json] = []
    headings: list[Json] = []
    preview: list[Json] = []
    for block_index, chunk in enumerate(chunks):
        found = document_edit_mutation.body_issues_list(chunk, strict=strict, limit=max(0, 50 - len(issues)))
        for item in found:
            issues.append({"block_index": block_index, **item})
        for h in markdown_headings(chunk.encode("utf-8")):
            headings.append({"block_index": block_index, "level": h.level, "text": h.text, "line": h.line})
        preview.append({"block_index": block_index, "chars": len(chunk), "issue_count": len(found)})
    return issues, headings, preview


def create(engine: MutationEngine, payload: CreateDocumentTool, authorize: Callable[[], None], *,
           origin: str, key_scope: str,
           after_save: Callable[[MutationEngine, bool], None] | None = None) -> Json:
    chunks = _resolve_blocks(payload.blocks, payload.markdown, payload.split_heading_level)
    if payload.dry_run:
        authorize()
        issues, headings, preview = _dry_run_blocks_report(chunks, strict=payload.strict)
        return {
            "project_id": payload.project_id,
            "dry_run": True,
            "saved": False,
            "committed": False,
            "synced": False,
            "valid": not issues,
            "strict": payload.strict,
            "block_count": len(chunks),
            "headings": headings[:100],
            "blocks_preview": preview,
            "issues": issues,
            "replayed": False,
        }
    scoped, request_id = _scoped(key_scope, payload.project_id, "create_document", payload.request_key)
    authorize()
    kinds = ["doc"] + ["blk"] * len(chunks)
    # A retry with the same key and block count gets the same IDs, so the payload repeats exactly.
    ids = engine.issue_ids(kinds, idempotency_key=scoped + ":ids:" + str(len(kinds)))
    document_id = ids[0]
    receipt, source = document_edit_mutation.create_document(engine, {
        "request_id": request_id, "summary": "새 문서 생성", "strict": payload.strict,
        "metadata": {"format_version": 1, "id": document_id, "title": payload.title, "module": payload.module,
                     "status": payload.status, "summary": payload.summary, "tags": list(payload.tags),
                     "aliases": list(payload.aliases), "related_ids": []},
        "blocks": [{"id": block_id, "kind": "gd-block", "body": body, "attrs": {}}
                   for block_id, body in zip(ids[1:], chunks, strict=True)],
    }, idempotency_key=scoped, authorize=authorize)
    output = _output(engine, payload.project_id, document_id, receipt, source, origin=origin)
    if payload.aliases:
        output["aliases"] = list(payload.aliases)
    if after_save is not None:
        after_save(engine, bool(output["saved"]) and not output["committed"])
    return output


def create_many(
    engine: MutationEngine,
    payload: CreateDocumentsTool,
    authorize: Callable[[], None],
    *,
    origin: str,
    key_scope: str,
    char_cap: int | None,
    byte_cap: int,
    size: Callable[[object], tuple[int, int]],
    after_save: Callable[[MutationEngine, bool], None] | None = None,
) -> Json:
    """Create several documents in one atomic save, or validate them with ``dry_run`` (ADR 0125)."""
    scoped, request_id = _scoped(key_scope, payload.project_id, "create_documents", payload.request_key)
    authorize()
    per_doc_chunks: list[list[str]] = []
    total_blocks = 0
    for item in payload.documents:
        chunks = _resolve_blocks(item.blocks, item.markdown, item.split_heading_level)
        total_blocks += len(chunks)
        if total_blocks > MAX_BATCH_NEW_BLOCKS:
            raise ProjectError(
                "too_many_blocks",
                f"한 번에 만드는 전체 블록 수가 한도({MAX_BATCH_NEW_BLOCKS}개)를 넘습니다.",
                422,
                details={"block_count": total_blocks, "max_blocks": MAX_BATCH_NEW_BLOCKS},
            )
        per_doc_chunks.append(chunks)

    if payload.dry_run:
        docs_preview: list[Json] = []
        all_valid = True
        for doc_index, (item, chunks) in enumerate(zip(payload.documents, per_doc_chunks, strict=True)):
            issues, headings, _ = _dry_run_blocks_report(chunks, strict=item.strict)
            all_valid = all_valid and not issues
            docs_preview.append({
                "document_index": doc_index,
                "title": item.title,
                "module": item.module,
                "aliases": list(item.aliases),
                "strict": item.strict,
                "valid": not issues,
                "block_count": len(chunks),
                "headings": headings[:50],
                "issues": issues,
            })
        return {
            "project_id": payload.project_id,
            "dry_run": True,
            "saved": False,
            "committed": False,
            "synced": False,
            "valid": all_valid,
            "changed": False,
            "changed_paths": [],
            "operation_id": None,
            "generation": engine._generation(),
            "replayed": False,
            "documents": docs_preview,
        }

    kinds: list[str] = []
    for chunks in per_doc_chunks:
        kinds.append("doc")
        kinds.extend(["blk"] * len(chunks))
    issued = iter(engine.issue_ids(kinds, idempotency_key=scoped + ":ids:" + str(len(kinds))))
    doc_payloads: list[dict[str, object]] = []
    doc_ids: list[str] = []
    for item, chunks in zip(payload.documents, per_doc_chunks, strict=True):
        document_id = next(issued)
        doc_ids.append(document_id)
        doc_payloads.append({
            "strict": item.strict,
            "metadata": {
                "format_version": 1,
                "id": document_id,
                "title": item.title,
                "module": item.module,
                "status": item.status,
                "summary": item.summary,
                "tags": list(item.tags),
                "aliases": list(item.aliases),
                "related_ids": [],
            },
            "blocks": [
                {"id": next(issued), "kind": "gd-block", "body": body, "attrs": {}}
                for body in chunks
            ],
        })

    receipt, plan = document_edit_mutation.create_documents(
        engine,
        {
            "request_id": request_id,
            "summary": f"문서 {len(doc_payloads)}개 일괄 생성",
            "documents": doc_payloads,
        },
        idempotency_key=scoped,
        authorize=authorize,
        dry_run=False,
    )
    assert receipt is not None
    entries: list[Json] = []
    for document_id, item, chunks in zip(doc_ids, payload.documents, per_doc_chunks, strict=True):
        if plan is not None:
            digest, listing = document_edit_mutation.block_listing(plan.docs[document_id])
        else:
            try:
                digest, listing = document_edit_mutation.block_listing(
                    str(engine.document(document_id)["source"]).encode("utf-8")
                )
            except ProjectError:
                digest, listing = None, []
        entries.append({
            "document_id": document_id,
            "title": item.title,
            "module": item.module,
            "aliases": list(item.aliases),
            "digest": digest,
            "block_count": len(chunks),
            "blocks": listing,
            "link": _link(origin, payload.project_id, document_id),
        })

    shown_blocks = sum(len(entry["blocks"]) for entry in entries if isinstance(entry["blocks"], list))
    total_listed = shown_blocks

    def output() -> Json:
        remaining = shown_blocks
        listed: list[Json] = []
        for entry in entries:
            blocks = list(entry["blocks"])  # type: ignore[call-overload]
            listed.append({**entry, "blocks": blocks[:max(0, remaining)]})
            remaining -= len(blocks)
        return {
            "project_id": payload.project_id,
            "dry_run": False,
            "saved": bool(receipt.get("saved")),
            "committed": bool(receipt.get("committed")),
            "synced": False,
            "changed": bool(receipt.get("changed_paths")),
            "changed_paths": receipt.get("changed_paths", []),
            "operation_id": receipt.get("operation_id"),
            "generation": receipt.get("generation"),
            "replayed": plan is None,
            "documents": listed,
            "coverage": {
                "partial": shown_blocks < total_listed,
                "blocks_complete": shown_blocks == total_listed,
                "omitted_blocks": total_listed - shown_blocks,
            },
        }

    result = output()
    while shown_blocks:
        byte_size, char_size = size(result)
        if byte_size <= byte_cap and (char_cap is None or char_size <= char_cap):
            break
        over, cap = (byte_size, byte_cap) if byte_size > byte_cap else (char_size, char_cap or 1)
        shown_blocks = max(0, min(shown_blocks - 1, shown_blocks * cap // over - 1))
        result = output()

    if after_save is not None and plan is not None:
        after_save(engine, bool(result["saved"]) and not result["committed"])
    return result


def _materialize_section_ops(
    engine: MutationEngine,
    scoped: str,
    raw_ops: list[dict[str, object]],
    new_block_count: int,
) -> tuple[list[dict[str, object]], list[str], list[str], list[str]]:
    issued = iter(
        engine.issue_ids(["blk"] * new_block_count, idempotency_key=scoped + ":ids:" + str(new_block_count))
        if new_block_count
        else []
    )
    operations: list[dict[str, object]] = []
    replaced: list[str] = []
    inserted: list[str] = []
    deleted: list[str] = []
    for op in raw_ops:
        kind = op["op"]
        if kind == "insert_blocks":
            bodies = op["bodies"]
            assert isinstance(bodies, list)
            blocks = [{"id": next(issued), "body": str(body)} for body in bodies]
            inserted.extend(block["id"] for block in blocks)
            operations.append({
                "op": "insert_blocks",
                "after_block_id": op["after_block_id"],
                "blocks": blocks,
                "strict": bool(op.get("strict", True)),
            })
        elif kind == "replace_block":
            replaced.append(str(op["block_id"]))
            operations.append({
                "op": "replace_block",
                "block_id": op["block_id"],
                "body": op["body"],
                "strict": bool(op.get("strict", True)),
            })
        elif kind == "delete_block":
            deleted.append(str(op["block_id"]))
            operations.append({"op": "delete_block", "block_id": op["block_id"]})
    return operations, replaced, inserted, deleted


def replace_section(
    engine: MutationEngine,
    payload: ReplaceSectionTool,
    authorize: Callable[[], None],
    *,
    origin: str,
    key_scope: str,
    after_save: Callable[[MutationEngine, bool], None] | None = None,
) -> Json:
    """Replace one heading-addressed section through the Mutation Engine (ADR 0125)."""
    scoped, request_id = _scoped(key_scope, payload.project_id, "replace_section", payload.request_key)
    authorize()
    with engine.storage.read_batch():
        index = engine._index()
        document_id = resolve_document_target(
            index, document_id=payload.document_id, document_alias=payload.document_alias
        )
        document = index.documents[document_id]
        if document.digest != payload.expected_digest:
            raise ProjectError(
                "stale_digest", "읽은 원본이 변경되었습니다. 최신 내용을 읽고 다시 시도해 주세요.", 412
            )
        section, raw_ops, new_count = plan_replace_section(
            document,
            payload.heading,
            payload.body,
            level=payload.level,
            include_subsections=payload.include_subsections,
            preserve_heading=payload.preserve_heading,
            split_heading_level=payload.split_heading_level,
            strict=payload.strict,
        )
    operations, replaced, inserted, deleted = _materialize_section_ops(engine, scoped, raw_ops, new_count)
    receipt, source = document_edit_mutation.edit_document(
        engine,
        payload.project_id,
        {
            "request_id": request_id,
            "summary": f"장 교체: {section.heading.text}",
            "document_id": document_id,
            "expected_digest": payload.expected_digest,
            "operations": operations,
        },
        idempotency_key=scoped,
        authorize=authorize,
    )
    output = _output(engine, payload.project_id, document_id, receipt, source, origin=origin)
    output.update(
        previous_digest=payload.expected_digest,
        section={
            "heading": section.heading.text,
            "level": section.heading.level,
            "path": section.heading.path,
            "start_block_id": section.heading.block_id,
        },
        replaced_block_ids=replaced,
        inserted_block_ids=inserted,
        deleted_block_ids=deleted,
    )
    if after_save is not None:
        after_save(engine, bool(output["saved"]) and not output["committed"])
    return output


def append_to_section(
    engine: MutationEngine,
    payload: AppendToSectionTool,
    authorize: Callable[[], None],
    *,
    origin: str,
    key_scope: str,
    after_save: Callable[[MutationEngine, bool], None] | None = None,
) -> Json:
    """Append content to the end of a heading-addressed section (ADR 0125)."""
    scoped, request_id = _scoped(key_scope, payload.project_id, "append_to_section", payload.request_key)
    authorize()
    with engine.storage.read_batch():
        index = engine._index()
        document_id = resolve_document_target(
            index, document_id=payload.document_id, document_alias=payload.document_alias
        )
        document = index.documents[document_id]
        if document.digest != payload.expected_digest:
            raise ProjectError(
                "stale_digest", "읽은 원본이 변경되었습니다. 최신 내용을 읽고 다시 시도해 주세요.", 412
            )
        section, raw_ops, new_count = plan_append_to_section(
            document,
            payload.heading,
            payload.body,
            level=payload.level,
            include_subsections=payload.include_subsections,
            as_new_block=payload.as_new_block,
            strict=payload.strict,
        )
    operations, replaced, inserted, deleted = _materialize_section_ops(engine, scoped, raw_ops, new_count)
    receipt, source = document_edit_mutation.edit_document(
        engine,
        payload.project_id,
        {
            "request_id": request_id,
            "summary": f"장 추가: {section.heading.text}",
            "document_id": document_id,
            "expected_digest": payload.expected_digest,
            "operations": operations,
        },
        idempotency_key=scoped,
        authorize=authorize,
    )
    output = _output(engine, payload.project_id, document_id, receipt, source, origin=origin)
    updated_section: Json = {
        "heading": section.heading.text,
        "level": section.heading.level,
        "path": section.heading.path,
        "start_block_id": section.heading.block_id,
    }
    if source is not None:
        from gdp.codec import parse_document

        try:
            after_slice = resolve_section(
                parse_document(source, allow_tables=True),
                section.heading.path,
                level=section.heading.level,
                include_subsections=payload.include_subsections,
            )
            updated_section["section_digest"] = after_slice.section_digest
        except ProjectError:
            pass
    output.update(
        previous_digest=payload.expected_digest,
        section=updated_section,
        replaced_block_ids=replaced,
        inserted_block_ids=inserted,
        deleted_block_ids=deleted,
    )
    if after_save is not None:
        after_save(engine, bool(output["saved"]) and not output["committed"])
    return output


def edit(engine: MutationEngine, payload: EditDocumentTool, authorize: Callable[[], None], *,
         origin: str, key_scope: str,
         after_save: Callable[[MutationEngine, bool], None] | None = None) -> Json:
    scoped, request_id = _scoped(key_scope, payload.project_id, "edit_document", payload.request_key)
    authorize()
    count = _new_block_count(list(payload.operations))
    issued = iter(engine.issue_ids(["blk"] * count, idempotency_key=scoped + ":ids:" + str(count)) if count else [])
    operations: list[dict[str, object]] = []
    inserted: list[str] = []
    media: list[str] = []
    for item in payload.operations:
        if isinstance(item, InsertBlocksEdit):
            blocks = [{"id": next(issued), "body": body} for body in item.blocks]
            inserted.extend(block["id"] for block in blocks)
            operations.append({"op": "insert_blocks", "after_block_id": item.after_block_id, "blocks": blocks,
                               "strict": item.strict})
        elif isinstance(item, InsertMediaEdit):
            block_id = next(issued)
            inserted.append(block_id)
            media.append(block_id)
            operations.append(_media_operation(item, block_id))
        elif isinstance(item, UpdateMetadataEdit):
            operations.append({"op": "update_metadata",
                               "patch": item.model_dump(mode="json", exclude_none=True, exclude={"op"})})
        elif isinstance(item, SetMediaLayoutEdit):
            # An omitted field keeps its value; null removes it.
            operations.append(item.model_dump(mode="json", exclude_unset=True))
        else:
            operations.append(item.model_dump(mode="json"))
    receipt, source = document_edit_mutation.edit_document(engine, payload.project_id, {
        "request_id": request_id, "summary": "문서 편집", "document_id": payload.document_id,
        "expected_digest": payload.expected_digest, "operations": operations,
    }, idempotency_key=scoped, authorize=authorize)
    output = _output(engine, payload.project_id, payload.document_id, receipt, source, origin=origin)
    output.update(
        previous_digest=payload.expected_digest,
        replaced_block_ids=[item.block_id for item in payload.operations if isinstance(item, ReplaceBlockEdit)],
        inserted_block_ids=inserted,
        deleted_block_ids=[item.block_id for item in payload.operations if isinstance(item, DeleteBlockEdit)],
        media_layout_block_ids=[item.block_id for item in payload.operations if isinstance(item, SetMediaLayoutEdit)],
        media_block_ids=media,
        metadata_updated=any(isinstance(item, UpdateMetadataEdit) for item in payload.operations),
    )
    if after_save is not None:
        after_save(engine, bool(output["saved"]) and not output["committed"])
    return output


def _batch_operations(payload: EditDocumentsTool, issued: list[str]) -> list[dict[str, object]]:
    """The engine-side document list, new block IDs assigned in input order."""
    fresh = iter(issued)
    documents: list[dict[str, object]] = []
    for item in payload.documents:
        operations: list[dict[str, object]] = []
        for operation in item.operations:
            if isinstance(operation, InsertBlocksEdit):
                operations.append({"op": "insert_blocks", "after_block_id": operation.after_block_id,
                                   "blocks": [{"id": next(fresh), "body": body} for body in operation.blocks],
                                   "strict": operation.strict})
            elif isinstance(operation, InsertMediaEdit):
                operations.append(_media_operation(operation, next(fresh)))
            elif isinstance(operation, UpdateMetadataEdit):
                operations.append({"op": "update_metadata",
                                   "patch": operation.model_dump(mode="json", exclude_none=True, exclude={"op"})})
            elif isinstance(operation, SetMediaLayoutEdit):
                operations.append(operation.model_dump(mode="json", exclude_unset=True))
            else:
                operations.append(operation.model_dump(mode="json"))
        documents.append({"document_id": item.document_id, "expected_digest": item.expected_digest,
                          "operations": operations})
    return documents


def _batch_summary(documents: int, removing: list[str], media: int, renaming: int = 0) -> str:
    """Commit-message summary of one call; deletions are named so the changes screen shows them."""
    parts = []
    if edited := documents - len(removing) - renaming:
        parts.append(f"문서 {edited}개 편집")
    if renaming:
        parts.append(f"문서 {renaming}개 파일명 맞추기")
    if removing:
        parts.append(f"문서 {len(removing)}개 삭제")
    if media:
        parts.append(f"미디어 {media}개 삭제")
    return " · ".join(parts)


def _restore(engine: MutationEngine, payload: EditDocumentsTool, authorize: Callable[[], None], scoped: str,
             request_id: str, *, origin: str,
             after_save: Callable[[MutationEngine, bool], None] | None) -> Json:
    """``restore_deleted``: HEAD's bytes as one uncommitted save, or only the checks (ADR 0120)."""
    items = [item.model_dump(mode="json") for item in payload.restore_deleted]
    receipt, outcome = resource_restore.restore_deleted(
        engine, payload.project_id, {"request_id": request_id, "summary": resource_restore.restore_summary(items),
                                     "items": items},
        idempotency_key=scoped, authorize=authorize, dry_run=payload.dry_run)
    if receipt is None:
        head: Json = {"saved": False, "committed": False, "synced": False, "operation_id": None,
                      "generation": engine._generation(), "replayed": False}
    else:
        head = {"saved": bool(receipt.get("saved")), "committed": bool(receipt.get("committed")), "synced": False,
                "operation_id": receipt.get("operation_id"), "generation": receipt.get("generation"),
                "replayed": not outcome}
    changed_paths = (list(outcome.get("restored_paths", [])) if receipt is None
                     else list(receipt.get("changed_paths", [])))
    result: Json = {
        "project_id": payload.project_id, "dry_run": payload.dry_run, **head,
        "changed": bool(changed_paths), "changed_paths": changed_paths,
        "restored_document_ids": [item["id"] for item in items if item["kind"] == "document"],
        "restored_asset_ids": [item["id"] for item in items if item["kind"] == "media"],
        "restored": [{"kind": item["kind"], "id": item["id"], "link": (
            _link(origin, payload.project_id, item["id"]) if item["kind"] == "document"
            else f"{origin}/p/{payload.project_id}/assets/{item['id']}")} for item in items],
    }
    if after_save is not None and receipt is not None:
        after_save(engine, bool(result["saved"]) and not result["committed"])
    return result


def edit_many(engine: MutationEngine, payload: EditDocumentsTool, authorize: Callable[[], None], *,
              origin: str, key_scope: str, char_cap: int | None, byte_cap: int,
              size: Callable[[object], tuple[int, int]],
              after_save: Callable[[MutationEngine, bool], None] | None = None) -> Json:
    """Several documents' edits and block moves as one save, or a dry run of them (ADR 0115)."""
    scoped, request_id = _scoped(key_scope, payload.project_id, "edit_documents", payload.request_key)
    authorize()
    if payload.restore_deleted:
        return _restore(engine, payload, authorize, scoped, request_id, origin=origin,
                        after_save=after_save)
    count = _new_block_count([operation for item in payload.documents for operation in item.operations])
    if payload.dry_run:
        issued = [new_id("blk") for _ in range(count)]  # memory only: never registered
    else:
        issued = engine.issue_ids(["blk"] * count, idempotency_key=scoped + ":ids:" + str(count)) if count else []
    documents = _batch_operations(payload, issued)
    removing = [item.document_id for item in payload.documents
                if any(isinstance(op, DeleteDocumentEdit) for op in item.operations)]
    renaming = sum(isinstance(op, SyncFileNameEdit) for item in payload.documents for op in item.operations)
    request: dict[str, object] = {
        "request_id": request_id, "documents": documents,
        "summary": _batch_summary(len(documents), removing, len(payload.delete_media), renaming)}
    if payload.delete_media:
        request["delete_media"] = [item.model_dump(mode="json") for item in payload.delete_media]
    receipt, plan, outcome = document_edit_mutation.edit_documents(
        engine, payload.project_id, request, idempotency_key=scoped, authorize=authorize, dry_run=payload.dry_run,
        temporary_ids=set(issued))
    current: dict[str, tuple[str | None, dict[str, str]]] = {}
    for item in payload.documents:
        if item.document_id in removing:
            current[item.document_id] = None, {}
            continue
        if plan is not None:
            source = plan.docs[item.document_id]
            digest, listing = document_edit_mutation.block_listing(source)
        else:
            try:
                digest, listing = document_edit_mutation.block_listing(
                    str(engine.document(item.document_id)["source"]).encode("utf-8"))
            except ProjectError:
                digest, listing = None, []
        current[item.document_id] = digest, {block["block_id"]: block["digest"] for block in listing}
    fresh = iter(issued)
    moved_out: dict[str, list[str]] = {}
    entries: list[Json] = []
    for item in payload.documents:
        replaced = [op.block_id for op in item.operations if isinstance(op, ReplaceBlockEdit)]
        laid_out = [op.block_id for op in item.operations if isinstance(op, SetMediaLayoutEdit)]
        inserted: list[str] = []
        media: list[str] = []
        for op in item.operations:
            if isinstance(op, InsertBlocksEdit):
                inserted.extend(next(fresh) for _ in op.blocks)
            elif isinstance(op, InsertMediaEdit):
                media.append(next(fresh))
                inserted.append(media[-1])
        moved_in = [block_id for op in item.operations if isinstance(op, MoveBlocksEdit) for block_id in op.block_ids
                    if op.source_document_id != item.document_id]
        for op in item.operations:
            if isinstance(op, MoveBlocksEdit) and op.source_document_id != item.document_id:
                moved_out.setdefault(op.source_document_id, []).extend(op.block_ids)
        digest, blocks = current[item.document_id]
        if payload.dry_run and inserted:
            digest = None  # planned with memory-only block IDs: the saved bytes will differ
        touched = replaced + laid_out + moved_in + ([] if payload.dry_run else inserted)
        entries.append({
            "document_id": item.document_id, "previous_digest": item.expected_digest, "digest": digest,
            "deleted": item.document_id in removing,
            # The new path of a sync_file_name; null when the name already matched or for a replay.
            "renamed_to": outcome.get("renamed_paths", {}).get(item.document_id),
            "changed": (bool(inserted) or digest != item.expected_digest
                        or item.document_id in outcome.get("renamed_paths", {})),
            "replaced_block_ids": replaced, "inserted_block_ids": [] if payload.dry_run else inserted,
            "inserted_block_count": len(inserted),
            "deleted_block_ids": [op.block_id for op in item.operations if isinstance(op, DeleteBlockEdit)],
            "media_layout_block_ids": laid_out, "media_block_ids": [] if payload.dry_run else media,
            "moved_in_block_ids": moved_in, "moved_out_block_ids": [],
            "metadata_updated": any(isinstance(op, UpdateMetadataEdit) for op in item.operations),
            "blocks": [{"block_id": block_id, "digest": blocks[block_id]} for block_id in touched if block_id in blocks],
            "link": _link(origin, payload.project_id, item.document_id),
        })
    for entry in entries:
        entry["moved_out_block_ids"] = moved_out.get(str(entry["document_id"]), [])
    if plan is not None:
        changed_paths = sorted(plan.files) if receipt is None else list(receipt.get("changed_paths", []))
    else:
        assert receipt is not None
        changed_paths = list(receipt.get("changed_paths", []))
    diffs: list[Json] = []
    if payload.include_diff and plan is not None:
        for path, after in sorted(plan.files.items()):
            if path.startswith("assets/blobs/"):
                continue  # media content is binary; its deletion shows in changed_paths
            before = plan.index.files.get(path, b"")
            diffs.append({"path": path, "diff": "".join(difflib.unified_diff(
                before.decode("utf-8").splitlines(keepends=True), (after or b"").decode("utf-8").splitlines(keepends=True),
                fromfile=path, tofile=path))})
    if receipt is None:
        head: Json = {"saved": False, "committed": False, "synced": False, "operation_id": None,
                      "generation": engine._generation(), "replayed": False}
    else:
        head = {"saved": bool(receipt.get("saved")), "committed": bool(receipt.get("committed")), "synced": False,
                "operation_id": receipt.get("operation_id"), "generation": receipt.get("generation"),
                "replayed": plan is None}
    deletion: Json = {}
    if removing or payload.delete_media:
        deleted_paths: dict[str, bool] = outcome.get("deleted_paths", {})
        removed_blocks: dict[str, list[str]] = outcome.get("removed_blocks", {})
        removed_paths: dict[str, str] = outcome.get("removed_paths", {})

        def in_head(paths: list[str]) -> bool | None:
            # Unknown for a replay, which does not plan again.
            return None if not deleted_paths else any(deleted_paths.get(path, False) for path in paths)

        deletion = {
            "deleted_document_ids": removing,
            "deleted_asset_ids": [item.asset_id for item in payload.delete_media],
            "deleted": [
                *({"kind": "document", "id": document_id,
                   "removed_block_count": len(removed_blocks[document_id]) if document_id in removed_blocks else None,
                   "in_head": in_head([removed_paths[document_id]] if document_id in removed_paths else [])}
                  for document_id in removing),
                *({"kind": "media", "id": item.asset_id,
                   "in_head": in_head([f"assets/meta/{item.asset_id}.json"])} for item in payload.delete_media),
            ],
            "remaining_references": outcome.get("stale_block_links", []),
        }
    if outcome.get("unused_asset_ids") is not None or removing:
        deletion["unused_asset_ids"] = outcome.get("unused_asset_ids", [])
    shown_diffs = len(diffs)
    shown_blocks = sum(len(touched_blocks) for entry in entries if isinstance(touched_blocks := entry["blocks"], list))
    total_blocks = shown_blocks
    reason: str | None = None

    def output() -> Json:
        remaining = shown_blocks
        listed: list[Json] = []
        for entry in entries:
            blocks = list(entry["blocks"])  # type: ignore[call-overload]
            listed.append({**entry, "blocks": blocks[:max(0, remaining)]})
            remaining -= len(blocks)
        omitted = [{"path": item["path"], "reason": reason or "char_budget"} for item in diffs[shown_diffs:]]
        return {"project_id": payload.project_id, "dry_run": payload.dry_run, **head,
                "changed": bool(changed_paths), "changed_paths": changed_paths, "documents": listed,
                "stale_block_links": outcome.get("stale_block_links", []),
                "references_complete": outcome.get("references_complete", True),
                **deletion,
                "diffs": diffs[:shown_diffs],
                "coverage": {"partial": bool(omitted) or shown_blocks < total_blocks, "omitted_diffs": omitted,
                             "blocks_complete": shown_blocks == total_blocks,
                             "omitted_blocks": total_blocks - shown_blocks}}

    result = output()
    while True:
        byte_size, char_size = size(result)
        if byte_size > byte_cap:
            reason = "byte_budget"
        elif char_cap is not None and char_size > char_cap:
            reason = "char_budget"
        else:
            break
        if shown_diffs:
            shown_diffs -= 1
        elif shown_blocks:
            over, cap = (byte_size, byte_cap) if reason == "byte_budget" else (char_size, char_cap or 1)
            shown_blocks = max(0, min(shown_blocks - 1, shown_blocks * cap // over - 1))
        else:
            break
        result = output()
    if after_save is not None and receipt is not None:
        after_save(engine, bool(result["saved"]) and not result["committed"])
    return result


def working_changes(engine: MutationEngine, payload: ListWorkingChanges, char_cap: int | None, byte_cap: int,
                    size: Callable[[object], tuple[int, int]]) -> Json:
    """The web's working changes, with requested diffs, bounded like the other read tools.

    Diffs are dropped from the end first, then files; each omission is listed in ``coverage``.
    ``size`` returns the JSON byte and character size of a value."""
    changes: GitWorkingChanges = build_working_changes(engine)
    pending = {item.path for item in changes.files}
    missing = [path for path in payload.include_diff_for if path not in pending]
    if missing:
        raise ProjectError("change_missing", "커밋 전 변경 목록에 없는 파일입니다: " + ", ".join(missing), 404,
                           details={"paths": missing})
    diffs: list[GitFileDiff] = [build_working_diff(engine, path) for path in payload.include_diff_for]
    base = changes.model_dump(mode="json")
    files = base.pop("files")
    if payload.linked_paths_format == "groups":
        groups, member = link_groups(changes.files)
        base["link_groups"] = [group.model_dump(mode="json") for group in groups]
        files = [{**{key: value for key, value in item.items() if key != "linked_paths"},
                  "link_group": member.get(item["path"])} for item in files]
    shown_files, shown_diffs = len(files), len(diffs)
    reason: str | None = None

    def output() -> Json:
        omitted_diffs = [{"path": item.path, "reason": reason or "char_budget"} for item in diffs[shown_diffs:]]
        return {
            "project_id": payload.project_id, **base, "files": files[:shown_files],
            "diffs": [item.model_dump(mode="json") for item in diffs[:shown_diffs]],
            "coverage": {"partial": shown_files < len(files) or bool(omitted_diffs), "total_files": len(files),
                         "returned_files": shown_files, "omitted_files": len(files) - shown_files,
                         "omitted_diffs": omitted_diffs},
        }

    result = output()
    while True:
        byte_size, char_size = size(result)
        if byte_size > byte_cap:
            reason = "byte_budget"
        elif char_cap is not None and char_size > char_cap:
            reason = "char_budget"
        else:
            return result
        if shown_diffs:
            shown_diffs -= 1
        elif shown_files:
            over, cap = (byte_size, byte_cap) if reason == "byte_budget" else (char_size, char_cap or 1)
            shown_files = max(0, min(shown_files - 1, shown_files * cap // over - 1))
        else:
            return result
        result = output()
