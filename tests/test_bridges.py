"""Unit tests for tg_agy_bridge and tg_pi_bridge (stdlib unittest, no network)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tg_agy_bridge"))
sys.path.insert(0, str(REPO_ROOT / "tg_pi_bridge"))

import tg_agy_bridge  # noqa: E402
import tg_pi_bridge  # noqa: E402

FAKE_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef"
USER_ID = 424242
CHAT_ID = 424242

BRIDGES = [
    ("agy", tg_agy_bridge),
    ("pi", tg_pi_bridge),
]


def _read_proc_start(pid: int) -> int:
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    rparen = raw.rfind(")")
    return int(raw[rparen + 2 :].split()[19])


def _pid_alive(pid: int) -> bool:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = raw.rfind(")")
        state = raw[rparen + 2 :].split()[0]
        return state != "Z"
    except OSError:
        return False


def _wait_until(pred: Any, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def _write_exe(path: Path, code: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + code, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _write_review_state(
    state_dir: Path,
    *,
    run_id: str,
    pid: int,
    pid_start: int,
    ancestors: list[list[int]],
    state: str,
    label: str = "카본",
    model: str = "gemini-carbon",
    started_at: float,
    heartbeat: float,
    finished_at: float | None = None,
    verdict: str | None = None,
    defects: int | None = None,
    error: str | None = None,
) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        "v": 1,
        "run_id": run_id,
        "pid": pid,
        "pid_start": pid_start,
        "ancestors": ancestors,
        "state": state,
        "label": label,
        "model": model,
        "started_at": started_at,
        "heartbeat": heartbeat,
        "finished_at": finished_at,
        "verdict": verdict,
        "defects": defects,
        "error": error,
    }
    target = state_dir / f"{run_id}.json"
    tmp = state_dir / f".{run_id}.json.tmp"
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)
    return target


class FakeTelegram:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sent_texts: list[tuple[int, str]] = []
        self.sent_markdowns: list[tuple[int, str]] = []
        self.edits: list[tuple[int, int, str, float]] = []
        self.typing_count = 0
        self._next_msg_id = 100
        self.edit_hook: Any = None
        self.send_text_hook: Any = None
        self.send_markdown_hook: Any = None
        self.download_hook: Any = None
        self.call_hook: Any = None

    def call(self, method: str, payload: dict[str, Any] | None = None, http_timeout: int = 45) -> dict[str, Any]:
        if self.call_hook is not None:
            return self.call_hook(method, payload, http_timeout)
        if method == "getMe":
            return {"ok": True, "result": {"username": "fake_bot"}}
        if method == "setMyCommands":
            return {"ok": True, "result": True}
        if method == "getUpdates":
            time.sleep(0.05)
            return {"ok": True, "result": []}
        return {"ok": True, "result": {}}

    def send_text(self, chat_id: int, text: str) -> int:
        if self.send_text_hook is not None:
            self.send_text_hook(chat_id, text)
        with self.lock:
            self._next_msg_id += 1
            mid = self._next_msg_id
            self.sent_texts.append((chat_id, text))
            return mid

    def send_markdown(self, chat_id: int, text: str) -> int:
        if self.send_markdown_hook is not None:
            self.send_markdown_hook(chat_id, text)
        with self.lock:
            self._next_msg_id += 1
            mid = self._next_msg_id
            self.sent_markdowns.append((chat_id, text))
            return mid

    def edit_text(self, chat_id: int, message_id: int, text: str) -> Any:
        res = None
        if self.edit_hook is not None:
            res = self.edit_hook(chat_id, message_id, text)
        with self.lock:
            self.edits.append((chat_id, message_id, text, time.monotonic()))
        return res

    def send_typing(self, chat_id: int) -> None:
        with self.lock:
            self.typing_count += 1

    def download_file(self, *args: Any, **kwargs: Any) -> tuple[Path, int]:
        if self.download_hook is not None:
            return self.download_hook(*args, **kwargs)
        dest_dir: Path = kwargs["dest_dir"]
        dest_dir.mkdir(parents=True, exist_ok=True)
        p = dest_dir / f"{kwargs['prefix']}_{kwargs['preferred_name']}"
        p.write_bytes(b"hello")
        return p, 5


def _make_cfg(kind: str, tmp: Path, cli_script: Path, review_dir: Path, timeout_sec: int = 30) -> dict[str, Any]:
    state_path = tmp / f"{kind}_state.json"
    if kind == "agy":
        return {
            "token": FAKE_TOKEN,
            "allowed_ids": {USER_ID},
            "node_bin": sys.executable,
            "agy_bin": str(cli_script),
            "workdir": str(tmp),
            "model": "",
            "effort": "",
            "mode": "plan",
            "timeout_sec": timeout_sec,
            "skip_permissions": False,
            "state_path": state_path,
            "review_state_dir": review_dir,
        }
    return {
        "token": FAKE_TOKEN,
        "allowed_ids": {USER_ID},
        "pi_bin": str(cli_script),
        "workdir": str(tmp),
        "model": "",
        "thinking": "",
        "timeout_sec": timeout_sec,
        "state_path": state_path,
        "review_state_dir": review_dir,
    }


def _make_bridge(kind: str, mod: Any, tmp: Path, cli_script: Path, review_dir: Path, timeout_sec: int = 30) -> tuple[Any, FakeTelegram]:
    cfg = _make_cfg(kind, tmp, cli_script, review_dir, timeout_sec=timeout_sec)
    bridge = mod.Bridge(cfg)
    tg = FakeTelegram()
    bridge.tg = tg
    if hasattr(bridge, "terminate_grace_sec"):
        bridge.terminate_grace_sec = 0.2
    if hasattr(bridge, "review_poll_sec"):
        bridge.review_poll_sec = 0.1
    if hasattr(bridge, "media_group_debounce_sec"):
        bridge.media_group_debounce_sec = 0.25
    if hasattr(bridge, "watchdog_grace_sec"):
        bridge.watchdog_grace_sec = 0.4
    return bridge, tg


class BridgeCommonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="tg_bridge_test_"))
        self.review_dir = self.tmpdir / "reviews"
        self.review_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- A. chunk_markdown ---
    def test_long_table_all_chunks_cards_no_pipe_no_missing_rows(self) -> None:
        rows = [f"| 항목{i:03d} | 설명내용 {i:03d} abcdefghijklmnopqrstuvwxyz | 비고{i:03d} |" for i in range(1, 120)]
        md = "\n".join(["| 항목 | 설명 | 비고 |", "| --- | --- | --- |", *rows])
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                chunks = mod.chunk_markdown(md, max_len=600)
                self.assertGreater(len(chunks), 3)
                rendered_all: list[str] = []
                for ch in chunks:
                    self.assertLessEqual(len(ch), 600)
                    html_out = mod.markdown_to_telegram_html(ch)
                    self.assertNotIn("|", html_out, f"{kind}: raw pipe remained in chunk:\n{html_out}")
                    rendered_all.append(html_out)
                joined = "\n".join(rendered_all)
                for i in range(1, 120):
                    self.assertIn(f"항목{i:03d}", joined)
                    self.assertIn(f"비고{i:03d}", joined)

    def test_oversized_table_row_splits_and_repeats_first_col(self) -> None:
        long_a = "가" * 400
        long_b = "나" * 400
        md = "\n".join([
            "| 이름 | 설명A | 설명B |",
            "| --- | --- | --- |",
            f"| 테스트항목 | {long_a} | {long_b} |",
        ])
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                chunks = mod.chunk_markdown(md, max_len=500)
                self.assertGreater(len(chunks), 1)
                rendered_all = []
                for ch in chunks:
                    self.assertLessEqual(len(ch), 500)
                    html_out = mod.markdown_to_telegram_html(ch)
                    self.assertNotIn("|", html_out)
                    self.assertIn("테스트항목", html_out)
                    rendered_all.append(html_out)
                joined = "\n".join(rendered_all)
                self.assertEqual(joined.count("가"), 400)
                self.assertEqual(joined.count("나"), 400)

    def test_long_code_line_9000_chars(self) -> None:
        # Include spaces near likely split boundaries to verify no whitespace stripping.
        base = ("x" * 3180) + "     " + ("y" * 3180) + "   " + ("z" * 2632)
        self.assertEqual(len(base), 9000)
        md = f"앞문장\n```python\n{base}\n```\n뒷문장"
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                chunks = mod.chunk_markdown(md, max_len=3200)
                self.assertGreaterEqual(len(chunks), 3)
                code_pieces: list[str] = []
                for ch in chunks:
                    self.assertLessEqual(len(ch), 3200)
                    # No empty fenced code block allowed.
                    self.assertIsNone(
                        re.search(r"```[A-Za-z0-9_+#.-]*\n```", ch),
                        f"{kind}: empty code block found in:\n{ch!r}",
                    )
                    m = re.search(r"```python\n(.*?)\n```", ch, re.DOTALL)
                    if m:
                        body = m.group(1)
                        self.assertTrue(len(body) > 0)
                        code_pieces.append(body)
                self.assertEqual("".join(code_pieces), base)

    # --- Normal turn & session ---
    def test_normal_turn_and_session_saved(self) -> None:
        agy_cli = _write_exe(
            self.tmpdir / "fake_agy.py",
            """
