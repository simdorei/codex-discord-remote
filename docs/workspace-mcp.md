# 기존 VPS MCP를 AGY와 로컬 Qwen 작업실에서 쓰기

앱별 접근 제한 없이 전체 PC 도구를 쓰려면 [일반 MCP 클라이언트 연결](mcp-client-compatibility.md)을 참고한다. 아래 설정은 선택적으로 앱별 도구·프로젝트를 제한하는 경우에 적용한다.

기존 VPS의 `/mcp`에서 OAuth 앱별로 사용할 도구와 프로젝트를 정한다. PC는 기존 `/bridge`로 나가는 연결을 재사용한다. 배포 전 검증용 변경이며, 이 기록의 실측은 Mac의 격리된 서버와 가짜 PC 프로젝트에서 진행했다.

## 어떤 코드인가

| 위치 | 역할 |
| --- | --- |
| `simdorei/codex-discord-remote`의 `remote_mcp_server/` | Python VPS 게이트웨이. OAuth, 도구 목록, PC 브리지 라우팅을 담당한다. |
| `simdorei/discord-lover`의 `crates/cdr-runtime/src/agy/` | Discord의 대화마다 AGY에 해당 대화의 MCP 연결을 붙이는 호스트다. |
| `codex_remote_mcp_workspace_client.py`와 `integrations/qwen-workspace-mcp.patch` | Qwen 작업실 워커에 대화별 연결을 넣고 기존 Mac 중계기가 도구 이름을 전달하게 한다. |

