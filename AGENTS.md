# 코드 작업 안내

이 저장소의 **코드를 고치는** 사람과 AI를 위한 규칙이다. 게임닥 설치는 [INSTALL_LLM.md](INSTALL_LLM.md), 개인용 AI 도우미의 CLI 설치는 [INSTALL_CLI_LLM.md](INSTALL_CLI_LLM.md), 게임닥 사용 요청과 기획 자료 작업은 [USAGE_LLM.md](USAGE_LLM.md)를 따른다.

## 구성

| 위치 | 내용 |
|---|---|
| `services/backend/gdp/` | Python 3.12 · FastAPI 서버. 저장·검증·Git·MCP |
| `services/backend/gdp/local_app.py` | 로컬 실행 진입점 |
| `services/backend/gdp/agent_skills/` | MCP로 제공하는 제품용 AI 스킬 |
| `apps/web/src/` | React · TypeScript 화면 |
| `schemas/`, `packages/contracts/` | 서버 모델에서 생성한 계약. 직접 고치지 않는다 |
| `examples/`, `tests/` | 가상 예제와 테스트 |

코드 주석의 `ADR 번호`, `SPEC`, `docs/…`는 공개하지 않은 설계 기록을 가리킨다. 이 저장소에 없는 것이 정상이며, 주석 자체의 설명과 테스트를 기준으로 삼는다.

## 지킬 것

- 원본은 사용자의 Markdown·JSON·JSONL·미디어 파일이고 영구 이력은 Git이다. 검색 DB나 캐시를 원본으로 쓰지 않는다.
- 모든 쓰기는 기존 Mutation Engine을 거치고 관측한 digest를 확인한다. 화면과 MCP에 별도 저장 경로를 만들지 않는다.
- 자동 커밋이나 자동 푸시를 만들지 않는다. 사용자의 staging을 건드리지 않는다.
- 기획 도구는 공통 호출 래퍼에 연결해 MCP와 로컬 AI 도우미에서 함께 쓴다. AI 도우미는 사용자가 설치한 로컬 CLI를 실행하며 서버에서 모델 API를 직접 호출하지 않는다.
- `ParkD-*`, `parkd*`로 시작하는 이름은 저장된 자료·백업이 쓰는 형식 식별자다. 바꾸면 기존 자료를 읽지 못한다.
- 화면 문구는 `t('한국어 원문')`(`apps/web/src/i18n`)으로 감싸고, 영어는 `apps/web/src/i18n/en/*.ts`에 같은 한국어 원문을 키로 추가한다. 기본 언어는 영어이고 테스트는 한국어로 실행된다. 짧은 단어는 `t('추가', undefined, 'action')`처럼 문맥을 붙여 구분한다. `i18n/coverage.test.ts`가 번역 누락을 잡는다.
- 서버가 화면으로 보내는 메시지는 한국어로 쓰고, 영어는 `services/backend/gdp/i18n_en/*.py`에 같은 한국어 원문(f-string은 `{식}`을 그대로 둔 틀)을 키로 추가한다. 웹이 `Accept-Language: en`을 보내면 응답 경계(`gdp/i18n.py`)에서 번역한다. 새 문구는 `python scripts/i18n_server_keys.py --missing`으로 빠진 항목을 확인하고, 메시지가 아닌 한국어 문자열(파싱 키·저장 형식 등)은 `# i18n-ignore: 이유`로 표시한다. AI가 읽는 MCP·스킬·`agent_guidance` 문구는 한국어로 둔다.
- 테스트는 임시 폴더에서만 한다. 사용자의 실제 기획 자료로 시험하지 않는다.

## 개발과 검사

```bash
.venv/bin/python -m pip install -c requirements/constraints.txt -r requirements/dev.in -e .
.venv/bin/python -m pytest tests/<관련 파일>.py
npm --prefix apps/web run typecheck
npm --prefix apps/web run test
.venv/bin/python scripts/export_contracts.py --check
```

API 모델을 바꿨으면 `scripts/export_contracts.py`를 `--check` 없이 실행해 계약을 다시 만든다. 화면 개발 중에는 `gdp.local_app`을 켜 둔 채 `npm --prefix apps/web run dev`로 <http://127.0.0.1:5173>을 쓴다.

실행하지 않은 검사를 통과했다고 적지 않는다.