import json
print(json.dumps({"event": "init", "conversation_id": "conv-123"}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "안녕"}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": "conv-123", "result": "최종 답변입니다", "status": "SUCCESS"}}), flush=True)
""",
        )
        pi_cli = _write_exe(
            self.tmpdir / "fake_pi.py",
            """
import json
print(json.dumps({"type": "session", "id": "sess-999"}), flush=True)
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "최종 답변입니다"}]}}), flush=True)
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
""",
        )
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                cli = agy_cli if kind == "agy" else pi_cli
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                bridge._run_turn(CHAT_ID, "hello")
                self.assertEqual(tg.sent_markdowns[-1][1], "최종 답변입니다")
                self.assertIn("✅ 완료", tg.edits[-1][2])
                saved = json.loads(bridge.cfg["state_path"].read_text(encoding="utf-8"))
                if kind == "agy":
                    self.assertEqual(saved["conversation_id"], "conv-123")
                else:
                    self.assertEqual(saved["session_id"], "sess-999")

    # --- Review status ---
    def test_review_periodic_update_and_states(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                pid_file = self.tmpdir / f"{kind}_rev_pid"
                go_exit = self.tmpdir / f"{kind}_go_exit"
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_rev.py",
                    f"""
import json, os, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()))
if {kind!r} == "agy":
    print(json.dumps({{"event": "init", "conversation_id": "c1"}}), flush=True)
else:
    print(json.dumps({{"type": "session", "id": "s1"}}), flush=True)
while not Path({str(go_exit)!r}).exists():
    time.sleep(0.02)
if {kind!r} == "agy":
    print(json.dumps({{"event": "result", "result": {{"result": "끝", "status": "SUCCESS"}}}}), flush=True)
else:
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "stopReason": "stop", "content": [{{"type": "text", "text": "끝"}}]}}}}), flush=True)
""",
                )
                rdir = self.tmpdir / f"rdir_{kind}"
                rdir.mkdir()
                # Broken JSON & other room JSON should be ignored.
                (rdir / "broken.json").write_text("{not valid", encoding="utf-8")
                now = time.time()
                _write_review_state(
                    rdir,
                    run_id="99999-1",
                    pid=99999,
                    pid_start=1,
                    ancestors=[[88888, 1]],
                    state="reviewing",
                    label="다른방리뷰",
                    started_at=now - 10,
                    heartbeat=now,
                )

                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, rdir)
                t = threading.Thread(target=bridge._run_turn, args=(CHAT_ID, "check"), daemon=True)
                t.start()
                self.assertTrue(_wait_until(pid_file.exists, timeout=3.0))
                cpid = int(pid_file.read_text().strip())
                cstart = _read_proc_start(cpid)

                now = time.time()
                _write_review_state(
                    rdir,
                    run_id=f"{cpid}-10",
                    pid=os.getpid(),
                    pid_start=_read_proc_start(os.getpid()),
                    ancestors=[[cpid, cstart]],
                    state="reviewing",
                    label="카본",
                    started_at=now - 160,
                    heartbeat=now,
                )
                self.assertTrue(
                    _wait_until(lambda: any("🔍 리뷰어(카본) 검토 중 — 2분 4" in e[2] for e in tg.edits), timeout=2.0)
                )
                # Must never show other room's review.
                self.assertFalse(any("다른방리뷰" in e[2] for e in tg.edits))

                # Writing with verdict
                now = time.time()
                _write_review_state(
                    rdir,
                    run_id=f"{cpid}-10",
                    pid=os.getpid(),
                    pid_start=_read_proc_start(os.getpid()),
                    ancestors=[[cpid, cstart]],
                    state="writing",
                    label="카본",
                    started_at=now - 180,
                    heartbeat=now,
                    verdict="결함 있음",
                )
                self.assertTrue(
                    _wait_until(lambda: any("판정: 결함 있음" in e[2] for e in tg.edits), timeout=2.0)
                )

                # Stale heartbeat
                now = time.time()
                _write_review_state(
                    rdir,
                    run_id=f"{cpid}-10",
                    pid=os.getpid(),
                    pid_start=_read_proc_start(os.getpid()),
                    ancestors=[[cpid, cstart]],
                    state="reviewing",
                    label="카본",
                    started_at=now - 180,
                    heartbeat=now - 25,
                )
                self.assertTrue(
                    _wait_until(lambda: any("⚠️ 리뷰어 응답 없음" in e[2] for e in tg.edits), timeout=2.0)
                )

                # Done
                now = time.time()
                _write_review_state(
                    rdir,
                    run_id=f"{cpid}-10",
                    pid=os.getpid(),
                    pid_start=_read_proc_start(os.getpid()),
                    ancestors=[[cpid, cstart]],
                    state="done",
                    label="카본",
                    started_at=now - 250,
                    heartbeat=now,
                    finished_at=now,
                    verdict="결함 있음",
                    defects=3,
                )
                self.assertTrue(
                    _wait_until(lambda: any("✅ 리뷰어 완료 — 4분 10초, 결함 3건" in e[2] for e in tg.edits), timeout=2.0)
                )

                # Failed
                now = time.time()
                _write_review_state(
                    rdir,
                    run_id=f"{cpid}-10",
                    pid=os.getpid(),
                    pid_start=_read_proc_start(os.getpid()),
                    ancestors=[[cpid, cstart]],
                    state="failed",
                    label="카본",
                    started_at=now - 30,
                    heartbeat=now,
                    finished_at=now,
                    error="agy timeout",
                )
                self.assertTrue(
                    _wait_until(lambda: any("❌ 리뷰어 실패 — agy timeout" in e[2] for e in tg.edits), timeout=2.0)
                )

                # Turn ends while review is still reviewing -> 권고 9
                now = time.time()
                _write_review_state(
                    rdir,
                    run_id=f"{cpid}-10",
                    pid=os.getpid(),
                    pid_start=_read_proc_start(os.getpid()),
                    ancestors=[[cpid, cstart]],
                    state="reviewing",
                    label="카본",
                    started_at=now - 30,
                    heartbeat=now,
                )
                go_exit.write_text("1")
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                self.assertIn("❌ 리뷰 결과를 받지 못한 채 턴 종료", tg.edits[-1][2])
                self.assertIn("✅ 완료", tg.edits[-1][2])

    def test_review_no_periodic_edit_when_no_review_file(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_quiet.py",
                    f"""