2026-12-09 KST에 운영 VPS의 공개 OAuth 문서 두 개와 상태 응답을 조회했다. 기준 커밋 `d1c23726e02ef95d67e9789975aa693c6846818b`에서 실행한 게이트웨이와 OAuth 문서의 값 전체, 상태 필드와 서비스명이 일치했다. 운영 컨테이너 이미지 ID와 소스 커밋은 VPS 안에서 대조해야 한다. [게이트웨이 기준 소스](https://github.com/simdorei/codex-discord-remote/tree/d1c23726e02ef95d67e9789975aa693c6846818b/remote_mcp_server)

## 운영 버전 확인

실제 VPS의 기존 Compose 디렉터리에서 아래 읽기 전용 명령으로 실행 중인 컨테이너와 이미지를 찾는다. 배포 폴더 또는 서비스 이름이 다르면 기존 운영 문서의 이름을 사용한다. 이미지 ID와 Git SHA는 각각 별도로 기록한다. [기존 VPS 운영 절차](vps-device-registration.md)

```sh
docker compose ps
cid=$(docker compose ps -q gateway)
docker inspect --format '{{.Image}} {{.Config.Image}}' "$cid"
image_id=$(docker inspect --format '{{.Image}}' "$cid")
docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image_id"
docker exec "$cid" sha256sum /app/remote_mcp_server/simdorei_mcp/app.py /app/remote_mcp_server/simdorei_mcp/broker.py
```

리비전 라벨이 비어 있으면 운영 파일을 원본 후보와 대조한다. 예를 들어 저장소에서 `git show d1c2372:remote_mcp_server/simdorei_mcp/app.py | shasum -a 256`로 비교할 수 있다. 일부 파일만 일치하면 그 파일에 한해서만 같은 버전이라는 뜻이다. 운영 이미지가 다른 버전이면 그 소스에 변경분을 이식하고 회귀 검사를 다시 실행한다.

## VPS 설정 순서

1. 운영 이미지 ID, 기존 Compose 설정, OAuth SQLite와 장치 등록 정보를 운영자 전용 위치에 보관한다. 실행 중인 SQLite의 백업에는 기존 운영 백업 또는 SQLite의 백업 API를 사용한다.
2. 기존 ChatGPT 연결의 **OAuth client_id**를 확인한다. 다른 기존 연결을 포함해 계속 쓸 앱을 모두 `legacy_client_ids`에 넣는다. SQLite에서 확인할 때는 `oauth_clients.client_id`와 등록 시각만 조회한다. 소유자 토큰, client secret, 등록 payload, 액세스·갱신 토큰은 대화나 로그에 넣지 않는다.
3. 기존 Compose 한 벌과 OAuth 볼륨을 사용한다. 새 게이트웨이를 처음 올릴 때 `SIMDOREI_MCP_WORKSPACE_ACCESS`에 `{"enabled":false,"legacy_client_ids":["기존-ID"],"clients":{}}`를 지정한다. 이 상태에서 기존 ChatGPT의 도구 조회와 새 클라이언트 차단을 먼저 확인한다. 이 설정 자체를 생략하면 기존 버전의 접속 정책이 적용된다.
4. AGY와 작업실용 Codex를 각각 별도의 OAuth 앱으로 등록하고 소유자 승인 절차를 진행한다. 승인 URL의 `client_id` 또는 VPS 등록 내역에서 앱별 ID를 확인한다. 클라이언트를 다시 등록해서 ID가 바뀌면 허용 목록도 바꿔야 한다. 동일한 소유자 계정을 쓰더라도 앱 ID는 분리한다.
5. PC 브리지가 테스트 프로젝트를 `project_upsert`로 등록하고 있는지 확인한다. 허용 대상은 실제 `device_id`와 현재 유효한 `project_scope`다. 외부에 보일 별칭은 `demo`처럼 고른다. 절대 폴더 경로와 장치 전체 선택은 일반 클라이언트 설정값으로 쓸 수 없다.
6. 아래 예시의 값을 실제 ID로 바꿔 기존 게이트웨이 환경에 **한 줄 JSON**으로 넣고, 새 설정이 로드되도록 기존 서비스만 갱신한다. 먼저 가짜 자료로 읽기 동작을 확인한다. 상시 서비스 배포와 변경 승인 절차는 기존 운영 절차를 따른다.

```json
{
  "enabled": true,
  "legacy_client_ids": ["existing-chatgpt-client-id"],
  "clients": {
    "agy-client-id": {
      "demo": {"device_id": "device-a", "project_scope": "registered-demo-scope"}
    },
    "qwen-client-id": {
      "demo": {"device_id": "device-a", "project_scope": "registered-demo-scope"}
    }
  }
}
```

기본 도구는 프로젝트 목록·열기·닫기, 파일 목록·읽기, Git 상태 조회다. 파일 쓰기를 열려면 앱에 `files:write`를 부여하고 해당 대상에 `"allow_write": true`를 설정한다. 명령이 필요하면 같은 OAuth 범위와 대상의 `"commands": ["fixture-check"]`를 사용한다. PC의 기존 매니페스트에도 같은 명령 ID가 있어야 한다. 일반 클라이언트에 원격 터미널이나 전체 PC 제어 도구를 제공하지 않는다. 승인된 명령의 출력도 상대 AI에게 전달되므로 일반 프로젝트용 명령만 등록한다.

### Windows 브리지에서 일반 폴더 한 개 등록

`discord-lover` 기준 커밋 `0b0020d`의 `cdr-remote-agent`는 기존 장치 연결 위에서 프로젝트 하나를 계속 등록·갱신할 수 있다. PC2에서 **이미 등록된 장치의 기존 브리지 설정**에 아래 항목을 넣는다. PC2에 설치된 빌드가 이 옵션을 지원하는지 먼저 확인한다. 폴더는 미리 만든 일반 프로젝트 전용 절대 경로다.

```dotenv
CODEX_REMOTE_MCP_PROJECT_SCOPE=registered-demo-scope
CODEX_REMOTE_MCP_PROJECT_NAME=demo
CODEX_REMOTE_MCP_WORKSPACE=C:\Workspaces\McpDemo
```

설정 갱신 후 브리지에서 `remote_mcp_project_ready`를 확인하고, VPS의 `device_id`와 `project_scope`를 위 값에 맞춘다. 기존 장치 자격증명을 쓰는 두 번째 프로세스를 동시에 시작하면 장치 연결이 교체될 수 있으므로 기존 브리지 한 개의 설정을 변경한다. 이 등록은 코덱스의 `!pro` 실행과 독립적이다. [Windows 브리지 설정 소스](https://github.com/simdorei/discord-lover/blob/0b0020d1646d62024b167e9cf2050681aa31cadc/crates/cdr-remote-agent/src/config.rs)

## 대화 분리와 개인정보

호스트는 신뢰하는 대화 ID별 난수를 만들어 `X-MCP-Conversation-Key` 헤더로 전송한다. 게이트웨이는 검증을 마친 OAuth 앱 ID·사용자와 그 헤더를 함께 확인한다. 프롬프트가 프로젝트 권한이나 대화 키를 정할 수 없다. 하나의 정적 헤더를 여러 대화에 복사한 클라이언트는 대화별 분리를 보장할 수 없다.

두 대화가 같은 PC 프로젝트를 동시에 열면 뒤의 요청은 `Project is busy`를 받는다. 다른 허용 프로젝트는 동시에 열 수 있다. `workspace_close`로 작업을 마치거나 5분간 사용하지 않으면 자리가 풀린다. PC 연결이 끊기거나 게이트웨이를 다시 띄우면 PC 재등록 후 `workspace_open`부터 다시 진행한다.

**민감 문서는 Tailscale 작업실 → Mac Qwen·OCR 경로에 둔다.** 여기의 VPS 도구가 읽은 파일 본문, 목록, 명령 출력은 VPS와 도구를 부른 클라이언트를 지난다. Discord 입력과 AGY 응답도 각 서비스의 처리 대상이다. 작업실의 민감 모드는 이 VPS MCP를 비활성화한다. 기존 다른 MCP, Codex 기록, 로컬 OS 파일 권한은 각 작업실 계정의 별도 설정이다. 같은 OS 계정에서 AGY가 자체 셸로 열 수 있는 파일까지 이 게이트웨이가 격리해 주지는 않는다.

## Discord Lover와 AGY

별도 AGY 호스트 변경을 함께 적용한다. 기존 `codex-agy.json` 또는 `DISCORD_AGY_CONFIG`가 가리키는 설정의 **기존 `config` 객체 안에** 아래 항목을 추가한다. `projects`는 그 설정에 이미 등록한 AGY 프로젝트 이름이다. 설정 파일 전체를 예제로 덮어쓰지 않는다.

```json
"workspace_mcp": {
  "url": "https://your-vps.example/mcp",
  "projects": ["approved-general-project"]
}
```

호스트는 지정 프로젝트의 Discord 스레드마다 키 하나를 DB에 저장하고 AGY가 세션을 열거나 재개할 때 HTTP MCP로 전달한다. 다른 프로젝트에는 이 MCP를 추가하지 않는다. 프로필이 바뀌면 실행 중인 턴이 끝난 뒤 ACP 프로세스가 새 설정을 읽는다. AGY 쪽 OAuth 등록과 로그인 후 가짜 프로젝트에서 `workspace_open`, `workspace_read_file`로 확인한다. 이번 AGY 실측은 미리 승인된 테스트 토큰으로 실행했다. 실제 운영 OAuth 로그인 및 갱신, Discord 메시지 왕복은 배포 후 확인할 항목이다. [AGY 공식 MCP 문서](https://antigravity.google/docs/cli/mcp/)

## Windows 로컬 Qwen 작업실

별도 작업실 계정·Codex 프로필에서 OAuth 로그인을 한 번 진행한다. `$endpoint`에는 운영 VPS 주소를 넣는다. 아래는 Codex CLI 0.169.1의 문법이다. PC2에 설치된 버전의 `codex mcp login --help`에서 옵션을 확인한다. 실제 Windows에서는 그 계정의 보안 저장소를 사용한다.

```powershell
$endpoint = 'https://your-vps.example/mcp'
codex -c "mcp_servers.vps_workspace.url='$endpoint'" -c "mcp_servers.vps_workspace.oauth_resource='$endpoint'" mcp login vps_workspace --scopes files:read
```

로그인 후 일반 프로젝트 워커에서 기존 Codex 프로세스를 시작할 때 아래 훅을 호출한다. 호스트 DB에서 읽은 **지속적인 대화 ID**를 사용한다. 매 실행마다 새로 생기는 작업 ID를 쓰면 대화를 재개할 수 없다. `worker_state`에는 해당 Windows 작업실 계정에만 ACL을 부여한 절대 경로를 준다. 이 Mac에서 Windows 워커 실행 파일은 교체하지 않았다.

```python
from codex_remote_mcp_workspace_client import workspace_options

options, headers_env = workspace_options(
    general_project=job.workspace_class == "general",  # 호스트가 저장한 분류
    endpoint=vps_mcp_url,
    thread_id=job.conversation_id,
    state_dir=worker_state,
)
cmd[1:1] = options
env.update(headers_env)
# 기존 로컬 Qwen provider, 기존 모델 인수와 함께 subprocess 실행
```

민감 모드는 `general_project=False`가 기본이다. 이때 유효한 비활성 Codex 설정만 만들고 대화 키나 OAuth 연결을 만들지 않는다. 일반 모드는 해당 서버에서 조회와 열기·닫기만 무인 승인한다. 파일 변경과 매니페스트 명령은 기존 명시 승인 대상이며, 무인 워커의 전역 정책이 `never`이면 거절된다. [Codex MCP](https://developers.openai.com/codex/mcp/) · [Codex 도구별 승인 설정](https://developers.openai.com/codex/config-reference/)

이 Mac의 기존 작업실 중계기는 특정 MCP 서버의 도구 이름만 Qwen이 받는 일반 함수로 변환한다. 포함된 [중계기 패치](../integrations/qwen-workspace-mcp.patch)는 여기에 `mcp__vps_workspace`를 추가한다. 작업실의 스테이징 복사본에서 `app/server.py`가 있는 상위 폴더를 기준으로 먼저 `git apply --check /path/to/qwen-workspace-mcp.patch`로 확인한다. 모델과 OCR 서버 주소는 기존 Tailscale 경로를 사용한다.

## 서비스 중지와 복귀

- 새 경로만 끄려면 기존 목록을 유지하고 `enabled`를 `false`로 바꿔 같은 게이트웨이를 다시 시작한다. 기존 ChatGPT 토큰은 계속 쓸 수 있다. Qwen 작업실·AGY는 각 설정에서도 이 MCP를 끌 수 있다.
- **프로필을 완전히 지우거나 구버전 이미지를 재가동**하면 구버전은 새 앱과 기존 앱을 구별할 수 없다. 먼저 새 앱의 OAuth 권한을 회수한다. 기존 OAuth DB를 백업하고, `enabled=false` 및 모든 기존·새 클라이언트 ID가 명시된 상태에서 게이트웨이를 멈춘 다음 **새 이미지의** 오프라인 명령을 한 번 실행한다. 기존 Compose 볼륨을 유지한다.
- `docker compose run --rm --no-deps gateway /app/.venv/bin/python -m remote_mcp_server.simdorei_mcp.retire_workspace_clients`는 새 클라이언트의 등록·토큰만 한 트랜잭션으로 회수한다. 분류하지 않은 인증이 있으면 작업을 중단한다. 이어서 기록한 기존 이미지와 Compose 구성으로 복구하고 기존 ChatGPT의 목록 조회·토큰 갱신, 새 앱의 접근·갱신 거절을 확인한다.

## 가짜 데이터 검증 결과

| 검증 | 이 Mac에서 확인한 결과 |
| --- | --- |
| VPS 후보 게이트웨이 회귀 테스트 | Python 165개 통과. Windows 전용 `ctypes.WinDLL`을 불러오는 두 테스트 모듈은 Mac 대상에서 제외했다. |
| Discord Lover AGY 호스트 | Rust AGY 테스트 61개 통과. Mac에서 전체 Rust 워크스페이스의 모든 대상이 `cargo check`를 통과. 브리지 설정·재연결 테스트 9개도 통과. 새 대화와 재개한 대화에 다른 헤더를 넘기고, 호스트 재시작 후 같은 스레드의 키를 유지하는 동작 포함. |
| Codex CLI 0.169.1 → Qwen4 35B A3B 8비트 → MCP → 테스트 PC | 모델이 프롬프트에 없던 파일 값과 Git 브랜치를 맞힘. 브리지에서 프로젝트 열기·읽기·Git 상태를 모두 기록. 수정한 중계 함수를 사용한 두 차례 실측은 13.6초, 14.0초. 별도 가짜 OAuth 등록·소유자 승인·로그인도 성공. |
| AGY 1.5.25 → 같은 MCP → 테스트 PC | 테스트용 OAuth 토큰으로 파일 값과 브랜치를 맞혔고, 해당 PC 브리지 명령 3개가 기록됨. |
| 접근 경계 | 미등록 앱, 다른 대화 키, 허용되지 않은 프로젝트·명령, 읽기 전용 프로젝트의 쓰기, 프로젝트 밖을 가리키는 링크를 거절. 연결 끊김과 유휴 만료 검사. |
| 원본 소스로 복귀 | 변경 전 Git 소스를 다시 실행해 기존 앱의 목록과 토큰 갱신 성공, 회수한 새 앱의 접근·갱신 거절을 확인. |
| Mac OCR 단독 호출 | 같은 가짜 한글 표에서 Apple Vision 0.3초, PaddleOCR 11.4초. 둘 다 지정한 숫자와 좌표를 반환했다. 이 측정은 VPS를 거치지 않은 Mac 로컬 호출 1회다. |

운영 확인이 남은 범위는 VPS 컨테이너 리비전, 운영 OAuth 재연결, 실제 PC2 계정의 폴더 권한·외부 통신, Windows 워커와 Discord의 전체 왕복이다. 오류를 재현할 때는 단계, 도구 이름, HTTP 상태, 소요 시간만 남기고 원본 내용·헤더·OAuth 코드·토큰은 제외한다.
