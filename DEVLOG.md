# DEVLOG

## 2026-12-30 — `tg_agy_bridge` · `tg_pi_bridge` 공개 저장소 초기 구성
<!-- gemini-edited: 2026-12-30 | Gemini Helium (High) | 이 항목 작성 -->

- 무엇을: Android Termux의 `~/.local/bin/`과 `~/.config/`에서 운영 중인 `tg_agy_bridge`·`tg_pi_bridge` 사본을 `tg_agy_bridge/`, `tg_pi_bridge/` 폴더 구조로 묶고 `.gitignore`·`README.md`·`DEVLOG.md`와 함께 공개 저장소 `okdk7788/termux-tg-bridge`로 정리했다.
- 왜 이 방식인가: 실행 중인 브리지 프로세스와 `~/.bashrc`·`~/.termux/boot/start-services.sh`를 건드리지 않고 코드 버전 관리와 공개 공유를 분리하기 위해 사본 저장소로 구성했다. `tg_agy_bridge/env.example`의 개인 환경 주석은 일반화했고, `tg_pi_bridge/env.example`에 실수로 기재된 봇 토큰은 원본과 저장소 사본 모두 `YOUR_BOT_TOKEN_HERE`로 교체했다.
- 알려진 한계 / 개선 후보:
  - `~/.local/bin/`의 실행 파일과 저장소 사본이 분리되어 있어 코드 수정 후 수동 동기화(또는 별도 심볼릭 링크 전환)가 필요하다.
  - `tg_agy_bridge.py`와 `tg_pi_bridge.py`의 공통 Telegram API·HTML 렌더링 로직이 중복되어 있어 추후 공통 모듈 분리 후보이다.