import json, time
time.sleep(0.45)
if {kind!r} == "agy":
    print(json.dumps({{"event": "result", "result": {{"result": "ok", "status": "SUCCESS"}}}}), flush=True)
else:
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "stopReason": "stop", "content": [{{"type": "text", "text": "ok"}}]}}}}), flush=True)
""",
                )
                rdir = self.tmpdir / f"empty_rdir_{kind}"
                rdir.mkdir()
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, rdir)
                bridge._run_turn(CHAT_ID, "quiet")
                # Only the final "✅ 완료" edit should have occurred (no periodic edits).
                self.assertEqual(len(tg.edits), 1, f"{kind}: unexpected edits: {tg.edits}")
                self.assertIn("✅ 완료", tg.edits[0][2])

    # --- B. Cancellation ---
    def test_cancel_preparing_before_popen(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                ran_marker = self.tmpdir / f"{kind}_should_not_run"
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_nop.py",
                    f"from pathlib import Path\nPath({str(ran_marker)!r}).write_text('ran')\n",
                )
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                entered = threading.Event()
                proceed = threading.Event()

                def send_hook(_cid: int, text: str) -> None:
                    if "처리 중" in text:
                        entered.set()
                        proceed.wait(timeout=3.0)

                tg.send_text_hook = send_hook
                self.assertTrue(bridge._try_acquire_turn())
                t = threading.Thread(target=bridge._run_turn, args=(CHAT_ID, "hi", True), daemon=True)
                t.start()
                self.assertTrue(entered.wait(timeout=2.0))

                # /status distinguishes 준비 중
                bridge._handle_command(CHAT_ID, "/status")
                self.assertTrue(any("준비 중" in txt for _, txt in tg.sent_texts))

                # /stop while preparing returns True
                stopped = bridge._stop_active()
                self.assertTrue(stopped)
                proceed.set()
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                self.assertFalse(ran_marker.exists())
                self.assertTrue(any("중단" in e[2] for e in tg.edits))

    def test_cancel_during_download(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                ran_marker = self.tmpdir / f"{kind}_dl_should_not_run"
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_dl.py",
                    f"from pathlib import Path\nPath({str(ran_marker)!r}).write_text('ran')\n",
                )
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                started_dl = threading.Event()

                def fake_dl(*args: Any, **kwargs: Any) -> tuple[Path, int]:
                    cc = kwargs.get("cancel_check")
                    self.assertIsNotNone(cc)
                    started_dl.set()
                    for _ in range(50):
                        if cc():
                            raise mod._CancelledError("cancelled")
                        time.sleep(0.02)
                    raise AssertionError("cancel_check never became True")

                tg.download_hook = fake_dl
                self.assertTrue(bridge._try_acquire_turn())
                item = {
                    "kind": "document",
                    "file_id": "f1",
                    "file_name": "a.txt",
                    "mime_type": "text/plain",
                    "file_size": 100,
                    "default_ext": ".txt",
                    "msg_id": "1",
                    "caption": "read",
                }
                t = threading.Thread(target=bridge._download_and_run_turn, args=(CHAT_ID, [item], "read"), daemon=True)
                t.start()
                self.assertTrue(started_dl.wait(timeout=2.0))
                self.assertTrue(bridge._stop_active())
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                self.assertFalse(ran_marker.exists())
                self.assertTrue(any("중단" in txt for _, txt in tg.sent_texts))

    def test_cancel_right_after_popen_and_term_ignoring_child(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                pid_file = self.tmpdir / f"{kind}_igterm_pid"
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_igterm.py",
                    f"""
import signal, time, os
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path({str(pid_file)!r}).write_text(str(os.getpid()))
time.sleep(30)
""",
                )
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                t = threading.Thread(target=bridge._run_turn, args=(CHAT_ID, "hang"), daemon=True)
                t.start()
                self.assertTrue(_wait_until(pid_file.exists, timeout=3.0))
                cpid = int(pid_file.read_text().strip())
                self.assertTrue(_pid_alive(cpid))

                self.assertTrue(bridge._stop_active())
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                self.assertTrue(_wait_until(lambda: not _pid_alive(cpid), timeout=2.0))
                self.assertTrue(any("중단" in e[2] for e in tg.edits))

    def test_cancel_media_group_debounce(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                ran_marker = self.tmpdir / f"{kind}_mg_ran"
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_mg.py",
                    f"from pathlib import Path\nPath({str(ran_marker)!r}).write_text('ran')\n",
                )
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                item = {
                    "kind": "photo",
                    "file_id": "p1",
                    "file_name": "p1.jpg",
                    "mime_type": "image/jpeg",
                    "file_size": 10,
                    "default_ext": ".jpg",
                    "msg_id": "10",
                    "caption": "album",
                }
                bridge._enqueue_media_group(CHAT_ID, "grp1", item)
                self.assertTrue(bridge._stop_active())
                time.sleep(0.4)
                self.assertFalse(ran_marker.exists())

    # --- C. /new session_epoch ---
    def test_new_during_running_turn_preserves_new_session(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                pid_file = self.tmpdir / f"{kind}_new_pid"
                go_exit = self.tmpdir / f"{kind}_new_exit"
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_new.py",
                    f"""
import json, os, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()))
if {kind!r} == "agy":
    print(json.dumps({{"event": "init", "conversation_id": "old-conv"}}), flush=True)
else:
    print(json.dumps({{"type": "session", "id": "old-sess"}}), flush=True)
while not Path({str(go_exit)!r}).exists():
    time.sleep(0.02)
if {kind!r} == "agy":
    print(json.dumps({{"event": "result", "result": {{"conversation_id": "old-conv", "result": "done", "status": "SUCCESS"}}}}), flush=True)
