#!/usr/bin/env python3
"""tg_review.py — 독립 리뷰어(agy --agent reviewer) 실행 래퍼.

사용법:
  tg_review.py <git 저장소 절대경로> "완료 기준"
      [--base REF | --all] [--path 상대경로]...
      [--model gemini-4-carbon-high] [--timeout 900]

종료 코드:
  0: 성공 (stdout에 리뷰 본문만, stderr에 모델·걸린 시간·뺀 파일)
  2: 인자·저장소·실행 파일 오류
  3: 변경(또는 추적 파일) 없음
  4: 리뷰 실패·표지 없음·판정 없음·status != SUCCESS·출력 중 끊김
  5: 크기 상한 초과 (자르지 않고 --path 안내)
  124: 시간 초과
  143: SIGTERM 중단 (SIGINT 130, SIGHUP 129)
"""
from __future__ import annotations

import argparse
import atexit
import fnmatch
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

# 상수 (PLAN 3절 및 메인의 확정)
# agy는 큰 입력의 뒤를 알리지 않고 잘라낸다(폴드5 agy 1.6.4 실측 2026-12-30: 285KB 중 94KB 잘림, 약 191KB까지 들어감).
MAX_BYTES = 180_000
DEFAULT_MODEL = "gemini-4-carbon-high"
DEFAULT_TIMEOUT_SEC = 900.0
TIMEOUT_GRACE_SEC = 10.0
TERM_GRACE_SEC = 3.0  # 브리지의 유예(5초)보다 짧아야 브리지가 이쪽을 KILL하기 전에 agy를 정리한다
HEARTBEAT_INTERVAL_SEC = 2.0
STALE_STATE_AGE_SEC = 86_400.0
MAX_ERROR_CHARS = 120

EXIT_OK = 0
EXIT_ARGS = 2
EXIT_NO_CHANGES = 3
EXIT_REVIEW_FAIL = 4
EXIT_TOO_LARGE = 5
EXIT_TIMEOUT = 124
EXIT_SIGTERM = 143

BINARY_SNIFF_BYTES = 8192
GIT_DIFF_BATCH = 80
STDOUT_DRAIN_AFTER_EXIT_SEC = 1.0
PIPE_JOIN_AFTER_KILL_SEC = 1.0

