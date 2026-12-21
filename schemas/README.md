# 공통 JSON Schema

`project-backup-{start,action,view,manifest}`와 `project-restore-*`는 디스크 기반 전체
원형 보존과 빈 로컬 목적지 복원의 닫힌 계약이다. 새 세션의 resume 조회도 실행하지
않고 검증된 프로젝트 binding과 원래 signed 작업·동일 결정 티켓을 대사한다.
Schema 유효성은 전체 bytes/Git/LFS 폐쇄성·원문 건강도·실제 복원 성공과 구분한다.

`document-import-{source,targets,prepare,decision,view}.schema.json`은 MD 원본 보존·
명시 새 문서/고정 ID 교체·전체 검토/결정의 닫힌 계약이다. raw Mutation envelope는
HTTP/AI 입력이 아니며 실제 원본·독립 projection·Git/receipt를 검증한다.

`sheet-import-{source,targets,prepare,decision,view}.schema.json`은 원본 파일 보존과 명시
매핑·검토/결정의 닫힌 JSON 계약이다. 임의 ChangeSet/경로/명령의 권한을 부여하지
않으며 실제 파일·서명 관계·현재 원문·Git checkpoint를 추가 검증한다.

`document-export-info.schema.json`은 단일 MD 다운로드 헤더의 닫힌 메타데이터 계약이다.
고정 project/document scope·버전·bytes 길이/SHA-256·저장 관측을 표현하며
API 본문이 JSON이라는 뜻이 아니다. 실제 본문은 정확한 MD bytes이고 원본·
cold 무복구·scope/내용 일치는 서버와 실제 임시 프로젝트에서 검증한다.

`sheet-export-manifest.schema.json`은 저장된 단일 시트의 가역 CSV/TSV와 함께
ZIP에 포함되는 닫힌 매핑 계약이다. 정확한 schema_source 문자열·파일 hash·열
위치/ID/사용자명·타입·전송 프로필/한도를 보존한다. 실제 원본 snapshot·권한·
binary ZIP 일치와 import/적용은 Schema 유효성만으로 증명하지 않는다.

`project-diagnostics-{view,export}.schema.json`은 실제 프로젝트 운영 상태의 읽기
전용 section 계약이다. 저장/Git·원본·검색 캐시·환경의 확인 범위와 제한/미확인을
표현하고 export는 별도 allowlist DTO를 사용한다. 무복구·파일 불변은
Schema만으로 증명되지 않으며 서버와 실제 임시 프로젝트에서 검증한다.

`media-history-revert-*.schema.json`은 같은 문서의 고정 gd-media 블록 한 곳의
과거 A→B 교체를 검토/명시 적용하는 닫힌 계약이다. 서버가 실제 Git/LFS 파일,
현재 전체 문서와 A/B metadata digest를 확인하고 공통 Mutation Engine으로 참조만
취소한다. metadata·파일·operations를 caller가 제출하는 입력은 받지 않는다.
Schema 유효성은 실제 원문/파일 완전성·checkpoint/저장 receipt를 대신하지 않는다.

`document-history-*.schema.json`은 Git에서 재생성하는 읽기 전용 문서 커밋 목록·상세다.
고정 ID·실제 과거 위치·원문 bytes digest·HEAD·직계 부모·조회 한도와 미지원 범위를
표현한다. 별도 영구 이력 DB·복원 입력·미디어 실행 계약을 만들지 않는다.

`gdp.contracts`의 Pydantic 모델에서 생성한 JSON Schema 2020-12입니다. 문서 metadata, sheet, row, asset, read set, reference, ChangeSet 15종을 정의합니다. capture·provider result와 `merge_documents`·`split_document`는 ADR 0111 D단계에서 제거했습니다. 모델은 strict type과 extra-forbid를 사용합니다.

동작 검증(열별 타입·운영 ID 발급·현재 digest·참조 존재·권한·작업 크기·formula cycle·시트 unique·Migration)은 Schema만으로 충분하지 않습니다. `validate_row`는 정수 범위, boolean/문자열 구분, decimal 고정 scale, null/빈값 구분을 검사합니다. 식·조회 AST는 허용 노드만 표현하며 코드·SQL·셸을 실행하지 않습니다. AST 실행과 cycle 검증은 M3 범위입니다.

ID의 짧은 fixture 형태를 허용하지만 운영 생성은 UUID 기반입니다. temporary ID 치환은 M1에서 별도 구현합니다. 현재 create operation에는 앱이 미리 발급한 ID를 사용합니다.

원문 Markdown codec은 별도 bytes 보존 계약입니다. 문서 전체를 JSON이나 HTML로 재저장하지 않습니다.

`summary-metadata.schema.json`은 저장된 요약 옆 `.meta.json`의 dependency 계약이다(이전 이름 `context-summary-metadata`).
`proposal-decision.schema.json`은 가져오기·이력 되돌리기·시트 열 검토가 함께 쓰는 명시 결정 입력이다(`gdp.decision_contracts`).
기획 기록·문맥·질문·목적별 변경안·블록 이동·단순 명령·반영 정책·실행 설정·요약 생성 schema는 ADR 0111 D단계에서 제거했다.

`project*.schema.json`은 `gdp.project_contracts`의 초기 설정 계약이다. `project`는 원본 `project.yaml`이며 저장 위치·최근 열기·중복 요청은 별도 운영 상태다. 신규 생성에는 실제 Git과 경로 검증이 필요하며 schema 통과만으로 저장 성공을 표시하지 않는다.

`reference-*.schema.json`은 `gdp.reference_contracts`에서 생성한 자료 참조 조회 계약이다.
참조는 문서 삽입·본문 내부 링크·시트 참조 열·`related_ids`·보기의 대상 시트에서 결정적으로
파생하며 원본·검색 캐시에 저장하지 않는다. 결과는 반환 수와 전체 수·현재/보관 수를 구분하고,
대상이 없으면 원본에 적힌 ID와 `missing`을 함께 둔다. 계약 통과는 현재 권한·원본 세대를 증명하지 않는다.