else:
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "stopReason": "stop", "content": [{{"type": "text", "text": "done"}}]}}}}), flush=True)
""",
                )
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                t = threading.Thread(target=bridge._run_turn, args=(CHAT_ID, "start"), daemon=True)
                t.start()
                self.assertTrue(_wait_until(pid_file.exists, timeout=3.0))

                bridge._handle_command(CHAT_ID, "/new")
                with bridge.lock:
                    expected = bridge.state.get("conversation_id") if kind == "agy" else bridge.state.get("session_id")
                if kind == "agy":
                    self.assertIsNone(expected)
                else:
                    self.assertNotEqual(expected, "old-sess")

                go_exit.write_text("1")
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                saved = json.loads(bridge.cfg["state_path"].read_text(encoding="utf-8"))
                if kind == "agy":
                    self.assertIsNone(saved.get("conversation_id"))
                else:
                    self.assertEqual(saved.get("session_id"), expected)

    # --- D & 권고 10: error handling ---
    def test_partial_text_then_error_shows_warning_partial_and_reason(self) -> None:
        agy_cli = _write_exe(
            self.tmpdir / "fake_agy_err.py",
            """
import json
print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "부분답변"}}), flush=True)
print(json.dumps({"event": "result", "result": {"status": "ERROR", "error": "rate boom"}}), flush=True)
""",
        )
        pi_cli = _write_exe(
            self.tmpdir / "fake_pi_err.py",
            """
import json
print(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "부분답변"}}), flush=True)
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "rate boom", "content": []}}), flush=True)
""",
        )
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                cli = agy_cli if kind == "agy" else pi_cli
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                bridge._run_turn(CHAT_ID, "err")
                self.assertIn("⚠️ 오류", tg.edits[-1][2])
                all_sent = "\n".join([t for _, t in tg.sent_markdowns] + [t for _, t in tg.sent_texts])
                self.assertIn("부분답변", all_sent)
                self.assertIn("rate boom", all_sent)

    def test_pi_retry_success_no_error_marker(self) -> None:
        cli = _write_exe(
            self.tmpdir / "fake_pi_retry.py",
            """
import json
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "transient 429", "content": []}}), flush=True)
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "재시도 성공"}]}}), flush=True)
""",
        )
        bridge, tg = _make_bridge("pi", tg_pi_bridge, self.tmpdir, cli, self.review_dir)
        bridge._run_turn(CHAT_ID, "retry")
        self.assertIn("✅ 완료", tg.edits[-1][2])
        self.assertNotIn("⚠️", tg.edits[-1][2])
        self.assertEqual(tg.sent_markdowns[-1][1], "재시도 성공")

    def test_agy_unknown_status_not_error(self) -> None:
        cli = _write_exe(
            self.tmpdir / "fake_agy_unknown.py",
            """
import json
print(json.dumps({"event": "result", "result": {"status": "PARTIAL_OK", "result": "정상 처리"}}), flush=True)
""",
        )
        bridge, tg = _make_bridge("agy", tg_agy_bridge, self.tmpdir, cli, self.review_dir)
        bridge._run_turn(CHAT_ID, "ok")
        self.assertIn("✅ 완료", tg.edits[-1][2])
        self.assertEqual(tg.sent_markdowns[-1][1], "정상 처리")

    def test_nonzero_returncode_with_partial_reply(self) -> None:
        agy_cli = _write_exe(
            self.tmpdir / "fake_agy_rc.py",
            """
import json, sys
print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "중간까지"}}), flush=True)
sys.stderr.write("fatal stderr\\n")
sys.exit(2)
""",
        )
        pi_cli = _write_exe(
            self.tmpdir / "fake_pi_rc.py",
            """
import json, sys
print(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "중간까지"}}), flush=True)
sys.stderr.write("fatal stderr\\n")
sys.exit(2)
""",
        )
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                cli = agy_cli if kind == "agy" else pi_cli
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                bridge._run_turn(CHAT_ID, "rc")
                self.assertIn("⚠️ 오류", tg.edits[-1][2])
                all_sent = "\n".join([t for _, t in tg.sent_markdowns] + [t for _, t in tg.sent_texts])
                self.assertIn("중간까지", all_sent)
                self.assertIn("2", all_sent)

    # --- E. Group chat silence ---
    def test_group_chat_silent_ignore(self) -> None:
        dummy_cli = _write_exe(self.tmpdir / "dummy_grp.py", "pass\n")
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, dummy_cli, self.review_dir)
                stderr_buf = io.StringIO()
                with contextlib.redirect_stderr(stderr_buf):
                    bridge._handle_update({
                        "message": {
                            "from": {"id": 999999},  # NOT in allowed_ids
                            "chat": {"id": -100123, "type": "supergroup"},
                            "text": "hi",
                        }
                    })
                    bridge._handle_update({  # 허용된 사용자라도 단체방이면 답하지 않는다
                        "message": {
                            "from": {"id": USER_ID},
                            "chat": {"id": -100123, "type": "supergroup"},
                            "text": "/status",
                        }
                    })
                self.assertEqual(stderr_buf.getvalue(), "")
                self.assertEqual(tg.sent_texts, [])

    # --- F. Grandchild holding stdout + SIGTERM shutdown ---
    def test_grandchild_holding_stdout_terminated(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                gp_file = self.tmpdir / f"{kind}_gp_pid"
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_gp.py",
                    f"""
import subprocess, sys, json
p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
open({str(gp_file)!r}, "w").write(str(p.pid))
if {kind!r} == "agy":
    print(json.dumps({{"event": "init", "conversation_id": "g1"}}), flush=True)
else:
    print(json.dumps({{"type": "session", "id": "g1"}}), flush=True)
# Exit parent immediately while grandchild inherits stdout!
""",
                )
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir, timeout_sec=1)
                bridge.watchdog_grace_sec = -0.7  # timer fires in ~0.3s
                t0 = time.monotonic()
                bridge._run_turn(CHAT_ID, "grandchild")
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 4.0)
                self.assertTrue(gp_file.exists())
                gpid = int(gp_file.read_text().strip())
                self.assertTrue(_wait_until(lambda: not _pid_alive(gpid), timeout=2.0))
                self.assertIn("⏱ 시간 초과", tg.edits[-1][2])

    def test_sigterm_shutdown_within_8s_kills_child_and_review(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                child_pid_file = self.tmpdir / f"{kind}_st_child_pid"
                review_pid_file = self.tmpdir / f"{kind}_st_rev_pid"
                rdir = self.tmpdir / f"st_rdir_{kind}"
                rdir.mkdir()
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_st.py",
                    f"""
import json, os, signal, subprocess, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
# Spawn a detached review process in a new session (like pi's bash tool)
rp = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
def pstart(pid):
    raw = Path(f"/proc/{{pid}}/stat").read_text()
    return int(raw[raw.rfind(")") + 2:].split()[19])
