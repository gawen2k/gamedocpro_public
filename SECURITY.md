# Security

한국어 안내는 아래에 있습니다. · Korean version follows below.

## Using it safely

- The app has **no access control**. It accepts connections only on `127.0.0.1`. Do not change that address or expose it through a tunnel or reverse proxy.
- Other users and programs on the same computer can reach this address. Do not run it on a shared computer.
- The AI assistant runs the installed Claude Code or Codex CLI using your local login. The CLI can send prompts and tool results to its configured provider. GameDocPro grants project tool access for each run and keeps edits uncommitted. The CLI's own filesystem and network access depend on its runtime and selected connection.
- An MCP token is a secret that can read or edit that project. Keep it out of chats, documents, and Git. If it leaks, revoke it under **Local MCP connection** in the project settings.
- A connected AI app may send the planning material it reads to that AI service. If the material must stay private, check the service's data policy first.
- Changes you have not committed exist only on this computer. Back up important material separately.

## Reporting a vulnerability

Please do not post attack steps, real tokens, or real material in a public issue. Report it privately with **Security → Report a vulnerability** in this repository. The reproduction steps, the impact, and the commit you used are the most helpful details.

Security fixes are applied only to the latest version.

---

# 보안 안내

## 안전하게 쓰기

- 이 앱에는 **접근 제한 기능이 없습니다**. `127.0.0.1`에서만 접속을 받으며, 이 주소를 바꾸거나 터널·역방향 프록시로 외부에 공개하지 마세요.
- 같은 컴퓨터의 다른 사용자나 프로그램은 이 주소에 접근할 수 있습니다. 여러 사람이 쓰는 컴퓨터에서는 실행하지 마세요.
- AI 도우미는 이 컴퓨터에 설치한 Claude Code 또는 Codex CLI를 사용합니다. CLI는 로그인한 서비스에 프롬프트와 도구 결과를 보낼 수 있습니다. 게임닥의 프로젝트 접근 권한은 실행 단위로 발급하며 편집은 커밋 전 변경으로 저장합니다. CLI 자체의 파일·네트워크 접근 범위는 실행 환경과 호출 방식에 따라 달라집니다.
- MCP 토큰은 그 프로젝트를 읽거나 고칠 수 있는 비밀값입니다. 대화·문서·Git에 남기지 말고, 노출됐으면 프로젝트 설정의 **로컬 MCP 연결**에서 철회하세요.
- 연결한 AI 앱은 읽은 기획 자료를 그 AI 서비스로 보낼 수 있습니다. 공개하면 안 되는 자료라면 해당 서비스의 데이터 정책을 먼저 확인하세요.
- 커밋하지 않은 변경은 이 컴퓨터에만 있습니다. 중요한 자료는 따로 백업하세요.

## 취약점 알리기

공개 이슈에 공격 방법이나 실제 토큰·자료를 올리지 마세요. 이 저장소의 **Security → Report a vulnerability**(비공개 취약점 신고)로 알려 주세요. 재현 순서, 영향, 사용한 커밋을 적어 주시면 도움이 됩니다.

보안 수정은 최신 버전에만 반영합니다.
