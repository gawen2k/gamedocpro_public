# 문서 편집 입력 예시

값의 ID·digest는 예시다. 실제 값은 `read_source` 결과에서 읽는다.

## 새 문서

```json
{
  "project_id": "<project_id>",
  "expected_server": "gamedocpro-local",
  "request_key": "create-shop-draft-20261129a",
  "title": "상점 시스템",
  "module": "economy",
  "status": "draft",
  "summary": "재화 소비처와 상품 갱신 규칙",
  "tags": ["경제", "상점"],
  "blocks": [
    "## 목적\n\n플레이어가 전투 보상 재화를 소비할 곳을 만든다.",
    "## 상품 갱신\n\n- 매일 05:00(서버 시각)에 갱신한다.\n- 미확정: 유료 갱신 횟수"
  ]
}
```

## 블록 하나 교체와 상태 변경

```json
{
  "project_id": "<project_id>",
  "expected_server": "gamedocpro-local",
  "request_key": "edit-combat-crit-20261129a",
  "document_id": "<doc_...>",
  "expected_digest": "<read_source 결과의 reference.digest>",
  "operations": [
    {"op": "replace_block", "block_id": "<blk_...>", "body": "치명타 배율은 1.8이다. 보스에게는 1.5를 적용한다."},
    {"op": "update_metadata", "status": "review"}
  ]
}
```

## 블록 뒤에 새 블록 넣기

```json
{"op": "insert_blocks", "after_block_id": "<blk_...>", "blocks": ["## 예외\n\n튜토리얼 구간에서는 치명타가 발생하지 않는다."]}
```

`expected_server`는 세션에서 확인한 서버 이름(`open_project`의 `server`의 `name`)이다. 서버 이름이 다르면 저장되지 않고
`environment_mismatch`가 돌아온다.

## request_key 정하기

- 16~100자의 영문·숫자·`_`·`-`.
- 변경마다 새 키를 쓴다. 응답을 잃어 같은 변경을 다시 보낼 때만 같은 키와 같은 입력을 쓴다.
- 여러 문서를 차례로 만들 때는 작업 이름과 순번을 넣어(예: `import-world-0003`) 재시도할 때 같은 키가 나오게 한다.