mypid = os.getpid()
mystart = pstart(mypid)
rstart = pstart(rp.pid)
rec = {{
    "v": 1,
    "run_id": f"{{rp.pid}}-{{rstart}}",
    "pid": rp.pid,
    "pid_start": rstart,
    "ancestors": [[mypid, mystart]],
    "state": "reviewing",
    "label": "카본",
    "model": "gemini-carbon",
    "started_at": time.time(),
    "heartbeat": time.time(),
    "finished_at": None,
    "verdict": None,
    "defects": None,
    "error": None,
}}
Path({str(rdir)!r}).joinpath(f"{{rp.pid}}-{{rstart}}.json").write_text(json.dumps(rec))
Path({str(review_pid_file)!r}).write_text(str(rp.pid))
Path({str(child_pid_file)!r}).write_text(str(mypid))
time.sleep(60)
""",
                )
                # Run bridge in a separate Python process so we can send real SIGTERM.
                state_path = self.tmpdir / f"{kind}_st_state.json"
                env_path = self.tmpdir / f"{kind}_st.env"
                if kind == "agy":
                    env_lines = [
                        f"TG_BOT_TOKEN={FAKE_TOKEN}",
                        f"ALLOWED_USER_IDS={USER_ID}",
                        f"NODE_BIN={sys.executable}",
                        f"AGY_BIN={cli}",
                        f"AGY_WORKDIR={self.tmpdir}",
                        f"AGY_TIMEOUT_SEC=30",
                        f"STATE_PATH={state_path}",
                        f"TG_REVIEW_STATE_DIR={rdir}",
                    ]
                    mod_dir = str(REPO_ROOT / "tg_agy_bridge")
                    mod_name = "tg_agy_bridge"
                else:
                    env_lines = [
                        f"TG_BOT_TOKEN={FAKE_TOKEN}",
                        f"ALLOWED_USER_IDS={USER_ID}",
                        f"PI_BIN={cli}",
                        f"PI_WORKDIR={self.tmpdir}",
                        f"PI_TIMEOUT_SEC=30",
                        f"STATE_PATH={state_path}",
                        f"TG_REVIEW_STATE_DIR={rdir}",
                    ]
                    mod_dir = str(REPO_ROOT / "tg_pi_bridge")
                    mod_name = "tg_pi_bridge"
                env_path.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
                runner = self.tmpdir / f"run_{kind}.py"
                runner.write_text(
                    f"""
import sys, time, threading
from pathlib import Path
sys.path.insert(0, {mod_dir!r})
import {mod_name} as m
cfg = m.load_config(Path({str(env_path)!r}))
b = m.Bridge(cfg)
b.terminate_grace_sec = 0.2
sent = False
class FakeTG:
    def call(self, method, payload=None, http_timeout=45):
        global sent
        if method == "getMe":
            return {{"ok": True, "result": {{"username": "testbot"}}}}
        if method == "getUpdates":
            if not sent:
                sent = True
                return {{"ok": True, "result": [{{"update_id": 1, "message": {{"from": {{"id": {USER_ID}}}, "chat": {{"id": {CHAT_ID}, "type": "private"}}, "text": "go"}}}}]}}
            time.sleep(0.05)
            return {{"ok": True, "result": []}}
        return {{"ok": True, "result": {{}}}}
    def send_text(self, cid, txt): return 1
    def send_markdown(self, cid, txt): return 1
    def edit_text(self, cid, mid, txt): return None
    def send_typing(self, cid): pass
b.tg = FakeTG()
b.run()
""",
                    encoding="utf-8",
                )
                bp = subprocess.Popen([sys.executable, str(runner)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self.assertTrue(_wait_until(child_pid_file.exists, timeout=4.0))
                    self.assertTrue(_wait_until(review_pid_file.exists, timeout=4.0))
                    cpid = int(child_pid_file.read_text().strip())
                    rpid = int(review_pid_file.read_text().strip())
                    t0 = time.monotonic()
                    bp.send_signal(signal.SIGTERM)
                    rc = bp.wait(timeout=8.0)
                    elapsed = time.monotonic() - t0
                    self.assertEqual(rc, 0)
                    self.assertLess(elapsed, 8.0)
                    self.assertTrue(_wait_until(lambda: not _pid_alive(cpid), timeout=2.0))
                    self.assertTrue(_wait_until(lambda: not _pid_alive(rpid), timeout=2.0))
                finally:
                    if bp.poll() is None:
                        bp.kill()
                        bp.wait(timeout=2)

    # --- 진행 메시지 실: late edit & 429 ---
    def test_late_edit_does_not_overwrite_final(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                pid_file = self.tmpdir / f"{kind}_le_pid"
                go_exit = self.tmpdir / f"{kind}_le_exit"
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_le.py",
                    f"""
import json, os, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()))
while not Path({str(go_exit)!r}).exists():
    time.sleep(0.02)
if {kind!r} == "agy":
    print(json.dumps({{"event": "result", "result": {{"result": "끝", "status": "SUCCESS"}}}}), flush=True)
else:
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "stopReason": "stop", "content": [{{"type": "text", "text": "끝"}}]}}}}), flush=True)
""",
                )
                rdir = self.tmpdir / f"le_rdir_{kind}"
                rdir.mkdir()
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, rdir)
                slow_entered = threading.Event()
                allow_slow_return = threading.Event()

                def edit_hook(_cid: int, _mid: int, text: str) -> None:
                    if "검토 중" in text and not slow_entered.is_set():
                        slow_entered.set()
                        allow_slow_return.wait(timeout=2.0)

                tg.edit_hook = edit_hook
                t = threading.Thread(target=bridge._run_turn, args=(CHAT_ID, "race"), daemon=True)
                t.start()
                self.assertTrue(_wait_until(pid_file.exists, timeout=3.0))
                cpid = int(pid_file.read_text().strip())
                cstart = _read_proc_start(cpid)
                _write_review_state(
                    rdir,
                    run_id=f"{cpid}-1",
                    pid=os.getpid(),
                    pid_start=_read_proc_start(os.getpid()),
                    ancestors=[[cpid, cstart]],
                    state="reviewing",
                    label="카본",
                    started_at=time.time() - 60,
                    heartbeat=time.time(),
                )
                self.assertTrue(slow_entered.wait(timeout=2.0))
                # Trigger turn completion while slow periodic edit is in flight.
                go_exit.write_text("1")
                time.sleep(0.15)
                allow_slow_return.set()
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                self.assertIn("✅ 완료", tg.edits[-1][2])

    def test_429_pauses_periodic_and_retries_final_and_send(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                pid_file = self.tmpdir / f"{kind}_429_pid"
                go_exit = self.tmpdir / f"{kind}_429_exit"
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_429.py",
                    f"""
import json, os, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()))
while not Path({str(go_exit)!r}).exists():
    time.sleep(0.02)
if {kind!r} == "agy":
    print(json.dumps({{"event": "result", "result": {{"result": "재시도답변", "status": "SUCCESS"}}}}), flush=True)
