# 교환 계약

도메인 정본은 `services/backend/gdp/contracts.py`, 생성된 JSON Schema는 `schemas/`에 있다. 여기에 같은 도메인 스키마를 중복 복사하지 않는다. `openapi.json`은 실제 FastAPI M0 검증 API에서 생성한다. 아직 SPEC 16절의 완성된 제품 API가 아니다. `http-types.ts`는 프로젝트 HTTP 계약의 TypeScript 생성물이며 웹 클라이언트는 이를 가져와 기존 타입 이름으로 내보낸다.

프로젝트 루트에서 생성·검사:

```bash
.venv/bin/python scripts/export_contracts.py
.venv/bin/python scripts/export_contracts.py --check
```

`--check`는 JSON 계약과 TypeScript 생성물을 함께 비교하며 파일을 변경하지 않는다. 요청 타입은 기존 OpenAPI validation schema를 사용한다. 응답 타입은 같은 Pydantic 모델의 serialization schema에서 생성하고 HTTP 응답에 항상 포함되는 기본값 필드도 필수로 표시한다. 따라서 `ProjectView.synced`가 선택적 입력처럼 취급되지 않는다. 이 출력 구분은 기존 JSON Schema·OpenAPI JSON이나 서버 모델을 변경하지 않는다.

생성기는 현재 계약의 로컬 `$ref`, 닫힌 object·required, enum·const·null·array와 `anyOf`를 지원한다. 지원하지 않는 schema는 넓은 타입으로 대체하지 않고 오류로 중단한다. 문자열 길이·정규식·수치 범위 같은 값 검증은 서버 JSON Schema의 책임이다.

Schema는 데이터의 형식을 검증한다. 실제 변경 권한·대상·read_set 최신성·Mutation Engine 트랜잭션을 대체하지 않는다. API의 `replace`는 클라이언트가 보낸 원문에 대한 계산이며, 서버 디스크에 저장하거나 원격 최신 버전을 읽지 않는다.
