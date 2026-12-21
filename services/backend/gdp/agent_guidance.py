"""Environment identity and AI agent guidance shared by MCP initialize and the web note.

The guidance steers a connected AI to the MCP tools instead of driving the web screen and
names this app's address so it does not edit another one.
It is guidance, not a block: a user who explicitly asks for screen operation is followed.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field
from starlette.requests import Request

from gdp.contracts import StrictModel

AGENT_GUIDANCE_PATH = "/api/v1/agent-guidance"
_ENVIRONMENT: Literal["local"] = "local"
_LABEL = "로컬 실행"
SERVER_NAME = "gamedocpro-local"


class AgentGuidance(StrictModel):
    environment: Literal["local"]
    environment_label: str = Field(min_length=1, max_length=32)
    origin: str = Field(min_length=1, max_length=512)
    mcp_url: str = Field(min_length=1, max_length=600)
    mcp_server: str = Field(min_length=1, max_length=64)
    mcp_title: str = Field(min_length=1, max_length=64)
    guidance: str = Field(min_length=1, max_length=2000)
    summary: str = Field(min_length=1, max_length=600)


AGENT_GUIDANCE_SCHEMAS = {"agent-guidance": AgentGuidance}


def server_info(version: str) -> dict[str, str]:
    return {"name": SERVER_NAME, "title": f"GameDocPro ({_LABEL})", "version": version}


def server_identity() -> dict[str, object]:
    return {"name": SERVER_NAME, "environment": _ENVIRONMENT, "environment_label": _LABEL}


def request_origin(request: Request) -> str:
    """Scheme and host as this app already sees them (trusted-host checked)."""
    return f"{request.url.scheme}://{request.url.netloc}"


def mcp_instructions(origin: str) -> str:
    return (
        f"이 연결은 GameDocPro {_LABEL} 환경({origin}, 서버 이름 {SERVER_NAME})입니다. GameDocPro 문서·시트를 읽거나 바꿀 때는 브라우저로 "
        "GameDocPro 웹 화면을 조작하지 말고 이 연결의 도구(open_project, read_source, create_document, "
        "edit_document, edit_documents, edit_sheet, list_working_changes 등)를 쓰세요. 바꾼 내용은 커밋 전 변경으로 저장되며 "
        "커밋은 사용자가 변경 사항 화면에서 하거나, Git 커밋이 허용된 연결에서 사용자가 커밋을 명시적으로 요청한 경우에만 commit_working_changes로 "
        "합니다. 먼저 dry_run으로 미리 보고 사용자에게 메시지와 범위를 보여 준 뒤, 같은 expected_head·expected_generation으로 "
        "커밋하세요. 이 도구로 커밋에 성공한 경우에만 커밋됐다고 말하세요. 푸시는 하지 않습니다. 쓰기 도구에는 expected_server에 "
        f"{SERVER_NAME}을 넣으세요. 사용자가 보고 있는 웹 화면이나 "
        "프로젝트가 이 연결과 다른 주소라면 고치기 전에 사용자에게 확인하세요. 사용자가 화면 조작을 직접 "
        "요청하면 사용자를 따르세요. 사용자가 게임닥 작업을 요청하면 확인한 프로젝트에서 가능한 작업을 도구로 수행하세요. "
        "요약·검토는 원문과 근거를 확인해 답하고, 문서·시트 생성이나 수정을 요청받으면 편집 권한을 확인해 저장한 뒤 "
        "list_working_changes로 확인하세요. 연결·권한이 부족하거나 화면에서만 할 수 있는 작업이면 필요한 다음 조작을 하나씩 안내하세요. "
        "확인한 결과와 실제로 수행한 작업을 보고하세요. "
        "문서 전체를 먼저 읽지 말고 get_document_outline(제목 구조)·search_project(위치 찾기)로 "
        "찾은 뒤 필요한 블록만 read_source로 읽으세요. 문서·미디어 삭제(edit_documents의 delete_document·delete_media)는 "
        "사용자가 그 대상의 삭제를 명시적으로 요청한 경우에만 하고, 정리·추측으로 지우지 마세요. 커밋 전 삭제 되살리기"
        "(restore_deleted)도 사용자가 요청한 경우에만 하세요.\n"
        f"English: GameDocPro {_ENVIRONMENT} environment at {origin} (server {SERVER_NAME}; pass it as "
        "expected_server on writes). Use the connected GameDocPro planning tools to work with the project. "
        "Verify saved work with list_working_changes and report what you did. If access is missing or a step requires the UI, "
        "guide the user through the next action. Edits are saved uncommitted and the user commits them, or commit_working_changes commits "
        "them only when Git commit is enabled on the connection and the user explicitly asks (preview with dry_run, show the message and scope, then commit with the "
        "same expected_head and expected_generation; say committed only after it succeeds; it never pushes); ask the user before editing if "
        "their page is a different origin; follow the user if they explicitly ask to operate the screen. "
        "Find with get_document_outline and search_project, then read only the blocks you need with read_source. "
        "Delete documents or media (edit_documents delete_document/delete_media) only when the user explicitly asks "
        "to delete that item; never delete to tidy up or on a guess. Restore uncommitted deletions (restore_deleted) "
        "only when the user asks."
    )


def web_guidance(origin: str, mcp_url: str) -> AgentGuidance:
    return AgentGuidance(
        environment=_ENVIRONMENT, environment_label=_LABEL, origin=origin, mcp_url=mcp_url, mcp_server=SERVER_NAME,
        mcp_title=f"GameDocPro ({_LABEL})",
        guidance=(
            f"이 화면은 GameDocPro {_LABEL} 환경({origin})입니다. AI 에이전트는 문서·시트를 바꿀 때 이 화면을 "
            f"조작하지 말고 연결된 GameDocPro MCP 도구({SERVER_NAME}, {mcp_url})를 쓰세요. 저장한 내용은 커밋 전 "
            "상태이며 커밋은 사용자가 변경 사항 화면에서 하거나, Git 커밋이 허용된 연결에서 사용자가 요청하면 MCP commit_working_changes로 합니다. "
            "연결된 MCP의 주소가 이 화면과 다르면 사용자에게 "
            "확인하고, 사용자가 화면 조작을 직접 요청하면 따르세요."
        ),
        summary=(
            f"GameDocPro {_LABEL} 환경. AI 에이전트는 문서·시트를 바꿀 때 화면 조작 대신 MCP 도구({SERVER_NAME}, "
            f"{mcp_url})를 쓰고, 사용자가 화면 조작을 요청하면 따르세요."
        ),
    )
