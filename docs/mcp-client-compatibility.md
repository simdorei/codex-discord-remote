# 일반 MCP 클라이언트 연결

게이트웨이의 기본 PC 도구는 ChatGPT 전용 메타데이터 없이 사용할 수 있다.
OAuth 인증 후 일반 MCP `tools/list`, `tools/call`만 사용한다. 별도 HTTP 헤더,
앱별 접근 제한 정책, 클라이언트 플러그인을 추가할 필요가 없다.

1. `list_devices`로 연결된 PC를 확인한다. 대화 식별정보는 필요 없다.
2. `select_device`에 PC ID, 절대 작업 폴더와 게이트웨이의 `connector_resource`를
   전달한다. 첫 선택에는 `selection_id`를 생략한다.
3. 성공 응답의 `selection_id`를 저장하고 같은 대화의 후속 도구 인자에 넣는다.
   `select_project`로 등록 프로젝트를 선택하는 경우도 같다.
4. 새 대화에서는 새로 선택한다. 선택이 만료되거나 다른 대화가 같은 PC를
   선택해 교체되면, 옛 ID로 후속 작업을 실행할 수 없다. 변경 작업을 자동 재전송하지 않는다.

예를 들어 `select_device`가 반환한 ID가 `0123456789abcdef0123456789abcdef`라면:

```json
{
  "jsonrpc": "2.0",
  "id": 2,
  "method": "tools/call",
  "params": {
    "name": "device_info",
    "arguments": {"selection_id": "0123456789abcdef0123456789abcdef"}
  }
}
```

ID는 선택 대상을 가리키며 인증을 대신하지 않는다. 매 호출에서 OAuth 사용자,
클라이언트와 도구별 scope를 확인한다. ID를 다른 OAuth 앱에 전달해도 해당 선택을
사용할 수 없고, 토큰 갱신은 같은 사용자의 선택을 유지한다. 식별정보가 없는
요청을 계정 전체의 공통 선택으로 묶지 않는다. 도구 스키마에 선택 ID 인자가
공개되어 있으므로 사용자가 키를 찾아 입력할 필요 없이 모델이 응답을 이어 쓸 수 있다.
이 ID는 서버가 실제 UI 대화의 소유권을 증명하는 수단은 아니다. 같은 OAuth
앱·사용자 안에서 ID를 고의로 복사하면 같은 선택을 가리키므로 대화 간 공유하지 않는다.

기존 ChatGPT의 `openai/session`은 선택적으로 계속 지원한다. 이 메타데이터를
보내는 클라이언트는 기존 호출을 그대로 사용하며 `selection_id`를 함께 보내지 않는다.
기존 `SIMDOREI_MCP_WORKSPACE_ACCESS`를 설정한 설치의 앱별 도구·프로젝트 정책은
그대로 적용된다. 제한된 workspace 도구의 기존 호스트 헤더 계약을 기본 PC 도구와
혼동하지 않는다.

## 검증 범위

`tests/test_remote_mcp_client_neutral.py`는 ChatGPT가 아닌 OAuth 클라이언트 이름과
콜백 URL로 등록하고, 메타데이터와 전용 헤더 없이 실제 HTTP MCP와 시험용
WebSocket PC 브릿지를 통과한다. 목록, PC·프로젝트 선택, 파일 읽기, 터미널,
이미지 응답, 두 PC의 동시 선택, 다른 앱의 ID 재사용 거부, 토큰 갱신, 만료,
권한 부족 및 기존 제한 정책을 확인한다.

이 시험은 일반 MCP 호출 호환성을 검증한다. Gemini 웹 서비스의 계정·지역별
사용 가능 여부나 Gemini의 실제 도구 선택 동작을 검증한 것은 아니다.
