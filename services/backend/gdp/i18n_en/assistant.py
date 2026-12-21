"""Messages from the local CLI assistant."""

MESSAGES: dict[str, str] = {
    "프로젝트 폴더를 열 수 없습니다.": "Could not open the project folder.",
    "이 컴퓨터에서 선택한 AI CLI를 찾을 수 없습니다.": "The selected AI CLI was not found on this computer.",
    "앱이 종료되는 중입니다.": "GameDocPro is shutting down.",
    "요청 설정이 바뀌었습니다. 다시 보내 주세요.": "The request settings changed. Send the message again.",
    "이 프로젝트에서 AI 도우미가 이미 작업 중입니다.": "The AI assistant is already working on this project.",
    "이어 갈 대화를 찾을 수 없습니다. 새 대화로 다시 보내 주세요.": "Could not resume this conversation. Start a new conversation.",
    "AI CLI를 시작하지 못했습니다.": "Could not start the AI CLI.",
    "AI CLI가 끝났습니다 (종료 코드 {code}).": "The AI CLI exited with code {code}. Check its sign-in and settings.",
    "AI 도우미 작업을 찾을 수 없습니다.": "Could not find the AI assistant run.",
}
