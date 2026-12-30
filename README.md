# termux-tg-bridge

Android Termux 환경에서 Python 표준 라이브러리만으로 동작하는 경량 Telegram CLI 브리지 모음입니다. 외부 패키지 설치 없이 각 CLI의 JSON 출력과 세션을 Telegram 봇에 연결합니다.

## 구성

- `tg_agy_bridge/` — Telegram ↔ Antigravity CLI (`agy`) 브리지
  - `tg_agy_bridge.py`: 장폴링(long polling) 본체
  - `tg_agy_watch.sh`: 중복 실행 방지(`flock`) 및 종료(`rc=0` 포함) 시 10초 뒤 재시작 워처
  - `env.example`: 설정 파일 견본
- `tg_pi_bridge/` — Telegram ↔ Pi CLI (`pi`) 브리지 (`tg_agy_bridge.py` 기반 전환)
  - `tg_pi_bridge.py`: 장폴링(long polling) 본체
  - `tg_pi_watch.sh`: 중복 실행 방지(`flock`) 및 종료(`rc=0` 포함) 시 10초 뒤 재시작 워처
  - `env.example`: 설정 파일 견본
- `tg_review/` — 변경분 코드 리뷰 도구
  - `tg_review.py`: `agy` 기반 변경분 리뷰 실행 및 방 진행 상태 파일 기록

## 주요 기능

- Python 표준 라이브러리만 사용(외부 의존성 없음)
- **개인 대화(`chat.type == "private"`)에서만 응답**하며, 단체방 등 그 외 대화는 허용 목록 검사 전에 로그 없이 무시
- `ALLOWED_USER_IDS` 화이트리스트 기반 fail-closed 접근 제어
- 스트림/JSON 출력 기반 진행 상태·도구 호출 표시 및 마크다운 → Telegram HTML 변환(카드형 표·안전 분할·일반 텍스트 폴백)
- 사진·문서·음성·오디오·동영상(20MB 이하) 첨부 및 앨범 묶기 지원
- `setMyCommands` 봇 명령 메뉴 자동 등록

### 지원 명령어

- `tg_agy_bridge`: `/usage`, `/models`, `/model`, `/status`, `/new`, `/effort`, `/mode`, `/stop`, `/help`
- `tg_pi_bridge`: `/models`, `/model`, `/status`, `/new`, `/thinking`, `/stop`, `/help`

## 워처 동작

- 두 워처(`tg_agy_watch.sh`, `tg_pi_watch.sh`)는 `watch.lock`으로 중복 실행을 막고(이미 실행 중이면 조용히 종료 코드 `0`), 브리지 파일이나 `env` 파일이 없으면 로그를 남기고 `1`로 종료합니다.
- **정상 종료(`rc=0`)를 포함한 모든 종료 뒤에 기본 10초 후 다시 시작합니다.**
- 워처에 `SIGTERM`·`SIGINT`·`SIGHUP`을 보내면(`nohup`으로 띄웠으면 `SIGHUP`은 무시) 자식 `python3`에 `SIGTERM`을 전달하고 유예 시간(기본 15초)을 기다린 뒤에도 남아 있으면 `SIGKILL`로 정리하고 종료합니다. 재시작 대기 중 신호를 받으면 즉시 종료합니다.
- 자식 `python3`에는 잠금 fd `9`를 넘기지 않습니다.
- 유예 시간과 재시작 간격은 환경변수 `WATCH_STOP_GRACE_SEC`(기본 `15`), `WATCH_RESTART_DELAY_SEC`(기본 `10`)로 바꿀 수 있습니다.

## `tg_review` 사용법

- 실행: `python3 tg_review/tg_review.py` (세부 옵션은 `--help` 참고)

  ```bash
  # 커밋하지 않은 변경을 검토
  python3 tg_review.py ~/my-repo "빈 입력에서도 오류 없이 동작한다"
  # 이미 커밋한 변경은 기준 커밋을 지정, 전체 파일은 --all, 범위는 --path
  python3 tg_review.py ~/my-repo "완료 기준" --base HEAD~1
  python3 tg_review.py ~/my-repo "완료 기준" --all --path src
  ```

  - 리뷰 실행 파일은 환경변수 `TG_REVIEW_AGY`가 있으면 그 값을, 없으면 `PATH`의 `agy`를 사용합니다.
  - 상태 폴더는 환경변수 `TG_REVIEW_STATE_DIR`가 있으면 그 값을, 없으면 `~/.local/state/tg_review`를 사용합니다(폴더 `0700`, 파일 `0600`, 시작 시 24시간 지난 파일 정리).
  - 크기 상한은 180,000바이트이며 초과하면 자르지 않고 거절합니다. 비밀 파일 이름(`env`·`.env*`·`*.env`(`.env.example` 제외)·`*.pem`·`*.key`·`*.p12`·`*.pfx`·`id_rsa*` 등 SSH 키·`.netrc`·`.npmrc`·`credentials.json` 등)과 심볼릭 링크는 제외하고 텔레그램 봇 토큰 모양 문자열은 가립니다. 이름으로 거르는 것이라 일반 이름의 파일에 적힌 다른 비밀값은 걸러지지 않습니다.
  - 답변에 `## 결함`·`## 완료 기준 대조` 절이 없거나 판정과 목록이 어긋나면 끊긴 리뷰로 보고 `4`를 냅니다. `--path`에 맞는 파일이 하나도 없으면 `2`를 냅니다.
