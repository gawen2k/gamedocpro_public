# 설치 안내 (AI 에이전트용)

[English](INSTALL_LLM.en.md) · 한국어

사용자의 컴퓨터에 GameDocPro를 설치하고 실행하는 절차다. 위에서부터 차례로 하고, 각 단계의 **성공 기준**을 실제 출력으로 확인한 뒤 다음으로 넘어간다.

사용자 PC의 터미널에 연결돼 있으면 그곳에서 진행한다. 채팅으로만 돕거나 터미널이 클라우드 환경에 있다면, 사용자가 자기 PC에서 실행할 명령을 하나씩 안내하고 성공 기준에 필요한 출력만 요청한다.

## 지킬 것

- 먼저 확인하고, 없는 것만 설치한다. 이미 있는 Python·Node·Git을 지우거나 기본 버전을 바꾸지 않는다.
- `sudo`·관리자 권한이 필요한 설치와 셸 설정 파일 수정은 무엇을 왜 하는지 알리고 사용자의 동의를 받는다.
- 같은 이름의 폴더가 있으면 덮어쓰거나 지우지 말고 내용을 확인한 뒤 사용자에게 묻는다.
- 서버 주소를 `0.0.0.0`으로 바꾸거나 외부에 공개하지 않는다. 이 앱에는 접근 제한 기능이 없다.
- 실패하면 오류 원문을 읽고 아래 [오류별 대처](#오류별-대처)를 본다. 검사를 끄거나 버전 고정을 풀어 넘어가지 않는다.

## 1. 환경 확인

운영체제를 먼저 확인한다. Windows라면 WSL2의 Linux 안에서 진행할 것을 권한다(Windows 직접 실행은 확인되지 않았다).

```bash
uname -sm
python3.12 --version
node --version
npm --version
git --version
git lfs version
```

| 항목 | 필요 |
|---|---|
| Python | **3.12.x** (3.13 이상은 안 됨) |
| Node.js | 22.12 이상의 22.x |
| Git, Git LFS | 최근 버전 |

없는 것을 설치할 때의 예. 사용자가 이미 쓰는 버전 관리 도구(uv, pyenv, nvm, fnm 등)가 있으면 그것을 우선한다.

- **Ubuntu 24.04 / Debian 계열**: `sudo apt install python3.12 python3.12-venv git git-lfs`. 배포판에 Python 3.12가 없으면 `uv python install 3.12`처럼 시스템 Python을 건드리지 않는 방법을 쓴다. Node 22는 nvm·fnm이나 nodejs.org 배포본을 쓴다.
- **macOS (Homebrew)**: `brew install python@3.12 node@22 git git-lfs`. `node@22`는 PATH에 자동으로 잡히지 않으니 brew가 출력한 안내를 따른다.

**성공 기준:** 위 명령이 모두 버전을 출력하고 표의 조건에 맞는다.

## 2. 내려받기

```bash
git clone https://github.com/gawen2k/gamedocpro_public.git gamedocpro
cd gamedocpro
pwd -P
```

이후 명령은 모두 이 폴더에서 실행한다. 이 폴더에는 프로그램과 연결 정보(`.runtime/`)가 들어가므로 임시 폴더에 두지 않는다. 기획 자료는 여기가 아니라 나중에 화면에서 고르는 폴더에 저장된다.

**성공 기준:** `pyproject.toml`과 `apps/web/package.json`이 있다.

## 3. 설치와 빌드

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -c requirements/constraints.txt -e .
npm --prefix apps/web ci
npm --prefix apps/web run build
```

`-e`를 빼면 안 된다. 프로그램이 이 폴더를 기준으로 빌드된 화면을 찾는다.

**성공 기준:** 마지막 명령이 오류 없이 끝나고 `apps/web/dist/index.html`이 생긴다. 큰 파일 크기에 관한 경고는 무시해도 된다.

## 4. 준비 상태 확인

```bash
.venv/bin/python -m gdp.local_app --check
```

**성공 기준:** `실행할 준비가 됐습니다.`를 출력하고 종료 코드가 0이다. 아니면 출력된 항목을 해결하고 다시 실행한다.

## 5. 실행

```bash
.venv/bin/python -m gdp.local_app
```

이 명령은 끝나지 않고 계속 실행된다. 사용자의 터미널에서 실행하게 하거나 백그라운드 작업으로 실행한다. 다른 터미널에서 확인한다.

```bash
curl -s http://127.0.0.1:8765/api/v1/config
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/
```

**성공 기준:** 첫 번째 출력에 `default_parent`가 있고 두 번째는 `200`이다.

## 6. 사용자에게 알릴 것

- 접속 주소: <http://127.0.0.1:8765>
- 설치한 폴더의 전체 경로
- 다시 실행하는 명령: 그 폴더에서 `.venv/bin/python -m gdp.local_app`. 끝낼 때는 `Ctrl+C`
- 새로 설치하거나 바꾼 시스템 설정
- 확인하지 못한 단계가 있으면 그 내용
- 개인 작업용 AI 도우미 설정은 [CLI 설치 안내](INSTALL_CLI_LLM.md)를 따른다. 프로젝트 작업 방법은 [사용 안내](USAGE_LLM.md)를 따른다.

자동 시작 등록이나 바로가기는 사용자가 원할 때만 만든다.

## 오류별 대처

| 증상 | 원인과 대처 |
|---|---|
| `requires a different Python` | 3.12가 아닌 Python으로 만든 환경이다. `.venv`를 만든 주체를 확인하고 `python3.12 -m venv`로 다시 만든다. |
| `ensurepip is not available` | Debian·Ubuntu에서 `python3.12-venv`가 빠졌다. |
| `npm ci`의 엔진·문법 오류 | Node 버전을 확인한다. 22.12 이상의 22.x가 필요하다. |
| `--check`가 웹 화면이 없다고 함 | 3단계의 `npm --prefix apps/web run build`가 실패했거나 `-e` 없이 설치했다. |
| `address already in use` | 8765 포트를 다른 프로그램이 쓰고 있다. 이미 켜진 게임닥인지 먼저 확인한다. 포트는 고정이라 바꿀 수 없고, 다른 프로그램은 사용자 동의 없이 끄지 않는다. |
| 화면은 열리는데 요청이 403 | 주소가 `http://127.0.0.1:8765` 또는 `http://localhost:8765`인지 확인한다. 다른 주소·포트·프록시는 허용하지 않는다. |
| `바로가기나 연결 폴더 대신 실제 폴더를…` | 경로 중간에 심볼릭 링크가 있다. `pwd -P`로 확인한 실제 경로를 쓴다. macOS의 `/tmp`, `/var`도 링크다. |
| `전용 상태 폴더의 접근 권한을…` | `.runtime` 아래 폴더를 다른 사용자도 읽을 수 있다. 본인만 쓰는 폴더인지 확인하고 `chmod 700 .runtime/project-state`를 제안한다. |
| 이미지를 올릴 때 LFS 오류 | `git lfs version`이 동작하는지 확인한다. 설치 뒤에는 게임닥을 다시 실행한다. |

## 업데이트

기획 자료에 커밋하지 않은 변경이 있으면 먼저 사용자에게 알린다. 게임닥을 끈 뒤 설치 폴더에서 실행한다.

```bash
git status --short
git pull --ff-only
.venv/bin/python -m pip install -c requirements/constraints.txt -e .
npm --prefix apps/web ci
npm --prefix apps/web run build
```

`git status`에 사용자가 고친 파일이 나오거나 `--ff-only`가 실패하면 강제로 맞추지 말고 사용자에게 묻는다. 끝나면 4~5단계로 다시 확인한다.

## 제거

기획 자료는 사용자가 고른 별도 폴더에 있다. 설치 폴더만 지우면 프로그램과 프로젝트 연결 목록·MCP 토큰이 없어지고 기획 자료는 남는다. 삭제는 사용자가 요청한 때에만 하고, 지우기 전에 기획 자료 폴더가 설치 폴더 안에 있지 않은지 확인한다.
