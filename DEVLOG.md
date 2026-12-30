# DEVLOG

## 2026-12-30 — `tg_pi_bridge` 표 카드 간격 통일 및 `-` 시작 프롬프트 방어
<!-- gemini-edited: 2026-12-30 | Gemini Helium (High) | 이 항목 작성 -->

- 무엇을: `tg_pi_bridge.py`의 `_format_table_cards()`에 여러 줄 항목 간 빈 줄 1개 추가 로직을 반영해 `tg_agy_bridge.py`와 동일하게 맞추고, `_build_cmd()`에 `--` 구분자(`cmd.extend(["--", prompt])`)를 추가했다.
- 왜 이 방식인가: `tg_pi_bridge`는 초기 이식 시점의 표 카드 렌더러여서 여러 줄 항목이 붙어서 출력됐고, 프롬프트가 `-/new...`처럼 `-`로 시작하면 `pi` CLI가 옵션으로 오인해 `Error: Unknown option`을 내던 문제를 해결하기 위해서다.
- 알려진 한계 / 개선 후보: `@`로 시작하는 일반 문장이 파일 참조로 해석될 가능성은 별도 테스트 후 필요 시 보완한다.

## 2026-12-30 — `send_text` · `edit_text` 링크 미리보기 비활성화
<!-- gemini-edited: 2026-12-30 | Gemini Helium (High) | 이 항목 작성 -->

- 무엇을: `tg_pi_bridge.py`와 `tg_agy_bridge.py`의 `send_text()` 및 `edit_text()`에 `"disable_web_page_preview": True`를 추가했다.
- 왜 이 방식인가: 진행 메시지(`editMessageText`)에 찍힌 bash 명령어의 `.json` URL에 대해 텔레그램이 자동 링크 미리보기를 생성하며 붉은 `X .json` 카드를 표시하던 문제를 기존 `_send_markdown_chunk()`와 같은 옵션으로 막기 위해서다.
- 알려진 한계 / 개선 후보: Bot API 7.0 이상 권장 형식인 `link_preview_options: {"is_disabled": True}`로 추후 일괄 전환 가능하다.

## 2026-12-30 — `tg_agy_bridge` · `tg_pi_bridge` 공개 저장소 초기 구성
<!-- gemini-edited: 2026-12-30 | Gemini Helium (High) | 이 항목 작성 -->

- 무엇을: Android Termux의 `~/.local/bin/`과 `~/.config/`에서 운영 중인 `tg_agy_bridge`·`tg_pi_bridge` 사본을 `tg_agy_bridge/`, `tg_pi_bridge/` 폴더 구조로 묶고 `.gitignore`·`README.md`·`DEVLOG.md`와 함께 공개 저장소 `okdk7788/termux-tg-bridge`로 정리했다.
- 왜 이 방식인가: 실행 중인 브리지 프로세스와 `~/.bashrc`·`~/.termux/boot/start-services.sh`를 건드리지 않고 코드 버전 관리와 공개 공유를 분리하기 위해 사본 저장소로 구성했다. `tg_agy_bridge/env.example`의 개인 환경 주석은 일반화했고, `tg_pi_bridge/env.example`에 실수로 기재된 봇 토큰은 원본과 저장소 사본 모두 `YOUR_BOT_TOKEN_HERE`로 교체했다.
- 알려진 한계 / 개선 후보:
  - `~/.local/bin/`의 실행 파일과 저장소 사본이 분리되어 있어 코드 수정 후 수동 동기화(또는 별도 심볼릭 링크 전환)가 필요하다.
  - `tg_agy_bridge.py`와 `tg_pi_bridge.py`의 공통 Telegram API·HTML 렌더링 로직이 중복되어 있어 추후 공통 모듈 분리 후보이다.