- 종료 코드:
  - `0`: 성공
  - `2`: 인자 오류
  - `3`: 변경 없음
  - `4`: 리뷰 실패·표지 또는 판정 없음
  - `5`: 크기 초과
  - `124`: 시간 초과
  - `143`: 중단
- 방의 진행 표시:
  - 브리지는 `[proc.pid, pid_start]`가 `ancestors`에 포함된 상태 파일만 최근 3개까지 표시합니다(깨진 JSON 무시).
  - 상태(`reviewing`, `writing`, `done`, `failed`)와 판정(`결함 있음`, `결함 없음`) 또는 결함 건수를 보여 주며, 리뷰 파일이 있을 때만 진행 메시지를 주기 수정합니다.
  - 끝나지 않았는데 heartbeat(2초마다 갱신)가 20초를 넘으면 `⚠️ 리뷰어 응답 없음`, 턴이 끝났는데 리뷰가 진행 중이면 `❌ 리뷰 결과를 받지 못한 채 턴 종료`로 표시합니다.

## 설치 및 실행

두 브리지를 함께 실행하는 경우 `getUpdates` 충돌을 피하려면 `@BotFather`에서 **서로 다른 봇 토큰**을 발급해 각각 설정해야 합니다.

### 1. 파일 배치

```bash
mkdir -p ~/.local/bin ~/.config/tg_agy_bridge ~/.config/tg_pi_bridge

cp tg_agy_bridge/tg_agy_bridge.py tg_agy_bridge/tg_agy_watch.sh ~/.local/bin/
cp tg_pi_bridge/tg_pi_bridge.py tg_pi_bridge/tg_pi_watch.sh ~/.local/bin/
chmod 700 ~/.local/bin/tg_agy_bridge.py ~/.local/bin/tg_agy_watch.sh \
          ~/.local/bin/tg_pi_bridge.py ~/.local/bin/tg_pi_watch.sh

cp tg_agy_bridge/env.example ~/.config/tg_agy_bridge/env
cp tg_pi_bridge/env.example ~/.config/tg_pi_bridge/env
chmod 600 ~/.config/tg_agy_bridge/env ~/.config/tg_pi_bridge/env
```

### 2. 환경 변수 설정

`~/.config/tg_agy_bridge/env` 및 `~/.config/tg_pi_bridge/env`에 실제 `TG_BOT_TOKEN`과 양수 숫자형 Telegram 사용자 ID(`ALLOWED_USER_IDS`, 쉼표 구분)를 입력합니다. `env.example` 파일에는 실제 토큰을 넣지 마십시오.

- **우선순위:** 두 브리지 모두 `env` 파일 값이 셸 환경변수보다 우선합니다.
- **빈 값 처리:** 경로·시간 변수의 빈 값은 기본값으로 대체됩니다. 모델·강도·모드 변수의 빈 값은 빈 상태로 유지되며, `ALLOWED_USER_IDS`가 비어 있으면 기동을 거부합니다.
- **제한 시간:** 두 브리지의 기본 턴 제한 시간(`AGY_TIMEOUT_SEC`, `PI_TIMEOUT_SEC`)은 코드와 `env.example` 모두 **`1200`초**입니다.
- **`pi` 브리지 환경:** `tg_pi_bridge`는 상속된 `PI_*` 환경변수를 지운 뒤, 현재 환경에 없는 키만 `~/.env_exports`에서 채워 `pi`에 넘깁니다.
- `AGY_SKIP_PERMISSIONS`는 원격 자동 승인 위험을 감수할 때만 `true`로 설정합니다(기본 `false`).

### 3. 실행

```bash
~/.local/bin/tg_agy_watch.sh &
~/.local/bin/tg_pi_watch.sh &
```

Termux 재시작 시 자동 기동이 필요하면 `~/.termux/boot/start-services.sh` 등에서 위 워처 스크립트를 호출하면 됩니다.

## 보안 주의

- 실제 봇 토큰이 담긴 `env` 파일은 반드시 `chmod 600`으로 유지하고 git에 커밋하지 마십시오.
- 로그·상태 파일은 `~/.local/state/tg_agy_bridge/`, `~/.local/state/tg_pi_bridge/`에 저장됩니다.

<!-- gemini-edited: 2026-12-30 | Gemini Helium (High) | termux-tg-bridge README 작성 -->
<!-- gemini-edited: 2026-12-30 | Gemini Helium (High) | 워처 재시작·시그널, tg_review 사용법·종료코드·진행표시, 개인대화·env 우선순위·1200초·~/.env_exports 반영 -->
