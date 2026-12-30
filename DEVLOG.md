# DEVLOG

## 2026-12-30 — 두 브리지 결함 수정, 폰 안에서 도는 리뷰 명령 `tg_review`와 방 표시 추가

- 무엇을:
  - 브리지: 긴 표·긴 코드 줄 나누기, 준비 중 `/stop`, 실행·준비 중 `/new`, CLI 오류·미완 답변 표시, 단체방 무응답, 종료 신호 처리, 중복 실행 잠금, 429 재시도, 기본 제한 시간 300→1200초.
  - `tg_review.py`: 변경 diff와 완료 기준을 `agy --agent reviewer`에 보내고 결과를 검사해 종료 코드로 알린다. 진행 상태를 `~/.local/state/tg_review/`에 남기고, 브리지는 자기가 띄운 프로세스 나무에 속한 리뷰만 진행 메시지에 보인다.
  - 워처: 신호를 받으면 브리지까지 정리하고 끝난다(전에는 워처만 죽고 브리지가 남았다).
- 왜 이 방식인가:
  - 리뷰 진행률은 알 수 없다. `agy`는 생각하는 동안 아무 이벤트도 내지 않는다. 그래서 경과 시간과 생존 신호(2초마다)만 보인다.
  - 입력은 표준입력 `stream-json`으로 보낸다. 명령 인자는 길이 제한(인자 하나 128KB)에 걸린다. 상한 180,000바이트는 실측이다 — 285KB를 보내면 `agy`가 약 191KB 뒤를 알리지 않고 버렸고 178KB는 온전했다. 자르지 않고 거절해 범위를 좁히게 한다.
  - 상태 파일은 PID와 시작 시각을 함께 적는다. PID만 보면 재사용된 번호의 남의 리뷰를 보이게 된다.
  - 열 제목이 긴 표는 글자 수가 아니라 행 수를 반씩 줄여 나눈다. 카드마다 열 제목이 되풀이되어, 글자 수 상한만 줄이면 값이 한 글자씩 쪼개져 수백 건이 나갔다.
  - 요청의 세션 번호는 실행 직전이 아니라 받은 시점의 것으로 고정한다. 첨부를 받는 동안 `/new`가 오면 앞 요청이 새 대화에 끼어들었다.
  - 턴이 끝날 때 남은 리뷰를 브리지가 정리한다. `agy`가 끝나면서 리뷰 명령을 KILL하면 그 아래 `agy`가 고아로 남아 계속 돌았다(실측). 상태 파일의 `child`(PID·시작 시각)로 찾는다.
  - `agy`가 띄운 셸에는 termux-exec 설정이 없어 `#!/usr/bin/env node`인 `agy`를 바로 실행하면 ENOENT가 난다(실측). `tg_review`가 셔뱅을 읽어 해석기를 PATH에서 찾아 붙인다. 리뷰 명령도 `python3 …`로 부른다.
- 알려진 한계 / 개선 후보:
  - 두 브리지의 공통 코드는 복제되어 있다. 고칠 때 양쪽을 같이 고친다.
  - 새 세션(`setsid`)으로 떨어져 나간 손자 프로세스는 부모가 끝난 뒤에는 찾지 못한다. 실제 사례가 없어 보류했다.
  - 비밀 파일은 이름으로만 거른다. 일반 이름의 파일에 적힌 비밀값은 봇 토큰 꼴만 가린다.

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
