# termux-tg-bridge

Android Termux 환경에서 Python 표준 라이브러리만으로 동작하는 경량 Telegram CLI 브리지 모음입니다. 외부 패키지 설치 없이 각 CLI의 JSON 출력과 세션을 Telegram 봇에 연결합니다.

## 구성

- `tg_agy_bridge/` — Telegram ↔ Antigravity CLI (`agy`) 브리지
  - `tg_agy_bridge.py`: 장폴링(long polling) 본체
  - `tg_agy_watch.sh`: 중복 실행 방지(`flock`) 및 비정상 종료 시 10초 뒤 재시작 워처
  - `env.example`: 설정 파일 견본
- `tg_pi_bridge/` — Telegram ↔ Pi CLI (`pi`) 브리지 (`tg_agy_bridge.py` 기반 전환)
  - `tg_pi_bridge.py`: 장폴링(long polling) 본체
  - `tg_pi_watch.sh`: 중복 실행 방지(`flock`) 및 비정상 종료 시 10초 뒤 재시작 워처
  - `env.example`: 설정 파일 견본

## 주요 기능

- Python 표준 라이브러리만 사용(외부 의존성 없음)
- `ALLOWED_USER_IDS` 화이트리스트 기반 fail-closed 접근 제어
- 스트림/JSON 출력 기반 진행 상태·도구 호출 표시 및 마크다운 → Telegram HTML 변환(카드형 표·안전 분할·일반 텍스트 폴백)
- 사진·문서·음성·오디오·동영상(20MB 이하) 첨부 및 앨범 묶기 지원
- `setMyCommands` 봇 명령 메뉴 자동 등록

### 지원 명령어

- `tg_agy_bridge`: `/usage`, `/models`, `/model`, `/status`, `/new`, `/effort`, `/mode`, `/stop`, `/help`
- `tg_pi_bridge`: `/models`, `/model`, `/status`, `/new`, `/thinking`, `/stop`, `/help`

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