else:
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "stopReason": "stop", "content": [{{"type": "text", "text": "재시도답변"}}]}}}}), flush=True)
""",
                )
                rdir = self.tmpdir / f"rdir_429_{kind}"
                rdir.mkdir()
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, rdir)
                bridge.review_poll_sec = 0.05
                periodic_calls: list[float] = []
                final_attempts = 0

                def edit_hook(_cid: int, _mid: int, text: str) -> None:
                    nonlocal final_attempts
                    if "검토 중" in text:
                        periodic_calls.append(time.monotonic())
                        if len(periodic_calls) == 1:
                            raise mod.TelegramRateLimitError("HTTP 429", retry_after=0.35)
                    elif "✅ 완료" in text:
                        final_attempts += 1
                        if final_attempts == 1:
                            raise mod.TelegramRateLimitError("HTTP 429", retry_after=0.1)

                tg.edit_hook = edit_hook

                t = threading.Thread(target=bridge._run_turn, args=(CHAT_ID, "429"), daemon=True)
                t.start()
                self.assertTrue(_wait_until(pid_file.exists, timeout=3.0))
                cpid = int(pid_file.read_text().strip())
                cstart = _read_proc_start(cpid)
                _write_review_state(
                    rdir,
                    run_id=f"{cpid}-1",
                    pid=os.getpid(),
                    pid_start=_read_proc_start(os.getpid()),
                    ancestors=[[cpid, cstart]],
                    state="reviewing",
                    label="카본",
                    started_at=time.time() - 60,
                    heartbeat=time.time(),
                )
                self.assertTrue(_wait_until(lambda: len(periodic_calls) >= 2, timeout=2.0))
                # Pause respected (~0.35s gap, allow small timer jitter).
                self.assertGreaterEqual(periodic_calls[1] - periodic_calls[0], 0.25)

                go_exit.write_text("1")
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                self.assertGreaterEqual(final_attempts, 2)
                self.assertEqual(tg.sent_markdowns[-1][1], "재시도답변")

    # --- H. env priority, empty values, @ prompt, /model validation ---
    def test_send_retries_429_per_chunk_without_duplicates(self) -> None:
        text = ("가" * 3000) + "\n" + ("나" * 3000)
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                client = mod.TelegramClient(FAKE_TOKEN)
                delivered: list[str] = []
                failed_once: list[bool] = []

                def fake_call(method: str, payload: Any = None, http_timeout: int = 45) -> dict[str, Any]:
                    if delivered and not failed_once:
                        failed_once.append(True)
                        raise mod.TelegramRateLimitError("HTTP 429", retry_after=0.05)
                    delivered.append(payload["text"])
                    return {"ok": True, "result": {"message_id": len(delivered)}}

                client.call = fake_call
                client.send_markdown(CHAT_ID, text)
                self.assertTrue(failed_once)
                self.assertEqual("".join(delivered).count("가"), 3000)
                self.assertEqual("".join(delivered).count("나"), 3000)

    def test_long_first_cell_does_not_flood(self) -> None:
        for kind, mod in BRIDGES:
            for first, second in ((3000, 3000), (3300, 2000), (400, 5000)):
                with self.subTest(bridge=kind, first=first, second=second):
                    md = f"| 항목 | 값 |\n|---|---|\n| {'가' * first} | {'나' * second} |\n| 짧은 | 행 |"
                    chunks = mod.chunk_markdown(md)
                    self.assertLessEqual(len(chunks), 6)
                    self.assertLessEqual(max(map(len, chunks)), mod.TELEGRAM_MD_CHUNK_LEN)
                    joined = "".join(chunks)
                    self.assertGreaterEqual(joined.count("가"), first)
                    self.assertEqual(joined.count("나"), second)

    def test_table_long_header_pipes_and_inline_code_do_not_flood(self) -> None:
        cases = {
            "긴 머리글": f"| {'머' * 1500} | {'리' * 1500} |\n|---|---|\n| 가 | {'나' * 4000} |",
            "파이프": "| 이름 | 값 |\n|---|---|\n| 가 | " + "\\|" * 4000 + " |",
            "인라인 코드": "| 이름 | 값 | 비고 |\n|---|---|---|\n| 가 | `" + "x|" * 2500 + "` 뒤 | 끝칸 |",
        }
        for kind, mod in BRIDGES:
            for name, md in cases.items():
                with self.subTest(bridge=kind, case=name):
                    chunks = mod.chunk_markdown(md)
                    self.assertLessEqual(len(chunks), 8)
                    self.assertLessEqual(max(map(len, chunks)), mod.TELEGRAM_MD_CHUNK_LEN)
                    if name == "긴 머리글":
                        self.assertEqual("".join(chunks).count("나"), 4000)
                        continue
                    rows = [mod._split_md_table_row(ln) for c in chunks for ln in c.split("\n")]
                    self.assertEqual({len(r) for r in rows if r}, {len(rows[0])})
                    body = [r for r in rows if r and r[0] == "가"]
                    values = "".join(r[1] for r in body)
                    self.assertEqual(values.count("|"), 4000 if name == "파이프" else 2500)
                    self.assertNotIn("\\", values)
                    if name == "인라인 코드":
                        self.assertEqual([r[2] for r in body if r[2]], ["끝칸"])

    def test_new_while_preparing_detaches_the_older_request(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                argv_file = self.tmpdir / f"{kind}_detach_argv"
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_detach.py",
                    f"""
import json, sys
from pathlib import Path
Path({str(argv_file)!r}).write_text(json.dumps(sys.argv))
if {kind!r} == "agy":
    print(json.dumps({{"event": "result", "result": {{"conversation_id": "older", "result": "done", "status": "SUCCESS"}}}}), flush=True)
else:
    print(json.dumps({{"type": "session", "id": "older"}}), flush=True)
    print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "stopReason": "stop", "content": [{{"type": "text", "text": "done"}}]}}}}), flush=True)
