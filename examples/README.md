# 가상 예제 원본

`project-backup/`는 전체 백업 시작과 복원 업로드 의도의 가상 입력이다. 0으로 된
SHA-256은 설명용 값이며 실제 유효한 ZIP이나 사용자 자료·복원 증거가 아니다.
완전한 묶음은 서버가 실제 원문/Git/LFS/state bytes를 수집·검증한 뒤 생성한다.

`document-import/`는 BOM/CRLF·마지막 개행 없는 일반 MD와 가상 보관 메타데이터·
명시 새 문서 설정·결정 입력이다. 실제 source/review/receipt·Git 증거는 임시
통합 검증을 따르며 사용자 자료나 전체 백업 완료를 뜻하지 않는다.

`sheet-import/`는 일반 CSV의 원본 bytes·가상 보관 메타데이터·명시 새 시트 매핑·
결정 입력 예제다. 사용자 자료가 아니며 입력 예제만으로 실제 적용/T49를 입증하지
않는다. 실제 source/review/receipt와 Git checkpoint는 임시 통합 검증을 따른다.

`document-export/`는 BOM/CRLF·unsupported 문법·참조·마지막 개행 부재를 보존하는
가상 MD와 대응하는 응답 메타데이터 예제다. info는 헤더 증거를 설명하며 API의 JSON
본문/추가 sidecar가 아니다. 실제 사용자 자료·저장·전체 백업 완료를 증명하지 않는다.

`sheet-export/`는 가상 시트 원문·CSV 전송 bytes와 대응하는 manifest 예제다.
타입/ID 매핑과 null·문자열 prefix·정확한 schema_source를 설명하며 실제 사용자
자료·Git/권한 검증이나 제품 import/적용 완료의 증거로 사용하지 않는다.

`project-diagnostics/`는 journal/검색 캐시 등이 아직 없는 가상 프로젝트의 section
상태와 민감 정보를 제외한 JSON 응답 예제다. 미확인을 정상/동기화 성공으로
대신하지 않으며 실제 파일·권한·환경 진단 결과로 사용하지 않는다.

`media-history-revert/`는 문서의 단일 고정 미디어 참조 교체 취소 준비·결정과
지원 불가 응답의 가상 fixture다. 실제 프로젝트·Git 원문·파일 hash·현재 권한을
증명하지 않으며 caller 원문·metadata·ChangeSet을 전달하지 않는다.

`document-history/unborn-list.json`은 아직 첫 커밋이 없는 저장소의 문서 이력 조회 응답
fixture다. 비어 있는 이력을 실제 저장·권한·운영 Git 조회의 증거로 사용하지 않는다.

이 디렉터리는 M0 검증용 가상 게임 데이터입니다. 실제 사용자 프로젝트에 자동 등록하지 않습니다.

- `documents/reference.md`: 메타데이터, 한글 Markdown, 미디어·시트 directive, 지원 밖 directive.
- `sheets/sheet_monsters`: 스키마와 SHA-256(row ID) 앞 두 글자 버킷의 JSONL.
- `assets`: 이 작업에서 생성한 1×1 단색 PNG와 사용자 설명 메타데이터. 그림의 의미를 분석해 추론하지 않았습니다.
- `valid`, `invalid`: 공통 계약의 형식 검증 사례. 예제 digest는 실제 원본의 최신성 증명이 아닙니다.

짧은 ID는 명세의 fixture 정책에 따릅니다. 운영 ID는 `new_id()`가 UUID 기반으로 발급합니다. 운영 대상 존재·권한·참조·읽음·최신성 검증은 형식 검증과 별도이며 M1 이후 Mutation Engine에서 완성합니다.

`projects/project.yaml`은 빈 프로젝트 메타데이터의 가상 fixture다. 실제 새 프로젝트에는 사용자 입력과 새 UUID를 쓰며 이 fixture나 M0 게임 자료를 복사하지 않는다.

기획 기록·대화·질문·변경안·블록 이동·실행 설정 fixture(`captures/`, `conversations/`, `chat/`, `proposal/`, `codex-*`, `question/`, `row-proposal/`, `block-transfer/`, `execution/` 등)는 ADR 0111 D단계에서 기능과 함께 제거했다. `assets/meta`와 `documents/captured-idea.md`의 `source_capture_id`는 과거 출처 metadata 예시로 남는다.

`references/`는 자료 참조 역조회의 조회 입력과 결과 fixture다. 입력은 고정 ID 위치·방향·
범위·종류·보관 구분·쪽 크기만 보내며 digest·경로·URL은 보내지 않는다. 결과 예제의 출처·대상
digest는 예제 원본(`documents/reference.md`, `sheets/sheet_monsters`)의 실제 값이고 manifest·
query digest는 가상값이다. 참조 목록과 발췌는 원문을 대신하지 않으며 전체 영향 범위를 뜻하지 않는다.