_TOKEN_RE = re.compile(r"[0-9]{7,}(?::|%3[Aa])[A-Za-z0-9_-]{20,}")
_VERDICT_RE = re.compile(
    r"^\[reviewer\]\s*판정\s*:\s*(?:\*\*)?(결함\s*있음|결함\s*없음)(?:\*\*)?"
    # 형식 예시(「결함 있음 | 결함 없음」)를 그대로 옮긴 줄은 판정으로 보지 않는다.
    r"(?!.*(?:\||결함\s*있음|결함\s*없음))"
)
_HEADING_DEFECTS_RE = re.compile(r"^##\s*결함\s*$")
_HEADING_ANY_RE = re.compile(r"^##\s+")
_REQUIRED_HEADINGS = ("## 결함", "## 완료 기준 대조")
_NUMBERED_ITEM_RE = re.compile(r"^\d+\.\s+")
_NONE_LINE_RE = re.compile(r"^(?:[-*]\s*)?(?:\*\*)?없음(?:\*\*)?(?:\.|입니다|다)?$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def _env_float(name: str, default: float, *, allow_zero: bool = False) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    if allow_zero:
        return val if val >= 0 else default
    return val if val > 0 else default


def redact_tokens(text: str) -> str:
    return _TOKEN_RE.sub("<TG_BOT_TOKEN>", text)


def _clean_error(msg: str) -> str:
    single = re.sub(r"\s+", " ", redact_tokens(str(msg))).strip()
    if len(single) > MAX_ERROR_CHARS:
        return single[: MAX_ERROR_CHARS - 1] + "…"
    return single


def _model_label(model: str) -> str:
    low = model.lower()
    if "carbon" in low:
        return "카본"
    if "opus" in low:
        return "오푸스"
    if "argon" in low:
        return "아르곤"
    if "neon" in low:
        return "네온"
    if "helium" in low:
        return "헬륨"
    if "deepseek" in low:
        return "DeepSeek"
    if "minimax" in low:
        return "MiniMax"
    if "glm" in low:
        return "GLM"
    return model


def _format_print_timeout(timeout_sec: float) -> str:
    if float(timeout_sec).is_integer():
        return f"{int(timeout_sec)}s"
    return f"{timeout_sec:g}s"


def _read_proc_stat(pid: int) -> tuple[int, int] | None:
    """/proc/<pid>/stat에서 (ppid, starttime)을 읽는다."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
    except OSError:
        return None
    rparen = data.rfind(")")
    if rparen < 0:
        return None
    fields = data[rparen + 2 :].split()
    # fields[0] = 3번째 필드(state), fields[1] = 4번째(ppid), fields[19] = 22번째(starttime)
    if len(fields) <= 19:
        return None
    try:
        ppid = int(fields[1])
        start = int(fields[19])
    except ValueError:
        return None
    return ppid, start


def _collect_ancestors(self_pid: int) -> tuple[int, list[list[int]]]:
    info = _read_proc_stat(self_pid)
    if info is None:
        return 0, []
    ppid, self_start = info
    ancestors: list[list[int]] = []
    seen: set[int] = {self_pid}
    cur = ppid
    while cur > 0 and cur not in seen:
        seen.add(cur)
        pinfo = _read_proc_stat(cur)
        if pinfo is None:
            break
        next_ppid, pstart = pinfo
        ancestors.append([cur, pstart])
        if cur == 1:
            break
        cur = next_ppid
    return self_start, ancestors


def _state_dir() -> str:
    custom = os.environ.get("TG_REVIEW_STATE_DIR", "").strip()
    if custom:
        return custom
    return os.path.join(os.path.expanduser("~"), ".local", "state", "tg_review")


class StateWriter:
    """~/.local/state/tg_review/<run_id>.json 원자적 기록 및 heartbeat 관리."""

    def __init__(self, model: str, heartbeat_interval: float = HEARTBEAT_INTERVAL_SEC) -> None:
        self.dir = _state_dir()
        try:
            os.makedirs(self.dir, mode=0o700, exist_ok=True)
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self._cleanup_stale()

        self.pid = os.getpid()
        self.pid_start, self.ancestors = _collect_ancestors(self.pid)
        self.run_id = f"{self.pid}-{self.pid_start}"
        self.path = os.path.join(self.dir, f"{self.run_id}.json")
        now = time.time()
        self._lock = threading.Lock()
        self._finished = False
        self._stop_event = threading.Event()
        self._hb_interval = max(0.05, heartbeat_interval)
        self._hb_thread: threading.Thread | None = None
        self._data: dict[str, Any] = {
            "v": 1,
            "run_id": self.run_id,
            "pid": self.pid,
            "pid_start": self.pid_start,
            "ancestors": self.ancestors,
            "child": None,  # [agy pid, 시작 시각] — 이 명령이 KILL되면 브리지가 이것으로 정리한다
            "state": "reviewing",
            "label": _model_label(model),
            "model": model,
            "started_at": now,
            "heartbeat": now,
            "finished_at": None,
            "verdict": None,
            "defects": None,
            "error": None,
        }
        self._write_locked()

    def _cleanup_stale(self) -> None:
        now = time.time()
        try:
            entries = list(os.scandir(self.dir))
        except OSError:
            return
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat(follow_symlinks=False)
                if now - st.st_mtime > STALE_STATE_AGE_SEC:
                    os.unlink(entry.path)
            except OSError:
                continue

    def _write_locked(self) -> None:
        payload = json.dumps(self._data, ensure_ascii=False, indent=2) + "\n"
        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{self.run_id}.", suffix=".tmp", dir=self.dir
            )
            fd_owned = True
            try:
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
                f = os.fdopen(fd, "w", encoding="utf-8")
                fd_owned = False
                with f:
                    f.write(payload)
                    f.flush()
            except Exception:
                if fd_owned:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                raise
            os.replace(tmp_path, self.path)
            tmp_path = ""
        except OSError:
            pass
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def set_child(self, pid: int) -> None:
        stat = _read_proc_stat(pid)
        if stat is None:
            return
        with self._lock:
            self._data["child"] = [pid, stat[1]]
            self._write_locked()

    def start_heartbeat(self) -> None:
        def _loop() -> None:
            while not self._stop_event.wait(self._hb_interval):
                with self._lock:
                    if self._finished:
                        return
                    self._data["heartbeat"] = time.time()
                    self._write_locked()

        t = threading.Thread(target=_loop, name="tg-review-heartbeat", daemon=True)
        self._hb_thread = t
        t.start()

    def update(
        self,
        *,
        state: str | None = None,
        verdict: str | None = None,
        defects: int | None = None,
    ) -> None:
        with self._lock:
            if self._finished:
                return
            changed = False
            if state is not None and self._data["state"] != state:
                self._data["state"] = state
                changed = True
            if verdict is not None and self._data["verdict"] != verdict:
                self._data["verdict"] = verdict
                changed = True
            if defects is not None and self._data["defects"] != defects:
                self._data["defects"] = defects
                changed = True
            if changed:
                self._data["heartbeat"] = time.time()
                self._write_locked()

    def finish(
        self,
        *,
        state: str,
        verdict: str | None = None,
        defects: int | None = None,
        error: str | None = None,
    ) -> None:
        self._stop_event.set()
        with self._lock:
            if self._finished:
                return
            self._finished = True
            now = time.time()
            self._data["state"] = state
            self._data["heartbeat"] = now
            self._data["finished_at"] = now
            self._data["verdict"] = verdict
            self._data["defects"] = defects
            self._data["error"] = _clean_error(error) if error is not None else None
            self._write_locked()
        if self._hb_thread is not None:
            self._hb_thread.join(timeout=0.5)


_SECRET_PATTERNS = (
    "env", ".env*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
    ".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials.json", "auth.json",
)


def _is_secret_name(rel_path: str) -> bool:
    base = os.path.basename(rel_path.rstrip("/"))
    low = base.lower()
    if low == ".env.example":
        return False
    if any(fnmatch.fnmatch(low, pat) for pat in _SECRET_PATTERNS):
        return True
    # `.env.d/x`처럼 비밀 폴더 안의 파일
    return any(fnmatch.fnmatch(part.lower(), ".env*") for part in rel_path.split("/")[:-1])


def _has_symlink_component(repo: str, rel_path: str) -> bool:
    parts = [p for p in rel_path.split("/") if p and p != "."]
    cur = repo
    for part in parts:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return True
    return False


def _is_binary_file(abs_path: str) -> bool:
    try:
        with open(abs_path, "rb") as f:
            chunk = f.read(BINARY_SNIFF_BYTES)
    except OSError:
        return False
    return b"\x00" in chunk


def _run_git(
    repo: str, args: list[str], *, check_rc: tuple[int, ...] = (0,)
) -> subprocess.CompletedProcess[bytes]:
    cmd = ["git", "-c", "core.quotepath=false", *args]
    res = subprocess.run(
        cmd,
        cwd=repo,
        # `app/[id]/page.tsx` 같은 이름을 글로브로 읽어 빠뜨리거나 뺀 파일을 다시 넣지 않게 한다.
        env={**os.environ, "GIT_LITERAL_PATHSPECS": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if res.returncode not in check_rc:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args[:3])} 실패 (exit {res.returncode}): {err}")
    return res


def _normalize_rel_path(p: str) -> str:
    if not p or os.path.isabs(p):
        raise ValueError(f"--path는 저장소 기준 상대경로여야 합니다: {p!r}")
    norm = os.path.normpath(p).replace("\\", "/")
    if norm == ".." or norm.startswith("../"):
        raise ValueError(f"--path가 저장소 밖을 가리킵니다: {p!r}")
    return norm


def _add_excluded(
    excluded: list[tuple[str, str]], seen: set[str], path: str, reason: str
) -> None:
    if path not in seen:
        seen.add(path)
        excluded.append((path, reason))


def _parse_diff_raw_z(data: bytes) -> list[tuple[str, str, str, str, str | None]]:
    """git diff --raw -z -M 출력 파싱 -> [(old_mode, new_mode, status, path1, path2)]."""
    tokens = data.split(b"\x00")
    entries: list[tuple[str, str, str, str, str | None]] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        meta = tok.decode("utf-8", errors="replace")
        if not meta.startswith(":"):
            i += 1
            continue
        parts = meta[1:].split()
        if len(parts) < 5 or i + 1 >= n:
            i += 1
            continue
        old_mode, new_mode, _old_sha, _new_sha, status = parts[:5]
        path1 = tokens[i + 1].decode("utf-8", errors="replace")
        i += 2
        path2: str | None = None
        if status[:1] in ("R", "C") and i < n:
            path2 = tokens[i].decode("utf-8", errors="replace")
            i += 1
        entries.append((old_mode, new_mode, status, path1, path2))
    return entries


def _parse_numstat_binary_z(data: bytes) -> set[str]:
    """git diff --numstat -z -M 출력에서 바이너리 파일 경로 집합을 돌려준다."""
    tokens = data.split(b"\x00")
    binaries: set[str] = set()
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        text = tok.decode("utf-8", errors="replace")
        parts = text.split("\t", 2)
        if len(parts) < 3:
            i += 1
            continue
        added, deleted, rest = parts
        is_bin = added == "-" and deleted == "-"
        if rest == "":
            # rename/copy: next two NUL-separated tokens are old and new paths
            if i + 2 < n:
                old_p = tokens[i + 1].decode("utf-8", errors="replace")
                new_p = tokens[i + 2].decode("utf-8", errors="replace")
                if is_bin:
                    binaries.add(old_p)
                    binaries.add(new_p)
                i += 3
            else:
                i += 1
        else:
            if is_bin:
                binaries.add(rest)
            i += 1
    return binaries


def _check_paths_exist(repo: str, paths: list[str], base: str | None) -> None:
    """틀린 --path를 조용히 넘기지 않는다(나머지만 검토하고 성공으로 끝나게 된다)."""
    for p in paths:
        if os.path.lexists(os.path.join(repo, p)) or _run_git(repo, ["ls-files", "--", p]).stdout:
            continue
        if base and _run_git(repo, ["diff", "--name-only", "--relative", base, "--", p]).stdout:
            continue
        raise ValueError(f"--path에 맞는 파일이 없습니다: {p}")


def _collect_all_mode(
    repo: str, paths: list[str]
) -> tuple[str, list[tuple[str, str]], bool]:
    """--all: 추적 파일 전체(줄번호 포함 전문)를 모은다. 반환: (본문, 제외 목록, 대상 존재 여부)."""
    _check_paths_exist(repo, paths, None)
    ls_args = ["ls-files", "-s", "-z"]
    if paths:
        ls_args.extend(["--", *paths])
    res = _run_git(repo, ls_args)

    excluded: list[tuple[str, str]] = []
    excl_seen: set[str] = set()
    blocks: list[str] = []
    seen_files: set[str] = set()

    for entry in res.stdout.split(b"\x00"):
        if not entry:
            continue
        if b"\t" not in entry:
            continue
        meta_b, path_b = entry.split(b"\t", 1)
        meta = meta_b.decode("utf-8", errors="replace").split()
        mode = meta[0] if meta else ""
        rel = path_b.decode("utf-8", errors="replace")
        if rel in seen_files:
            continue
        seen_files.add(rel)

        if mode == "120000" or _has_symlink_component(repo, rel):
            _add_excluded(excluded, excl_seen, rel, "심볼릭 링크")
            continue
        if mode == "160000":
            _add_excluded(excluded, excl_seen, rel, "서브모듈")
            continue
        if _is_secret_name(rel):
            _add_excluded(excluded, excl_seen, rel, "비밀 파일")
            continue

        abs_path = os.path.join(repo, rel)
        if not os.path.lexists(abs_path):
            _add_excluded(excluded, excl_seen, rel, "작업 트리에 없음")
            continue
        if os.path.islink(abs_path):
            _add_excluded(excluded, excl_seen, rel, "심볼릭 링크")
            continue
        if os.path.isdir(abs_path):
            _add_excluded(excluded, excl_seen, rel, "디렉토리")
            continue
        if _is_binary_file(abs_path):
            _add_excluded(excluded, excl_seen, rel, "바이너리")
            continue

        try:
            with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                raw_text = f.read()
        except OSError as e:
            _add_excluded(excluded, excl_seen, rel, f"읽기 실패: {e.strerror or e}")
            continue

        lines = raw_text.splitlines()
        numbered = [f"{idx}: {line}" for idx, line in enumerate(lines, 1)]
        body_part = "\n".join(numbered)
        if raw_text == "":
            blocks.append(f"=== 파일: {rel} (빈 파일) ===")
        else:
            blocks.append(f"=== 파일: {rel} ===\n{body_part}")

    content = "\n\n".join(blocks)
    return content, excluded, bool(blocks)


def _has_head_commit(repo: str) -> bool:
    res = _run_git(repo, ["rev-parse", "--verify", "-q", "HEAD^{commit}"], check_rc=(0, 1))
    return res.returncode == 0


def _empty_tree_hash(repo: str) -> str:
    res = _run_git(repo, ["hash-object", "-t", "tree", "/dev/null"])
    return res.stdout.decode("utf-8", errors="replace").strip()


def _collect_diff_mode(
    repo: str, base: str | None, paths: list[str]
) -> tuple[str, list[tuple[str, str]], bool, str]:
    """diff 모드(기본 HEAD 또는 --base REF, 커밋 없는 저장소 포함).

    반환: (diff 본문, 제외 목록, 변경 존재 여부, 기준 설명)
    """
    if base is not None:
        res = _run_git(
            repo, ["rev-parse", "--verify", "-q", f"{base}^{{commit}}"], check_rc=(0, 1)
        )
        if res.returncode != 0:
            raise ValueError(f"기준 커밋을 찾을 수 없습니다: {base}")
        diff_target = base
        base_desc = f"기준 {base}"
    elif _has_head_commit(repo):
        diff_target = "HEAD"
        base_desc = "기준 HEAD"
    else:
        diff_target = _empty_tree_hash(repo)
        base_desc = "초기 상태 — 커밋 없음"

    excluded: list[tuple[str, str]] = []
    excl_seen: set[str] = set()
    diff_chunks: list[str] = []

    raw_args = ["diff", diff_target, "--raw", "-z", "-M", "--relative", "--no-ext-diff", "--no-textconv"]
    num_args = ["diff", diff_target, "--numstat", "-z", "-M", "--relative", "--no-ext-diff", "--no-textconv"]
    _check_paths_exist(repo, paths, diff_target)
    if paths:
        raw_args.extend(["--", *paths])
        num_args.extend(["--", *paths])

    raw_res = _run_git(repo, raw_args)
    num_res = _run_git(repo, num_args)
    raw_entries = _parse_diff_raw_z(raw_res.stdout)
    binary_paths = _parse_numstat_binary_z(num_res.stdout)

    allowed_tracked: list[str] = []
    allowed_seen: set[str] = set()

    for old_mode, new_mode, status, path1, path2 in raw_entries:
        pair = [path1] + ([path2] if path2 is not None else [])
        display = path2 if path2 is not None else path1

        if old_mode == "120000" or new_mode == "120000" or any(
            _has_symlink_component(repo, p) for p in pair
        ):
            _add_excluded(excluded, excl_seen, display, "심볼릭 링크")
            continue
        if old_mode == "160000" or new_mode == "160000":
            _add_excluded(excluded, excl_seen, display, "서브모듈")
            continue
        if any(_is_secret_name(p) for p in pair):
            _add_excluded(excluded, excl_seen, display, "비밀 파일")
            continue
        if any(p in binary_paths for p in pair):
            _add_excluded(excluded, excl_seen, display, "바이너리")
            continue
        # 작업 트리에 남아 있는 파일이 바이너리로 판별되는 경우도 방지
        if status[:1] != "D":
            abs_p = os.path.join(repo, display)
            if os.path.isfile(abs_p) and not os.path.islink(abs_p) and _is_binary_file(abs_p):
                _add_excluded(excluded, excl_seen, display, "바이너리")
                continue

        for p in pair:
            if p not in allowed_seen:
                allowed_seen.add(p)
                allowed_tracked.append(p)

    # 경로는 폴더로도 맞는다 — 파일 `config`가 폴더 `config/`로 바뀌었으면 뺀 `config/.env`까지 딸려 온다.
    blocked = {name for name, _reason in excluded} | {p for e in raw_entries for p in (e[3], e[4]) if p and p not in allowed_seen}
    for p in list(allowed_tracked):
        if any(name.startswith(p + "/") for name in blocked):
            allowed_tracked.remove(p)
            _add_excluded(excluded, excl_seen, p, "뺀 파일이 든 폴더와 이름이 같음")

    for i in range(0, len(allowed_tracked), GIT_DIFF_BATCH):
        batch = allowed_tracked[i : i + GIT_DIFF_BATCH]
        d_res = _run_git(
            repo,
            [
                "diff",
                diff_target,
                "--no-ext-diff",
                "--no-textconv",
                "--color=never",
                "-M",
                "--relative",
                "--",
                *batch,
            ],
        )
        chunk = d_res.stdout.decode("utf-8", errors="replace")
        if chunk.strip():
            diff_chunks.append(chunk if chunk.endswith("\n") else chunk + "\n")

    # 미추적 파일 (인덱스를 건드리지 않음)
    untracked_args = ["ls-files", "--others", "--exclude-standard", "-z"]
    if paths:
        untracked_args.extend(["--", *paths])
    u_res = _run_git(repo, untracked_args)
    for raw_p in u_res.stdout.split(b"\x00"):
        if not raw_p:
            continue
        rel = raw_p.decode("utf-8", errors="replace")
        abs_p = os.path.join(repo, rel)
        if _has_symlink_component(repo, rel) or os.path.islink(abs_p):
            _add_excluded(excluded, excl_seen, rel, "심볼릭 링크")
            continue
        if _is_secret_name(rel):
            _add_excluded(excluded, excl_seen, rel, "비밀 파일")
            continue
        if os.path.isdir(abs_p):
            _add_excluded(excluded, excl_seen, rel, "디렉토리")
            continue
        if not os.path.isfile(abs_p):
            _add_excluded(excluded, excl_seen, rel, "일반 파일 아님")
            continue
        if _is_binary_file(abs_p):
            _add_excluded(excluded, excl_seen, rel, "바이너리")
            continue

        target_arg = rel if not rel.startswith("-") else f"./{rel}"
        d_res = _run_git(
            repo,
            [
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--color=never",
                "--no-index",
                "--",
                "/dev/null",
                target_arg,
            ],
            check_rc=(0, 1),
        )
        chunk = d_res.stdout.decode("utf-8", errors="replace")
        if chunk.strip():
            diff_chunks.append(chunk if chunk.endswith("\n") else chunk + "\n")

    content = "".join(diff_chunks)
    return content, excluded, bool(content.strip()), base_desc


def _build_prompt(
    *,
    criteria: str,
    content: str,
    excluded: list[tuple[str, str]],
    all_mode: bool,
    base_desc: str,
    paths: list[str],
) -> str:
    parts: list[str] = [f"완료 기준:\n{criteria.strip()}"]
    if excluded:
        excl_lines = [f"- {p} ({r})" for p, r in excluded]
        parts.append(
            f"제외한 파일 ({len(excluded)}개 — 보안·심볼릭 링크·바이너리 사유로 검토 대상에서 뺐습니다):\n"
            + "\n".join(excl_lines)
        )
    scope_note = f", 범위: {', '.join(paths)}" if paths else ""
    if all_mode:
        header = f"아래는 추적 파일 전체 전문이다(줄 번호 포함{scope_note}). 이것만 보고 검토하라."
    else:
        header = f"아래는 변경 diff 전문이다({base_desc}, 미추적 파일 포함{scope_note}). 이것만 보고 검토하라."
    parts.append(f"{header}\n\n{content}")
    return redact_tokens("\n\n".join(parts))


def _missing_interpreter(script: str) -> list[str]:
    """셔뱅의 해석기가 그 경로에 없으면 PATH에서 찾아 앞에 붙일 명령을 준다.

    Termux에는 /usr/bin/env가 없고 termux-exec(LD_PRELOAD)가 경로를 바꿔 준다. agy가 띄운 셸에는
    그 설정이 없어 `#!/usr/bin/env node`인 agy를 곧바로 실행하면 ENOENT가 난다(실측).
    """
    try:
        with open(script, "rb") as f:
            first = f.readline(256)
    except OSError:
        return []
    if not first.startswith(b"#!"):
        return []
    parts = first[2:].decode("utf-8", errors="replace").split()
    if not parts or os.path.exists(parts[0]):
        return []
    if os.path.basename(parts[0]) == "env":
        parts = [a for a in parts[1:] if not a.startswith("-") and "=" not in a]
    interpreter = shutil.which(os.path.basename(parts[0])) if parts else None
    return [interpreter, *parts[1:]] if interpreter else []


def _resolve_agy_cmd() -> list[str]:
    custom = os.environ.get("TG_REVIEW_AGY", "").strip()
    if custom:
        try:
            parts = shlex.split(custom)
        except ValueError as e:
            raise ValueError(f"TG_REVIEW_AGY 구문 오류: {e}") from e
        if not parts:
            raise ValueError("TG_REVIEW_AGY가 비어 있습니다")
        exe = parts[0]
        if os.sep in exe:
            if not (os.path.isfile(exe) and os.access(exe, os.X_OK)):
                raise ValueError(f"TG_REVIEW_AGY 실행 파일을 찾을 수 없습니다: {exe}")
        elif shutil.which(exe) is None:
            raise ValueError(f"TG_REVIEW_AGY 명령을 찾을 수 없습니다: {exe}")
        return parts

    found = shutil.which("agy")
    if not found:
        raise ValueError("PATH에서 agy 실행 파일을 찾을 수 없습니다")
    return [*_missing_interpreter(found), found]


def _extract_result_text(result_dict: dict[str, Any]) -> str:
    for key in ("result", "response", "text", "output", "message", "content"):
        val = result_dict.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, dict):
            for inner in ("text", "content", "message"):
                iv = val.get(inner)
                if isinstance(iv, str) and iv.strip():
                    return iv
    return ""


def _parse_verdict(text: str) -> tuple[bool, str | None]:
    """(첫 줄이 [reviewer] 표지로 시작하는지, 판정 문자열 또는 None) 반환."""
    first_line = next((ln for ln in text.splitlines() if ln.strip()), "")
    if not first_line.startswith("[reviewer]"):
        return False, None
    m = _VERDICT_RE.match(first_line.strip())
    if not m:
        return True, None
    verdict = re.sub(r"\s+", " ", m.group(1)).strip()
    return True, verdict


def _count_defects(text: str, verdict: str | None) -> int | None:
    lines = text.splitlines()
    in_section = False
    in_fence = False
    fence_char = ""
    fence_len = 0
    numbered = 0
    saw_none = False
    other_lines = 0

    for line in lines:
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
            if in_section:
                other_lines += 1
            continue

        if not in_fence:
            if not in_section:
                if _HEADING_DEFECTS_RE.match(line.strip()):
                    in_section = True
                continue
            if _HEADING_ANY_RE.match(line.strip()):
                break

        if not in_section or in_fence:
            continue

        stripped = line.strip()
        if not stripped:
            continue
        if _NUMBERED_ITEM_RE.match(line):
            numbered += 1
        elif _NONE_LINE_RE.match(stripped):
            saw_none = True
        else:
            other_lines += 1

    if numbered > 0:
        return numbered
    if in_section and saw_none and verdict == "결함 없음":
        return 0
    return None


def _pg_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return False


def _kill_process_group(
    proc: subprocess.Popen[bytes], term_grace: float
) -> None:
    """새 세션으로 띄운 자식의 프로세스 그룹을 TERM -> KILL로 정리한다."""
    pgid = proc.pid
    # 부모가 먼저 죽었어도 손자가 pgid에 남아 있을 수 있으므로 getpgid로 막지 않는다.
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass

    deadline = time.monotonic() + max(0.0, term_grace)
    while time.monotonic() < deadline:
        proc.poll()
        if not _pg_alive(pgid):
            break
        time.sleep(0.05)

    if _pg_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass

    kill_deadline = time.monotonic() + 1.0
    while time.monotonic() < kill_deadline:
        proc.poll()
        if not _pg_alive(pgid):
            break
        time.sleep(0.05)


def _print_excluded_stderr(excluded: list[tuple[str, str]]) -> None:
    if not excluded:
        print("[tg-review] 뺀 파일: 없음", file=sys.stderr)
        return
    print(f"[tg-review] 뺀 파일 ({len(excluded)}개):", file=sys.stderr)
    for path, reason in excluded:
        print(f"- {path} ({reason})", file=sys.stderr)


def _emit_partial_stderr(partial: str) -> None:
    cleaned = redact_tokens(partial).strip()
    if cleaned:
        print("[tg-review] 미완 리뷰:", file=sys.stderr)
        print(cleaned, file=sys.stderr)


class _StreamCollector:
    def __init__(self, state_writer: StateWriter) -> None:
        self.lock = threading.Lock()
        self.state_writer = state_writer
        self.delta_chunks: list[str] = []
        self.result_dict: dict[str, Any] | None = None
        self.seen_result = False
        self.bad_json = 0
        self.bad_result_event = False
        self.raw_non_json: list[str] = []
        self.writing_started = False
        self.early_verdict: str | None = None

    def feed_line(self, raw_line: bytes) -> None:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            return
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            with self.lock:
                self.bad_json += 1
                if len(self.raw_non_json) < 20:
                    self.raw_non_json.append(line)
            return
        if not isinstance(ev, dict):
            with self.lock:
                self.bad_json += 1
            return

        kind = ev.get("event")
        if kind == "step_update":
            su = ev.get("step_update")
            if isinstance(su, dict) and su.get("step_type") == "agent_response":
                td = su.get("text_delta")
                if isinstance(td, str) and td:
                    new_state: str | None = None
                    new_verdict: str | None = None
                    with self.lock:
                        self.delta_chunks.append(td)
                        if not self.writing_started:
                            self.writing_started = True
                            new_state = "writing"
                        if self.early_verdict is None:
                            joined = "".join(self.delta_chunks)
                            has_marker, parsed_verdict = _parse_verdict(joined)
                            if has_marker and parsed_verdict is not None:
                                self.early_verdict = parsed_verdict
                                new_verdict = parsed_verdict
                    if new_state is not None or new_verdict is not None:
                        self.state_writer.update(state=new_state, verdict=new_verdict)
        elif kind == "result":
            res = ev.get("result")
            if isinstance(res, dict):
                with self.lock:
                    self.result_dict = res
                    self.seen_result = True
            else:
                with self.lock:
                    self.bad_result_event = True

    def snapshot(self) -> tuple[str, dict[str, Any] | None, bool, int, bool]:
        with self.lock:
            return (
                "".join(self.delta_chunks),
                self.result_dict,
                self.seen_result,
                self.bad_json,
                self.bad_result_event,
            )


class _SignalBox:
    def __init__(self) -> None:
        self.signum: int | None = None

    def handler(self, signum: int, _frame: Any) -> None:
        # 핸들러는 정수 대입만 수행한다 (락·print·Event.set 금지).
        if self.signum is None:
            self.signum = signum


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg_review.py",
        description="독립 리뷰어(agy --agent reviewer) 실행 래퍼",
    )
    parser.add_argument("repo", help="git 저장소 절대경로")
    parser.add_argument("criteria", help="완료 기준")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--base", dest="base", default=None, help="비교 기준 REF (기본 HEAD)")
    mode.add_argument("--all", dest="all_mode", action="store_true", help="추적 파일 전체 전문")
    parser.add_argument(
        "--path", dest="paths", action="append", default=[], help="범위를 좁힐 상대경로 (반복 가능)"
    )
    parser.add_argument(
        "--model", dest="model", default=DEFAULT_MODEL, help=f"모델명 (기본 {DEFAULT_MODEL})"
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        default=str(int(DEFAULT_TIMEOUT_SEC)),
        help=f"제한 시간(초, 기본 {int(DEFAULT_TIMEOUT_SEC)})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    ctx: dict[str, Any] = {"handlers": {}, "writer": None}
    try:
        return _run(argv, ctx)
    finally:
        writer = ctx["writer"]
        if writer is not None:
            # 이미 확정됐으면 아무 일도 하지 않는다 — 예외로 빠져나온 경우에만 「실패」로 남는다.
            writer.finish(state="failed", error="예기치 못한 오류로 중단됨")
        for sig, prev in ctx["handlers"].items():
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass


def _run(argv: list[str] | None, ctx: dict[str, Any]) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else EXIT_ARGS

    repo = args.repo
    if not repo or not os.path.isabs(repo) or not os.path.isdir(repo):
        print(
            f"[tg-review] 첫 인자는 존재하는 절대경로 디렉토리여야 합니다: {repo}",
            file=sys.stderr,
        )
        return EXIT_ARGS

    criteria = args.criteria
    if not isinstance(criteria, str) or not criteria.strip():
        print("[tg-review] 완료 기준이 비어 있습니다.", file=sys.stderr)
        return EXIT_ARGS

    model = args.model.strip() if isinstance(args.model, str) else ""
    if not model or model.startswith("-") or any(ch.isspace() for ch in model):
        print(f"[tg-review] 잘못된 모델명입니다: {args.model!r}", file=sys.stderr)
        return EXIT_ARGS

    try:
        timeout_sec = float(args.timeout)
    except (TypeError, ValueError):
        print(f"[tg-review] 잘못된 --timeout 값입니다: {args.timeout!r}", file=sys.stderr)
        return EXIT_ARGS
    if not math.isfinite(timeout_sec) or timeout_sec <= 0:
        print(f"[tg-review] --timeout은 양수여야 합니다: {args.timeout!r}", file=sys.stderr)
        return EXIT_ARGS

    try:
        paths = [_normalize_rel_path(p) for p in args.paths]
    except ValueError as e:
        print(f"[tg-review] {e}", file=sys.stderr)
        return EXIT_ARGS

    try:
        gt_res = _run_git(repo, ["rev-parse", "--is-inside-work-tree"], check_rc=(0, 128))
    except (OSError, RuntimeError) as e:
        print(f"[tg-review] git 확인 실패: {e}", file=sys.stderr)
        return EXIT_ARGS
    if gt_res.returncode != 0 or gt_res.stdout.strip() != b"true":
        print(f"[tg-review] git 저장소가 아닙니다: {repo}", file=sys.stderr)
        return EXIT_ARGS

    try:
        if args.all_mode:
            content, excluded, has_content = _collect_all_mode(repo, paths)
            base_desc = "추적 파일 전체"
        else:
            content, excluded, has_content, base_desc = _collect_diff_mode(
                repo, args.base, paths
            )
    except ValueError as e:
        print(f"[tg-review] {e}", file=sys.stderr)
        return EXIT_ARGS
    except (OSError, RuntimeError) as e:
        print(f"[tg-review] git 수집 실패: {e}", file=sys.stderr)
        return EXIT_ARGS

    if not has_content:
        _print_excluded_stderr(excluded)
        if excluded:
            print(
                "[tg-review] 검토할 변경이 없습니다(모든 대상이 제외되었습니다).",
                file=sys.stderr,
            )
        elif args.all_mode:
            print("[tg-review] 추적 파일이 없습니다.", file=sys.stderr)
        else:
            print(f"[tg-review] {base_desc} 대비 변경이 없습니다.", file=sys.stderr)
        return EXIT_NO_CHANGES

    prompt = _build_prompt(
        criteria=criteria,
        content=content,
        excluded=excluded,
        all_mode=args.all_mode,
        base_desc=base_desc,
        paths=paths,
    )
    prompt_bytes = len(prompt.encode("utf-8"))
    if prompt_bytes > MAX_BYTES:
        _print_excluded_stderr(excluded)
        print(
            f"[tg-review] 입력 크기({prompt_bytes:,}바이트)가 상한({MAX_BYTES:,}바이트)을 넘습니다. "
            "내용을 자르지 않고 중단합니다 — --path 옵션으로 범위를 좁혀 다시 실행하십시오.",
            file=sys.stderr,
        )
        return EXIT_TOO_LARGE

    try:
        agy_cmd = _resolve_agy_cmd()
    except ValueError as e:
        print(f"[tg-review] {e}", file=sys.stderr)
        return EXIT_ARGS

    timeout_grace = _env_float("TG_REVIEW_TIMEOUT_GRACE", TIMEOUT_GRACE_SEC, allow_zero=True)
    term_grace = _env_float("TG_REVIEW_TERM_GRACE", TERM_GRACE_SEC, allow_zero=True)
    hb_interval = _env_float("TG_REVIEW_HEARTBEAT_SEC", HEARTBEAT_INTERVAL_SEC)
    own_limit = timeout_sec + timeout_grace

    payload_bytes = (
        json.dumps(
            {"event": "user", "message": {"role": "user", "content": prompt}},
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")

    cmd = [
        *agy_cmd,
        "-p",
        "",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--agent",
        "reviewer",
        "--model",
        model,
        "--disable-slash-commands",
        "--print-timeout",
        _format_print_timeout(timeout_sec),
    ]

    state_writer = StateWriter(model=model, heartbeat_interval=hb_interval)
    ctx["writer"] = state_writer
    collector = _StreamCollector(state_writer)
    stderr_chunks: list[bytes] = []
    writer_error: list[str] = []
    stdout_done = threading.Event()
    stderr_done = threading.Event()
    sig_box = _SignalBox()
    prev_handlers: dict[int, Any] = ctx["handlers"]
    proc: subprocess.Popen[bytes] | None = None
    atexit_registered = False

    def _atexit_cleanup() -> None:
        if proc is not None:
            _kill_process_group(proc, term_grace=0.5)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            if sig == signal.SIGHUP and signal.getsignal(sig) == signal.SIG_IGN:
                continue  # nohup으로 띄웠으면 그대로 무시한다
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, sig_box.handler)
        except (OSError, ValueError):
            pass

    started = time.monotonic()
    timed_out = False
    interrupted_sig: int | None = None
    spawn_error: str | None = None

    try:
        state_writer.start_heartbeat()
        if sig_box.signum is not None:
            interrupted_sig = sig_box.signum
        else:
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    close_fds=True,
                )
                atexit.register(_atexit_cleanup)
                state_writer.set_child(proc.pid)
                atexit_registered = True
            except OSError as e:
                spawn_error = f"agy 실행 실패: {e}"
                proc = None

        if proc is not None:
            assert proc.stdin is not None
            assert proc.stdout is not None
            assert proc.stderr is not None

            def _writer() -> None:
                pipe = proc.stdin
                try:
                    mv = memoryview(payload_bytes)
                    offset = 0
                    total = len(mv)
                    while offset < total:
                        written = pipe.write(mv[offset : offset + 65536])
                        if written is None:
                            break
                        offset += written
                    pipe.flush()
                except (BrokenPipeError, OSError) as e:
                    writer_error.append(str(e))
                finally:
                    try:
                        pipe.close()
                    except OSError:
                        pass

            def _stdout_reader() -> None:
                pipe = proc.stdout
                try:
                    while True:
                        line = pipe.readline()
                        if not line:
                            break
                        collector.feed_line(line)
                except OSError:
                    pass
                finally:
                    try:
                        pipe.close()
                    except OSError:
                        pass
                    stdout_done.set()

            def _stderr_reader() -> None:
                pipe = proc.stderr
                try:
                    while True:
                        chunk = pipe.read(4096)
                        if not chunk:
                            break
                        stderr_chunks.append(chunk)
                except OSError:
                    pass
                finally:
                    try:
                        pipe.close()
                    except OSError:
                        pass
                    stderr_done.set()

            wt = threading.Thread(target=_writer, name="tg-review-stdin", daemon=True)
            ot = threading.Thread(target=_stdout_reader, name="tg-review-stdout", daemon=True)
            et = threading.Thread(target=_stderr_reader, name="tg-review-stderr", daemon=True)
            wt.start()
            ot.start()
            et.start()

            deadline = started + own_limit
            proc_exit_at: float | None = None

            while True:
                if sig_box.signum is not None:
                    interrupted_sig = sig_box.signum
                    break
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                    break
                if stdout_done.is_set() and proc.poll() is not None:
                    break
                if proc.poll() is not None:
                    if proc_exit_at is None:
                        proc_exit_at = now
                    elif now - proc_exit_at >= STDOUT_DRAIN_AFTER_EXIT_SEC:
                        # 손자가 stdout을 쥐고 있는 경우 프로세스 그룹을 정리해 탈출한다.
                        break
                stdout_done.wait(timeout=0.05)

            # 종료 경로 관계없이 프로세스 그룹에 남은 자식을 정리한다.
            _kill_process_group(proc, term_grace=term_grace)
            ot.join(timeout=PIPE_JOIN_AFTER_KILL_SEC)
            et.join(timeout=PIPE_JOIN_AFTER_KILL_SEC)
            wt.join(timeout=PIPE_JOIN_AFTER_KILL_SEC)
    finally:
        if atexit_registered:
            atexit.unregister(_atexit_cleanup)
        if proc is not None and proc.poll() is None:  # 예외로 빠져나온 경우
            _kill_process_group(proc, term_grace=0.5)

    elapsed = time.monotonic() - started
    delta_text, result_dict, seen_result, bad_json, bad_result_event = collector.snapshot()
    agy_stderr = redact_tokens(b"".join(stderr_chunks).decode("utf-8", errors="replace")).strip()

    if spawn_error is not None:
        state_writer.finish(state="failed", error=spawn_error)
        print(f"[tg-review] {spawn_error}", file=sys.stderr)
        print(f"[tg-review] 사용 모델: {model}", file=sys.stderr)
        print(f"[tg-review] 걸린 시간: {elapsed:.1f}초", file=sys.stderr)
        _print_excluded_stderr(excluded)
        return EXIT_REVIEW_FAIL

    if interrupted_sig is not None:
        reason = f"신호 {interrupted_sig}로 중단됨"
        exit_code = 128 + interrupted_sig
        state_writer.finish(state="failed", error=reason)
        print(f"[tg-review] {reason}", file=sys.stderr)
        print(f"[tg-review] 사용 모델: {model}", file=sys.stderr)
        print(f"[tg-review] 걸린 시간: {elapsed:.1f}초", file=sys.stderr)
        _print_excluded_stderr(excluded)
        _emit_partial_stderr(delta_text)
        return exit_code

    if timed_out:
        reason = f"시간 초과({timeout_sec:g}초 + 여유 {timeout_grace:g}초)"
        state_writer.finish(state="failed", error=reason)
        print(f"[tg-review] {reason}", file=sys.stderr)
        print(f"[tg-review] 사용 모델: {model}", file=sys.stderr)
        print(f"[tg-review] 걸린 시간: {elapsed:.1f}초", file=sys.stderr)
        _print_excluded_stderr(excluded)
        _emit_partial_stderr(delta_text)
        return EXIT_TIMEOUT

    assert proc is not None
    rc = proc.returncode if proc.returncode is not None else -1

    result_text = _extract_result_text(result_dict) if result_dict is not None else ""
    body = redact_tokens(result_text if result_text.strip() else delta_text).strip()

    fail_reason: str | None = None
    verdict: str | None = None
    defects: int | None = None

    # agy가 자기 --print-timeout에 먼저 걸리면 종료 코드 3과 DEADLINE_EXCEEDED를 낸다(폴드5 실측).
    status_text = str((result_dict or {}).get("status") or "")
    agy_timed_out = "DEADLINE_EXCEEDED" in status_text or (
        rc != 0 and "print timeout after" in agy_stderr
    )

    if agy_timed_out:
        fail_reason = f"시간 초과({timeout_sec:g}초)"
    elif rc != 0:
        fail_reason = f"agy 종료 코드 {rc}"
    elif bad_result_event:
        fail_reason = "result 이벤트 형식 오류"
    elif not seen_result or result_dict is None:
        if bad_json > 0:
            fail_reason = "출력 중 끊김(JSON 파싱 오류·결과 이벤트 없음)"
        else:
            fail_reason = "출력 중 끊김(결과 이벤트 없음)"
    else:
        status = result_dict.get("status")
        if status != "SUCCESS":
            fail_reason = f"result.status가 SUCCESS가 아님 ({status!r})"
        elif result_dict.get("error"):
            fail_reason = f"result.error: {result_dict.get('error')}"
        elif not body:
            fail_reason = "리뷰 본문이 비어 있음"
        elif writer_error:
            fail_reason = "검토 자료를 끝까지 보내지 못함"
        elif bad_json > 0 and not result_text.strip():
            fail_reason = "출력 일부가 깨짐(JSON 파싱 오류)"
        else:
            has_marker, parsed_verdict = _parse_verdict(body)
            if not has_marker:
                fail_reason = "첫 줄에 [reviewer] 표지 없음"
            elif parsed_verdict is None:
                fail_reason = "판정 줄 없음"
            else:
                verdict = parsed_verdict
                defects = _count_defects(body, verdict)
                missing = [h for h in _REQUIRED_HEADINGS if not re.search(rf"(?m)^{h}[ \t]*\n\s*(?!## )\S", body)]
                if missing:
                    fail_reason = f"답변이 중간에 끊김({', '.join(missing)} 절이 없거나 비어 있음)"
                elif verdict == "결함 없음" and defects:
                    fail_reason = "판정(결함 없음)과 결함 목록이 어긋남"

    if fail_reason is not None:
        state_writer.finish(
            state="failed",
            verdict=verdict,
            defects=defects,
            error=fail_reason,
        )
        print(f"[tg-review] 실패: {fail_reason}", file=sys.stderr)
        print(f"[tg-review] 사용 모델: {model}", file=sys.stderr)
        print(f"[tg-review] 걸린 시간: {elapsed:.1f}초", file=sys.stderr)
        _print_excluded_stderr(excluded)
        if agy_stderr:
            print(agy_stderr, file=sys.stderr)
        _emit_partial_stderr(body if body else delta_text)
        return EXIT_TIMEOUT if agy_timed_out else EXIT_REVIEW_FAIL

    print(f"[tg-review] 사용 모델: {model}", file=sys.stderr)
    print(f"[tg-review] 걸린 시간: {elapsed:.1f}초", file=sys.stderr)
    _print_excluded_stderr(excluded)
    try:
        sys.stdout.write(body + "\n")
        sys.stdout.flush()
    except OSError as e:
        state_writer.finish(state="failed", error=f"결과를 내보내지 못함: {e}")
        return EXIT_REVIEW_FAIL
    state_writer.finish(state="done", verdict=verdict, defects=defects, error=None)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())

# gemini-edited: 2026-12-30 | Gemini Helium (High) | 독립 리뷰 실행 명령 tg_review.py 신규 작성
# claude-edited: 2026-12-30 | 독립 검토에서 나온 결함 수정
# claude-verified: 2026-12-30 | 변경 구간 diff 전체 읽기, 단위 시험(n100·Termux) — 화면 표시는 별도 확인