""",
                )
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                key = "conversation_id" if kind == "agy" else "session_id"
                sent_new: list[bool] = []

                def on_send(_cid: int, text: str) -> None:
                    if "처리 중" in text and not sent_new:
                        sent_new.append(True)
                        bridge._handle_command(CHAT_ID, "/new")

                tg.send_text_hook = on_send
                bridge._run_turn(CHAT_ID, "앞 요청")
                self.assertTrue(sent_new)
                self.assertNotEqual(bridge.state.get(key), "older")
                if kind == "pi":
                    argv = json.loads(argv_file.read_text())
                    used = argv[argv.index("--session-id") + 1]
                    self.assertNotEqual(bridge.state.get(key), used)

    def test_wide_header_table_is_sent_in_few_messages(self) -> None:
        head = [f"{c}" * 70 for c in "가나다라마"]
        rows = [f"| {i:02d}번 | b{i} | c{i} | d{i} | e{i} |" for i in range(40)]
        md = "\n".join(["| " + " | ".join(head) + " |", "|---|---|---|---|---|", *rows])
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                client = mod.TelegramClient(FAKE_TOKEN)
                sent: list[dict[str, Any]] = []

                def fake_call(method: str, payload: Any = None, http_timeout: int = 45) -> dict[str, Any]:
                    sent.append(payload)
                    return {"ok": True, "result": {"message_id": len(sent)}}

                client.call = fake_call
                client.send_markdown(CHAT_ID, md)
                self.assertLessEqual(len(sent), 10)
                joined = "\n".join(p["text"] for p in sent)
                self.assertNotIn("|", joined)
                self.assertLessEqual(max(len(p["text"]) for p in sent), 4096)
                for i in range(40):
                    self.assertEqual(joined.count(f"{i:02d}번"), 1)

    def test_attachment_notice_failure_does_not_hold_the_turn(self) -> None:
        cli = _write_exe(self.tmpdir / "fake_attach.py", "print('ok')\n")
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                good = self.tmpdir / "good.txt"
                good.write_text("x")

                def download(**kw: Any) -> tuple[Path, int]:
                    if kw["preferred_name"] == "bad":
                        raise RuntimeError("network down")
                    return good, 1

                def on_send(_cid: int, text: str) -> None:
                    if "일부 첨부" in text:
                        raise RuntimeError("network down")

                tg.download_hook, tg.send_text_hook = download, on_send
                items = [{"file_id": n, "file_name": n, "msg_id": "1", "kind": "document"} for n in ("good", "bad")]
                self.assertTrue(bridge._try_acquire_turn())
                with contextlib.redirect_stderr(io.StringIO()):
                    bridge._download_and_run_turn(CHAT_ID, items, "")
                self.assertFalse(bridge._is_busy())
                self.assertEqual(tg.sent_markdowns[-1][1], "ok")

    def test_unfinished_answers_are_not_shown_as_done(self) -> None:
        def agy_event(ev: dict[str, Any]) -> str:
            return f"print(json.dumps({ev!r}), flush=True)\n"

        delta = {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "쓰다 만"}}
        cases = [("agy", "끊김", agy_event(delta))]
        for st in ("FAILED", "CANCELLED", "DEADLINE_EXCEEDED"):
            cases.append(("agy", st, agy_event({"event": "result", "result": {"status": st, "result": "쓰다 만"}})))
        cases.append(("pi", "끊김", agy_event({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "쓰다 만"}})))
        cases.append(("pi", "aborted", agy_event({"type": "message_end", "message": {"role": "assistant", "stopReason": "aborted", "content": [{"type": "text", "text": "쓰다 만"}]}})))
        for idx, (kind, name, code) in enumerate(cases):
            with self.subTest(bridge=kind, case=name):
                cli = _write_exe(self.tmpdir / f"fake_unfinished_{idx}.py", "import json\n" + code)
                bridge, tg = _make_bridge(kind, dict(BRIDGES)[kind], self.tmpdir, cli, self.review_dir)
                bridge._run_turn(CHAT_ID, "x")
                self.assertIn("⚠️ 오류", tg.edits[-1][2])
                self.assertEqual(tg.sent_markdowns[-1][1], "쓰다 만")
                self.assertTrue(tg.sent_texts[-1][1].startswith("⚠️"))

    def test_answer_kept_when_leftover_child_holds_stdout(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                gp_file = self.tmpdir / f"{kind}_hold_pid"
                ev = (
                    {"event": "result", "result": {"status": "SUCCESS", "result": "온전한 답"}}
                    if kind == "agy"
                    else {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "온전한 답"}]}}
                )
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_hold.py",
                    "import json, subprocess, sys\n"
                    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                    f"open({str(gp_file)!r}, 'w').write(str(p.pid))\nprint(json.dumps({ev!r}), flush=True)\n",
                )
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir, timeout_sec=20)
                bridge.exit_drain_sec = 0.2
                t0 = time.monotonic()
                bridge._run_turn(CHAT_ID, "x")
                self.assertLess(time.monotonic() - t0, 5.0)
                self.assertIn("✅ 완료", tg.edits[-1][2])
                self.assertEqual(tg.sent_markdowns[-1][1], "온전한 답")
                gpid = int(gp_file.read_text())
                self.assertTrue(_wait_until(lambda: not _pid_alive(gpid), timeout=2.0))

    def test_invalid_utf8_does_not_break_the_turn(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                cli = _write_exe(self.tmpdir / f"fake_{kind}_utf8.py", "import sys\nsys.stdout.buffer.write(b'ok \\xff\\n')\n")
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                bridge._run_turn(CHAT_ID, "x")
                self.assertIn("✅ 완료", tg.edits[-1][2])
                self.assertIn("ok", tg.sent_markdowns[-1][1])

    def test_aux_command_child_is_killed_on_timeout_and_shutdown(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                pid_file = self.tmpdir / f"{kind}_aux_pid"
                code = f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n"
                cli = _write_exe(self.tmpdir / f"fake_{kind}_aux.py", code)
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                bridge._run_subcommand(CHAT_ID, "models", timeout=1)
                self.assertIn("시간 초과", tg.sent_texts[-1][1])
                pid = int(pid_file.read_text())
                self.assertTrue(_wait_until(lambda: not _pid_alive(pid), timeout=2.0))

                pid_file.unlink()
                t = threading.Thread(target=bridge._run_subcommand, args=(CHAT_ID, "models", 20), daemon=True)
                t.start()
                self.assertTrue(_wait_until(lambda: pid_file.exists() and pid_file.read_text(), timeout=3.0))
                pid = int(pid_file.read_text())
                stopper = threading.Timer(0.3, lambda: setattr(bridge, "running", False))
                stopper.start()
                bridge.run()
                self.assertTrue(_wait_until(lambda: not _pid_alive(pid), timeout=2.0))
                t.join(timeout=3.0)

    def test_stop_between_popen_and_registration(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                cli = _write_exe(self.tmpdir / f"fake_{kind}_early.py", "import time\ntime.sleep(30)\n")
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                real_popen, pids = subprocess.Popen, []

                def popen(*a: Any, **kw: Any) -> Any:
                    p = real_popen(*a, **kw)
                    pids.append(p.pid)
                    self.assertTrue(bridge._stop_active())  # 아직 active_proc에 등록되기 전
                    return p

                with mock.patch.object(mod.subprocess, "Popen", popen):
                    t = threading.Thread(target=bridge._run_turn, args=(CHAT_ID, "x"), daemon=True)
                    t.start()
                    t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertTrue(_wait_until(lambda: not _pid_alive(pids[0]), timeout=2.0))
                self.assertIn("🛑 중단됨", tg.edits[-1][2])

    def test_review_of_reused_pid_is_ignored_and_verdict_shown(self) -> None:
        now = time.time()
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                rdir = self.tmpdir / f"rdir_reuse_{kind}"
                common = dict(pid=1, pid_start=1, state="done", started_at=now - 60, heartbeat=now, finished_at=now)
                _write_review_state(rdir, run_id="other", ancestors=[[500, 111]], **common)
                self.assertEqual(mod._read_matching_reviews(500, 222, rdir), [])
                _write_review_state(rdir, run_id="mine", ancestors=[[500, 222]], verdict="결함 있음", **common)
                recs = mod._read_matching_reviews(500, 222, rdir)
                self.assertEqual([r["run_id"] for r in recs], ["mine"])
                self.assertIn("판정: 결함 있음", mod._format_review_line(recs[0], now))

    def test_review_left_by_killed_wrapper_is_reaped_at_turn_end(self) -> None:
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                rdir = self.tmpdir / f"rdir_reap_{kind}"
                rdir.mkdir()
                pid_file = self.tmpdir / f"{kind}_reap_pid"
                ev = (
                    {"event": "result", "result": {"status": "SUCCESS", "result": "끝"}}
                    if kind == "agy"
                    else {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "끝"}]}}
                )
                # 리뷰 명령은 이미 KILL되어 없고(pid 999999), 그 agy만 새 세션에 남은 상황
                cli = _write_exe(
                    self.tmpdir / f"fake_{kind}_reap.py",
                    f"""
import json, os, subprocess, sys, time
def start(p):
    return int(open(f"/proc/{{p}}/stat").read().rsplit(")", 1)[1].split()[19])
c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
me = os.getpid()
rec = dict(v=1, run_id="k", pid=999999, pid_start=5, ancestors=[[me, start(me)]], child=[c.pid, start(c.pid)],
           state="reviewing", label="카본", model="m", started_at=time.time(), heartbeat=time.time())
open({str(rdir / "k.json")!r}, "w").write(json.dumps(rec))
open({str(pid_file)!r}, "w").write(str(c.pid))
print(json.dumps({ev!r}), flush=True)
""",
                )
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, rdir)
                bridge._run_turn(CHAT_ID, "x")
                pid = int(pid_file.read_text())
                self.assertTrue(_wait_until(lambda: not _pid_alive(pid), timeout=2.0))
                self.assertIn("❌ 리뷰 결과를 받지 못한 채 턴 종료", tg.edits[-1][2])

    def test_env_priority_and_empty_values(self) -> None:
        fake_bin = _write_exe(self.tmpdir / "fake_bin", "pass\n")
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                env_path = self.tmpdir / f"{kind}.env"
                file_tok = "987654321:ZYXWVUTSRQPONMLKJIHGFEDCBAabcdef"
                if kind == "agy":
                    env_path.write_text(
                        f"TG_BOT_TOKEN={file_tok}\n"
                        f"ALLOWED_USER_IDS={USER_ID}\n"
                        f"NODE_BIN={fake_bin}\n"
                        f"AGY_BIN={fake_bin}\n"
                        f"AGY_WORKDIR=\n"
                        f"AGY_TIMEOUT_SEC=\n"
                        f"AGY_MODEL=\n"
                        f"AGY_EFFORT=\n"
                        f"AGY_MODE=\n",
                        encoding="utf-8",
                    )
                else:
                    env_path.write_text(
                        f"TG_BOT_TOKEN={file_tok}\n"
                        f"ALLOWED_USER_IDS={USER_ID}\n"
                        f"PI_BIN={fake_bin}\n"
                        f"PI_WORKDIR=\n"
                        f"PI_TIMEOUT_SEC=\n"
                        f"PI_MODEL=\n"
                        f"PI_THINKING=\n",
                        encoding="utf-8",
                    )
                with mock.patch.dict(os.environ, {"TG_BOT_TOKEN": "111111111:SHOULDNOTWIN00000000000000000"}, clear=False):
                    cfg = mod.load_config(env_path)
                self.assertEqual(cfg["token"], file_tok)
                self.assertEqual(cfg["timeout_sec"], 1200)
                self.assertEqual(cfg["workdir"], str(Path.home()))
                self.assertEqual(cfg["model"], "")
                if kind == "agy":
                    self.assertEqual(cfg["effort"], "")
                    self.assertEqual(cfg["mode"], "")
                else:
                    self.assertEqual(cfg["thinking"], "")

                # Empty ALLOWED_USER_IDS must be rejected (fail-closed)
                bad_env = self.tmpdir / f"{kind}_bad.env"
                bad_env.write_text(f"TG_BOT_TOKEN={file_tok}\nALLOWED_USER_IDS=\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    mod.load_config(bad_env)

    def test_pi_at_and_dash_prompt(self) -> None:
        fake_bin = _write_exe(self.tmpdir / "fake_pi_cmd", "pass\n")
        bridge, _ = _make_bridge("pi", tg_pi_bridge, self.tmpdir, fake_bin, self.review_dir)
        cmd_at = bridge._build_cmd("@notes.md")
        idx = cmd_at.index("--")
        self.assertEqual(cmd_at[idx + 1], " @notes.md")

        cmd_dash = bridge._build_cmd("--help")
        idx2 = cmd_dash.index("--")
        self.assertEqual(cmd_dash[idx2 + 1], "--help")

    def test_model_command_rejects_dash_and_space(self) -> None:
        fake_bin = _write_exe(self.tmpdir / "fake_m_bin", "pass\n")
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, fake_bin, self.review_dir)
                bridge._handle_command(CHAT_ID, "/model valid-model")
                self.assertEqual(bridge.state["model"], "valid-model")
                bridge._handle_command(CHAT_ID, "/model -bad")
                self.assertEqual(bridge.state["model"], "valid-model")
                bridge._handle_command(CHAT_ID, "/model has space")
                self.assertEqual(bridge.state["model"], "valid-model")

    def test_flock_prevents_duplicate_instance_and_check_skips_lock(self) -> None:
        fake_bin = _write_exe(self.tmpdir / "fake_lk_bin", "pass\n")
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                env_path = self.tmpdir / f"{kind}_lk.env"
                state_path = self.tmpdir / f"{kind}_lk_state.json"
                if kind == "agy":
                    env_path.write_text(
                        f"TG_BOT_TOKEN={FAKE_TOKEN}\nALLOWED_USER_IDS={USER_ID}\n"
                        f"NODE_BIN={fake_bin}\nAGY_BIN={fake_bin}\nAGY_WORKDIR={self.tmpdir}\nSTATE_PATH={state_path}\n",
                        encoding="utf-8",
                    )
                else:
                    env_path.write_text(
                        f"TG_BOT_TOKEN={FAKE_TOKEN}\nALLOWED_USER_IDS={USER_ID}\n"
                        f"PI_BIN={fake_bin}\nPI_WORKDIR={self.tmpdir}\nSTATE_PATH={state_path}\n",
                        encoding="utf-8",
                    )
                b1, _ = _make_bridge(kind, mod, self.tmpdir, fake_bin, self.review_dir)
                b2, _ = _make_bridge(kind, mod, self.tmpdir, fake_bin, self.review_dir)
                b1.cfg["state_path"] = state_path
                b1.state_path = state_path
                b2.cfg["state_path"] = state_path
                b2.state_path = state_path
                fh = b1._acquire_instance_lock()
                try:
                    with self.assertRaises(RuntimeError):
                        b2._acquire_instance_lock()
                    with self.assertRaises(RuntimeError):  # run()도 같은 잠금을 거친다
                        b2.run()
                    # --check must NOT acquire the flock and must succeed.
                    rc = mod.main(["prog", "--env", str(env_path), "--check"])
                    self.assertEqual(rc, 0)
                finally:
                    fh.close()

    def test_empty_reply_handled(self) -> None:
        cli = _write_exe(self.tmpdir / "fake_empty.py", "pass\n")
        for kind, mod in BRIDGES:
            with self.subTest(bridge=kind):
                bridge, tg = _make_bridge(kind, mod, self.tmpdir, cli, self.review_dir)
                bridge._run_turn(CHAT_ID, "empty")
                if kind == "agy":  # agy는 늘 result를 낸다 — 없으면 완료가 아니다
                    self.assertIn("⚠️ 오류", tg.edits[-1][2])
                    self.assertIn("결과를 받지 못한 채", tg.sent_texts[-1][1])
                else:
                    self.assertIn("(빈 응답", tg.sent_markdowns[-1][1])


if __name__ == "__main__":
    unittest.main()

# gemini-edited: 2026-12-30 | Gemini Helium (High) | 두 브리지 공통·개별 요구사항 검증 단위 테스트 작성
