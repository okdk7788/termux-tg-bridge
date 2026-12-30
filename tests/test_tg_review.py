#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TG_REVIEW = REPO_ROOT / "tg_review" / "tg_review.py"

EXPECTED_STATE_KEYS = {
    "v",
    "run_id",
    "pid",
    "pid_start",
    "ancestors",
                "child",
    "state",
    "label",
    "model",
    "started_at",
    "heartbeat",
    "finished_at",
    "verdict",
    "defects",
    "error",
}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )


def _init_repo(path: Path, *, with_commit: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")
    if with_commit:
        (path / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        _git(path, "add", "app.py")
        _git(path, "commit", "-m", "init")
    return path


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        rp = stat_text.rfind(")")
        state = stat_text[rp + 2 :].split()[0]
        if state == "Z":
            return False
    except OSError:
        return False
    return True


def _wait_pid_dead(pid: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def _make_fake_agy(directory: Path, body: str) -> Path:
    script = directory / "fake_agy.py"
    script.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(body), encoding="utf-8")
    os.chmod(script, 0o755)
    return script


class TestTgReview(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="tg_review_test_")
        self.tmp = Path(self._tmp.name)
        self.repo = _init_repo(self.tmp / "repo")
        self.state_dir = self.tmp / "state"
        self.fake_dir = self.tmp / "fake"
        self.fake_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _base_env(self, fake_agy: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["TG_REVIEW_AGY"] = f"{sys.executable} {fake_agy}"
        env["TG_REVIEW_STATE_DIR"] = str(self.state_dir)
        env["TG_REVIEW_TIMEOUT_GRACE"] = "0.2"
        env["TG_REVIEW_TERM_GRACE"] = "0.2"
        env["TG_REVIEW_HEARTBEAT_SEC"] = "0.1"
        return env

    def _run_review(
        self,
        args: list[str],
        fake_agy: Path,
        *,
        timeout: float = 15.0,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(TG_REVIEW), *args],
            env=self._base_env(fake_agy),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )

    def _load_single_state(self) -> dict:
        files = sorted(self.state_dir.glob("*.json"))
        self.assertEqual(len(files), 1, f"상태 파일 1개 기대, 실제: {files}")
        mode = stat.S_IMODE(files[0].stat().st_mode)
        self.assertEqual(mode, 0o600)
        dir_mode = stat.S_IMODE(self.state_dir.stat().st_mode)
        self.assertEqual(dir_mode, 0o700)
        return json.loads(files[0].read_text(encoding="utf-8"))

    def test_normal_defects_and_contract(self) -> None:
        record = self.tmp / "in.json"
        (self.repo / "app.py").write_text("def greet():\n    return 'bye'\n", encoding="utf-8")
        fake = _make_fake_agy(
            self.fake_dir,
            f"""
            import json, sys
            from pathlib import Path
            raw = sys.stdin.readline()
            Path({str(record)!r}).write_text(json.dumps({{"argv": sys.argv[1:], "stdin": json.loads(raw)}}, ensure_ascii=False), encoding="utf-8")
            body = (
                "[reviewer] 판정: 결함 있음\\n"
                "## 결함\\n"
                "1. app.py:2 — 반환값 변경 — 호출자 기대 불일치\\n"
                "2. app.py:1 — 주석 누락 — 의미 불명확\\n"
                "## 완료 기준 대조\\n"
                "- 동작 유지 → 미충족 (반환값 변경)\\n"
                "## 확인 못 함\\n"
                "- 호출자 없음\\n"
            )
            print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "agent_response", "text_delta": body}}}}, ensure_ascii=False), flush=True)
            print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "result": body}}}}, ensure_ascii=False), flush=True)
            """,
        )
        res = self._run_review([str(self.repo), "기존 반환값 유지"], fake)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertTrue(res.stdout.startswith("[reviewer] 판정: 결함 있음"))
        self.assertNotIn("[tg-review]", res.stdout)
        self.assertIn("gemini-4-carbon-high", res.stderr)
        self.assertIn("걸린 시간", res.stderr)
        self.assertIn("뺀 파일", res.stderr)

        captured = json.loads(record.read_text(encoding="utf-8"))
        argv = captured["argv"]
        self.assertIn("-p", argv)
        self.assertEqual(argv[argv.index("-p") + 1], "")
        self.assertEqual(argv[argv.index("--input-format") + 1], "stream-json")
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertEqual(argv[argv.index("--agent") + 1], "reviewer")
        self.assertEqual(argv[argv.index("--print-timeout") + 1], "900s")
        self.assertEqual(captured["stdin"]["event"], "user")
        self.assertEqual(captured["stdin"]["message"]["role"], "user")
        self.assertIn("기존 반환값 유지", captured["stdin"]["message"]["content"])
        self.assertIn("bye", captured["stdin"]["message"]["content"])

        st = self._load_single_state()
        self.assertEqual(set(st.keys()), EXPECTED_STATE_KEYS)
        self.assertEqual(st["v"], 1)
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["label"], "카본")
        self.assertEqual(st["model"], "gemini-4-carbon-high")
        self.assertEqual(st["verdict"], "결함 있음")
        self.assertEqual(st["defects"], 2)
        self.assertIsNone(st["error"])
        self.assertIsInstance(st["finished_at"], float)
        self.assertIsInstance(st["ancestors"], list)
        self.assertGreater(len(st["ancestors"]), 0)
        self.assertEqual(st["run_id"], f"{st['pid']}-{st['pid_start']}")

    def test_normal_no_defects_and_uncountable_defects(self) -> None:
        (self.repo / "app.py").write_text("def greet():\n    return 'hi!'\n", encoding="utf-8")
        fake_zero = _make_fake_agy(
            self.fake_dir,
            """
            import json, sys
            sys.stdin.read()
            body = "[reviewer] 판정: 결함 없음\\n## 결함\\n없음\\n## 완료 기준 대조\\n- 확인 → 충족\\n## 확인 못 함\\n- 없음\\n"
            print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "result": body}}, ensure_ascii=False), flush=True)
            """,
        )
        res = self._run_review([str(self.repo), "기준"], fake_zero)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        st = self._load_single_state()
        self.assertEqual(st["verdict"], "결함 없음")
        self.assertEqual(st["defects"], 0)

        # 상태 폴더 정리 후 셀 수 없는 결함 본문 검증
        for f in self.state_dir.glob("*.json"):
            f.unlink()
        fake_null = _make_fake_agy(
            self.fake_dir,
            """
            import json, sys
            sys.stdin.read()
            body = "[reviewer] 판정: 결함 있음\\n## 결함\\n```\\n1. 코드 안 가짜\\n```\\n서술형 결함 설명\\n## 완료 기준 대조\\n- 기준 → 미충족\\n"
            print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "result": body}}, ensure_ascii=False), flush=True)
            """,
        )
        res2 = self._run_review([str(self.repo), "기준"], fake_null)
        self.assertEqual(res2.returncode, 0, msg=res2.stderr)
        st2 = self._load_single_state()
        self.assertEqual(st2["verdict"], "결함 있음")
        self.assertIsNone(st2["defects"])

    def test_missing_marker_fails_with_4(self) -> None:
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        fake = _make_fake_agy(
            self.fake_dir,
            """
            import json, sys
            sys.stdin.read()
            body = "표지 없는 응답입니다."
            print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "result": body}}, ensure_ascii=False), flush=True)
            """,
        )
        res = self._run_review([str(self.repo), "기준"], fake)
        self.assertEqual(res.returncode, 4)
        self.assertEqual(res.stdout, "")
        self.assertIn("미완 리뷰", res.stderr)
        self.assertIn("표지 없는 응답", res.stderr)
        st = self._load_single_state()
        self.assertEqual(st["state"], "failed")
        self.assertTrue(st["error"])

    def test_missing_verdict_fails_with_4(self) -> None:
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        fake = _make_fake_agy(
            self.fake_dir,
            """
            import json, sys
            sys.stdin.read()
            body = "[reviewer] 판정 줄 없음\\n## 결함\\n없음\\n"
            print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "result": body}}, ensure_ascii=False), flush=True)
            """,
        )
        res = self._run_review([str(self.repo), "기준"], fake)
        self.assertEqual(res.returncode, 4)
        self.assertEqual(res.stdout, "")
        self.assertIn("미완 리뷰", res.stderr)
        st = self._load_single_state()
        self.assertEqual(st["state"], "failed")
        self.assertIn("판정", st["error"])

    def test_non_success_status_fails_with_4(self) -> None:
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        fake = _make_fake_agy(
            self.fake_dir,
            """
            import json, sys
            sys.stdin.read()
            body = "[reviewer] 판정: 결함 없음\\n## 결함\\n없음\\n## 완료 기준 대조\\n- 충족\\n"
            print(json.dumps({"event": "result", "result": {"status": "ERROR", "result": body, "error": "boom"}}, ensure_ascii=False), flush=True)
            """,
        )
        res = self._run_review([str(self.repo), "기준"], fake)
        self.assertEqual(res.returncode, 4)
        self.assertEqual(res.stdout, "")
        self.assertIn("미완 리뷰", res.stderr)
        st = self._load_single_state()
        self.assertEqual(st["state"], "failed")
        self.assertIn("SUCCESS", st["error"])

    def test_agy_own_print_timeout_is_reported_as_timeout(self) -> None:
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        fake = _make_fake_agy(
            self.fake_dir,
            """
            import sys
            sys.stdin.read()
            print("error: print timeout after 3m0s with the turn still in progress; the response is partial", file=sys.stderr)
            sys.exit(3)
            """,
        )
        res = self._run_review([str(self.repo), "기준"], fake)
        self.assertEqual(res.returncode, 124)
        self.assertEqual(res.stdout, "")
        self.assertIn("시간 초과", self._load_single_state()["error"])

    def test_truncated_stream_fails_with_4(self) -> None:
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        fake = _make_fake_agy(
            self.fake_dir,
            """
            import json, sys
            sys.stdin.read()
            print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "[reviewer] 판정: 결함 있음\\n부분 본문"}}, ensure_ascii=False), flush=True)
            sys.stdout.write('{"event":"res')
            sys.stdout.flush()
            """,
        )
        res = self._run_review([str(self.repo), "기준"], fake)
        self.assertEqual(res.returncode, 4)
        self.assertEqual(res.stdout, "")
        self.assertIn("미완 리뷰", res.stderr)
        self.assertIn("부분 본문", res.stderr)
        st = self._load_single_state()
        self.assertEqual(st["state"], "failed")

    def test_timeout_kills_process_group(self) -> None:
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        pid_file = self.tmp / "grandchild.pid"
        fake = _make_fake_agy(
            self.fake_dir,
            f"""
            import json, signal, subprocess, sys, time
            from pathlib import Path
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            gc = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
            Path({str(pid_file)!r}).write_text(str(gc.pid), encoding="utf-8")
            print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "agent_response", "text_delta": "[reviewer] 판정: 결함 있음\\n중간 조각"}}}}, ensure_ascii=False), flush=True)
            sys.stdin.read()
            time.sleep(60)
            """,
        )
        res = self._run_review([str(self.repo), "기준", "--timeout", "0.4"], fake, timeout=10.0)
        self.assertEqual(res.returncode, 124)
        self.assertEqual(res.stdout, "")
        self.assertIn("미완 리뷰", res.stderr)
        self.assertIn("중간 조각", res.stderr)
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_pid_dead(gc_pid), f"손자 프로세스 {gc_pid}가 남아 있음")
        st = self._load_single_state()
        self.assertEqual(st["state"], "failed")
        self.assertIn("시간 초과", st["error"])

    def test_sigterm_kills_process_group(self) -> None:
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        pid_file = self.tmp / "sig_gc.pid"
        ready_file = self.tmp / "ready"
        fake = _make_fake_agy(
            self.fake_dir,
            f"""
            import signal, subprocess, sys, time
            from pathlib import Path
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            gc = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
            Path({str(pid_file)!r}).write_text(str(gc.pid), encoding="utf-8")
            Path({str(ready_file)!r}).write_text("ok", encoding="utf-8")
            sys.stdin.read()
            time.sleep(60)
            """,
        )
        proc = subprocess.Popen(
            [sys.executable, str(TG_REVIEW), str(self.repo), "기준", "--timeout", "30"],
            env=self._base_env(fake),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready_file.exists(), "가짜 agy 준비 신호 없음")
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=10.0)
        self.assertEqual(proc.returncode, 143, msg=err)
        self.assertEqual(out, "")
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_pid_dead(gc_pid), f"손자 프로세스 {gc_pid}가 남아 있음")
        st = self._load_single_state()
        self.assertEqual(st["state"], "failed")

    def test_grandchild_holding_stdout_does_not_hang(self) -> None:
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        pid_file = self.tmp / "hold_gc.pid"
        fake = _make_fake_agy(
            self.fake_dir,
            f"""
            import json, subprocess, sys
            from pathlib import Path
            sys.stdin.read()
            gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            Path({str(pid_file)!r}).write_text(str(gc.pid), encoding="utf-8")
            body = "[reviewer] 판정: 결함 없음\\n## 결함\\n없음\\n## 완료 기준 대조\\n- 충족\\n"
            print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "result": body}}}}, ensure_ascii=False), flush=True)
            """,
        )
        t0 = time.monotonic()
        res = self._run_review([str(self.repo), "기준", "--timeout", "20"], fake, timeout=10.0)
        self.assertLess(time.monotonic() - t0, 6.0)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_pid_dead(gc_pid), f"손자 프로세스 {gc_pid}가 남아 있음")

    def test_empty_changes_and_bad_args(self) -> None:
        fake = _make_fake_agy(self.fake_dir, "import sys; sys.exit(9)")
        # 변경 없음 -> 3
        res = self._run_review([str(self.repo), "기준"], fake)
        self.assertEqual(res.returncode, 3)
        self.assertEqual(res.stdout, "")
        # 빈 완료 기준 -> 2
        res2 = self._run_review([str(self.repo), "   "], fake)
        self.assertEqual(res2.returncode, 2)
        # 잘못된 --path -> 2
        res3 = self._run_review([str(self.repo), "기준", "--path", "../escape"], fake)
        self.assertEqual(res3.returncode, 2)
        # --base 와 --all 동시 -> 2
        res4 = self._run_review([str(self.repo), "기준", "--base", "HEAD", "--all"], fake)
        self.assertEqual(res4.returncode, 2)
        # 상대경로 저장소 -> 2
        res5 = self._run_review(["relative/path", "기준"], fake)
        self.assertEqual(res5.returncode, 2)

    def test_commitless_repo_default_and_all(self) -> None:
        empty_repo = _init_repo(self.tmp / "empty_repo", with_commit=False)
        record = self.tmp / "empty_in.json"
        fake = _make_fake_agy(
            self.fake_dir,
            f"""
            import json, sys
            from pathlib import Path
            Path({str(record)!r}).write_text(sys.stdin.readline(), encoding="utf-8")
            body = "[reviewer] 판정: 결함 없음\\n## 결함\\n없음\\n## 완료 기준 대조\\n- 충족\\n"
            print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "result": body}}}}, ensure_ascii=False), flush=True)
            """,
        )
        # 파일 없음 -> --all / 기본 모두 3
        self.assertEqual(self._run_review([str(empty_repo), "기준"], fake).returncode, 3)
        self.assertEqual(self._run_review([str(empty_repo), "기준", "--all"], fake).returncode, 3)

        # staged + untracked
        (empty_repo / "staged.py").write_text("line1\nline2\n", encoding="utf-8")
        _git(empty_repo, "add", "staged.py")
        (empty_repo / "untracked.py").write_text("hello = 1\n", encoding="utf-8")

        res_def = self._run_review([str(empty_repo), "기준"], fake)
        self.assertEqual(res_def.returncode, 0, msg=res_def.stderr)
        p_def = json.loads(record.read_text(encoding="utf-8"))["message"]["content"]
        self.assertIn("staged.py", p_def)
        self.assertIn("untracked.py", p_def)

        res_all = self._run_review([str(empty_repo), "기준", "--all"], fake)
        self.assertEqual(res_all.returncode, 0, msg=res_all.stderr)
        p_all = json.loads(record.read_text(encoding="utf-8"))["message"]["content"]
        self.assertIn("1: line1", p_all)
        self.assertIn("2: line2", p_all)
        self.assertNotIn("untracked.py", p_all)

    def test_base_and_path_filter(self) -> None:
        (self.repo / "a.py").write_text("a = 1\n", encoding="utf-8")
        (self.repo / "b.py").write_text("b = 1\n", encoding="utf-8")
        _git(self.repo, "add", "a.py", "b.py")
        _git(self.repo, "commit", "-m", "second")

        record = self.tmp / "bp_in.json"
        fake = _make_fake_agy(
            self.fake_dir,
            f"""
            import json, sys
            from pathlib import Path
            Path({str(record)!r}).write_text(sys.stdin.readline(), encoding="utf-8")
            body = "[reviewer] 판정: 결함 없음\\n## 결함\\n없음\\n## 완료 기준 대조\\n- 충족\\n"
            print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "result": body}}}}, ensure_ascii=False), flush=True)
            """,
        )
        res = self._run_review(
            [str(self.repo), "기준", "--base", "HEAD~1", "--path", "a.py"], fake
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        prompt = json.loads(record.read_text(encoding="utf-8"))["message"]["content"]
        self.assertIn("a.py", prompt)
        self.assertNotIn("b = 1", prompt)

    def test_size_limit_returns_5_without_calling_agy(self) -> None:
        called = self.tmp / "called"
        (self.repo / "big.txt").write_text("A" * 181_000, encoding="utf-8")
        fake = _make_fake_agy(
            self.fake_dir,
            f"from pathlib import Path; Path({str(called)!r}).write_text('yes')",
        )
        res = self._run_review([str(self.repo), "기준"], fake)
        self.assertEqual(res.returncode, 5)
        self.assertEqual(res.stdout, "")
        self.assertIn("--path", res.stderr)
        self.assertFalse(called.exists())

    def test_secrets_symlinks_binaries_and_token_redaction(self) -> None:
        outside = self.tmp / "outside_secret.txt"
        outside.write_text("OUTSIDE_SECRET_VALUE", encoding="utf-8")
        tok = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg"

        # 추적 중인 .env 와 심볼릭 링크까지 포함
        (self.repo / ".env").write_text("SECRET_ENV=111\n", encoding="utf-8")
        (self.repo / ".env.local").write_text("SECRET_LOCAL=222\n", encoding="utf-8")
        (self.repo / "server.pem").write_text("PEM_PRIVATE_KEY\n", encoding="utf-8")
        (self.repo / "id_ed25519").write_text("SSH_PRIVATE_KEY\n", encoding="utf-8")
        (self.repo / "data.bin").write_bytes(b"hello\x00world\x01\x02")
        os.symlink(str(outside), str(self.repo / "link_out.txt"))
        (self.repo / ".env.example").write_text(f"BOT_TOKEN={tok}\n", encoding="utf-8")
        (self.repo / "ok.py").write_text("x = 42\n", encoding="utf-8")
        _git(self.repo, "add", ".env", "link_out.txt", ".env.example", "ok.py")
        _git(self.repo, "commit", "-m", "add secrets")

        # diff 모드에서도 비밀 변경 및 미추적 심볼릭 링크가 걸러지는지 확인
        (self.repo / ".env").write_text("SECRET_ENV=CHANGED\n", encoding="utf-8")
        (self.repo / ".env.example").write_text(f"BOT_TOKEN={tok}\nDEBUG=1\n", encoding="utf-8")
        os.symlink(str(outside), str(self.repo / "link_untracked.txt"))

        record = self.tmp / "sec_in.json"
        fake = _make_fake_agy(
            self.fake_dir,
            f"""
            import json, sys
            from pathlib import Path
            Path({str(record)!r}).write_text(sys.stdin.readline(), encoding="utf-8")
            body = "[reviewer] 판정: 결함 없음\\n## 결함\\n없음\\n## 완료 기준 대조\\n- 충족\\n"
            print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "result": body}}}}, ensure_ascii=False), flush=True)
            """,
        )

        # diff 모드 검증
        res_diff = self._run_review([str(self.repo), "기준"], fake)
        self.assertEqual(res_diff.returncode, 0, msg=res_diff.stderr)
        prompt_d = json.loads(record.read_text(encoding="utf-8"))["message"]["content"]
        for bad_val in ("SECRET_ENV=CHANGED", "SECRET_LOCAL", "PEM_PRIVATE_KEY", "SSH_PRIVATE_KEY", "OUTSIDE_SECRET_VALUE", tok):
            self.assertNotIn(bad_val, prompt_d)
        self.assertIn("<TG_BOT_TOKEN>", prompt_d)
        self.assertIn(".env.example", prompt_d)
        for excluded_name in (".env", ".env.local", "server.pem", "id_ed25519", "data.bin", "link_untracked.txt"):
            self.assertIn(excluded_name, prompt_d)
            self.assertIn(excluded_name, res_diff.stderr)

        # --all 모드에서도 추적 중인 .env 와 심볼릭 링크가 빠지고 토큰은 가려져야 한다
        res_all = self._run_review([str(self.repo), "기준", "--all"], fake)
        self.assertEqual(res_all.returncode, 0, msg=res_all.stderr)
        prompt_a = json.loads(record.read_text(encoding="utf-8"))["message"]["content"]
        for bad_val in ("SECRET_ENV", "OUTSIDE_SECRET_VALUE", tok):
            self.assertNotIn(bad_val, prompt_a)
        self.assertIn("<TG_BOT_TOKEN>", prompt_a)
        self.assertIn("ok.py", prompt_a)
        self.assertIn(".env", prompt_a)
        self.assertIn("link_out.txt", prompt_a)
        self.assertIn(".env", res_all.stderr)
        self.assertIn("link_out.txt", res_all.stderr)

    def _fake_with_body(self, body: str, *, before: str = "", record: Path | None = None) -> Path:
        code = "import json, sys\nfrom pathlib import Path\nline = sys.stdin.readline()\n"
        if record is not None:
            code += f"Path({str(record)!r}).write_text(line, encoding='utf-8')\n"
        code += before
        code += f"print(json.dumps({{'event': 'result', 'result': {{'status': 'SUCCESS', 'result': {body!r}}}}}), flush=True)\n"
        return _make_fake_agy(self.fake_dir, code)

    def test_incomplete_or_contradictory_answers_fail_with_4(self) -> None:
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        bodies = {
            "절 없음": "[reviewer] 판정: 결함 있음\n## 결함\n1. new.py:1 — 끊긴 답",
            "제목 뒤에서 끊김": "[reviewer] 판정: 결함 있음\n## 결함\n1. new.py:1 — 결함\n## 완료 기준 대조\n",
            "결함 절이 빔": "[reviewer] 판정: 결함 있음\n## 결함\n\n## 완료 기준 대조\n- 충족\n",
            "형식 예시 그대로": "[reviewer] 판정: 결함 있음 | 결함 없음\n## 결함\n없음\n## 완료 기준 대조\n- 충족\n",
            "판정과 목록 모순": "[reviewer] 판정: 결함 없음\n## 결함\n1. new.py:1 — 결함\n## 완료 기준 대조\n- 충족\n",
        }
        for name, body in bodies.items():
            with self.subTest(name):
                for old in self.state_dir.glob("*.json"):
                    old.unlink()
                res = self._run_review([str(self.repo), "기준"], self._fake_with_body(body))
                self.assertEqual(res.returncode, 4, msg=res.stderr)
                self.assertEqual(res.stdout, "")
                self.assertEqual(self._load_single_state()["state"], "failed")

    def test_glob_like_paths_are_literal(self) -> None:
        (self.repo / "app" / "[id]").mkdir(parents=True)
        (self.repo / "app" / "[id]" / "page.tsx").write_text("before\n", encoding="utf-8")
        (self.repo / "*").write_text("star\n", encoding="utf-8")
        (self.repo / "prod.env").write_text("K=1\n", encoding="utf-8")
        (self.repo / "id_utils.py").write_text("u = 1\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "globs")
        (self.repo / "app" / "[id]" / "page.tsx").write_text("PAGE_CHANGED\n", encoding="utf-8")
        (self.repo / "*").write_text("STAR_CHANGED\n", encoding="utf-8")
        (self.repo / "prod.env").write_text("PROD_SECRET\n", encoding="utf-8")
        (self.repo / "id_utils.py").write_text("UTILS_CHANGED\n", encoding="utf-8")
        record = self.tmp / "glob_in.json"
        body = "[reviewer] 판정: 결함 없음\n## 결함\n없음\n## 완료 기준 대조\n- 충족\n"
        res = self._run_review([str(self.repo), "기준"], self._fake_with_body(body, record=record))
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        prompt = json.loads(record.read_text(encoding="utf-8"))["message"]["content"]
        for want in ("PAGE_CHANGED", "STAR_CHANGED", "UTILS_CHANGED"):
            self.assertIn(want, prompt)
        self.assertNotIn("PROD_SECRET", prompt)

    def test_unread_input_is_not_a_success(self) -> None:
        (self.repo / "big.txt").write_text("A" * 160_000, encoding="utf-8")
        body = "[reviewer] 판정: 결함 없음\n## 결함\n없음\n## 완료 기준 대조\n- 충족\n"
        fake = _make_fake_agy(
            self.fake_dir,
            "import json, os\nos.read(0, 100)\nos.close(0)\n"
            f"print(json.dumps({{'event': 'result', 'result': {{'status': 'SUCCESS', 'result': {body!r}}}}}), flush=True)\n",
        )
        res = self._run_review([str(self.repo), "기준"], fake)
        self.assertEqual(res.returncode, 4, msg=res.stderr)
        self.assertEqual(self._load_single_state()["state"], "failed")

    def test_more_secret_names_and_file_turned_into_secret_folder(self) -> None:
        (self.repo / "config").write_text("PLAIN_CONFIG=1\nsame line\nsame line 2\n", encoding="utf-8")
        _git(self.repo, "add", "config")
        _git(self.repo, "commit", "-m", "config file")
        (self.repo / "config").unlink()
        (self.repo / "config").mkdir()
        (self.repo / "config" / ".env").write_text("SECRET_VALUE_config\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        names = ["env", "prod.env", "server.key", "key.p12", "credentials.json", ".netrc", ".npmrc", ".env.d/x"]
        for i, name in enumerate(names):
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"SECRET_VALUE_{i}\n", encoding="utf-8")
        (self.repo / "ok.py").write_text("url = 'bot123456789%3AABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg'\n", encoding="utf-8")
        record = self.tmp / "names_in.json"
        body = "[reviewer] 판정: 결함 없음\n## 결함\n없음\n## 완료 기준 대조\n- 충족\n"
        res = self._run_review([str(self.repo), "기준"], self._fake_with_body(body, record=record))
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        prompt = json.loads(record.read_text(encoding="utf-8"))["message"]["content"]
        self.assertIn("ok.py", prompt)
        self.assertNotIn("SECRET_VALUE", prompt)
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ", prompt)

    def test_secret_renamed_away_and_file_with_folder_name(self) -> None:
        (self.repo / "config").mkdir()
        (self.repo / "config" / ".env").write_text("SECRET_VALUE_1\nSECRET_VALUE_2\nSECRET_VALUE_3\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "secret folder")
        _git(self.repo, "mv", "config/.env", "moved.txt")
        if (self.repo / "config").is_dir():
            (self.repo / "config").rmdir()
        (self.repo / "config").write_text("plain\n", encoding="utf-8")
        (self.repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        record = self.tmp / "ren_in.json"
        body = "[reviewer] 판정: 결함 없음\n## 결함\n없음\n## 완료 기준 대조\n- 충족\n"
        res = self._run_review([str(self.repo), "기준"], self._fake_with_body(body, record=record))
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertNotIn("SECRET_VALUE", record.read_text(encoding="utf-8"))

    def test_wrong_path_is_reported(self) -> None:
        (self.repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
        fake = _make_fake_agy(self.fake_dir, "import sys; sys.exit(9)")
        for extra in ([], ["--all"]):
            res = self._run_review([str(self.repo), "기준", "--path", "ok.py", "--path", "no_such", *extra], fake)
            self.assertEqual(res.returncode, 2, msg=res.stderr)
            self.assertIn("no_such", res.stderr)

    def test_agy_failure_signals_are_not_success(self) -> None:
        (self.repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
        body = "[reviewer] 판정: 결함 없음\n## 결함\n없음\n## 완료 기준 대조\n- 충족\n"
        good = {"event": "result", "result": {"status": "SUCCESS", "result": body}}
        cases = {
            "종료 코드": f"print(json.dumps({good!r}), flush=True)\nsys.exit(7)\n",
            "result.error": f"print(json.dumps({{'event': 'result', 'result': {{'status': 'SUCCESS', 'error': 'quota', 'result': {body!r}}}}}), flush=True)\n",
            "잘못된 result": f"print(json.dumps({good!r}), flush=True)\nprint(json.dumps({{'event': 'result', 'result': 'x'}}), flush=True)\n",
        }
        for name, code in cases.items():
            with self.subTest(name):
                fake = _make_fake_agy(self.fake_dir, "import json, sys\nsys.stdin.read()\n" + code)
                res = self._run_review([str(self.repo), "기준"], fake)
                self.assertEqual(res.returncode, 4, msg=res.stderr)
                self.assertEqual(res.stdout, "")

    def test_agy_with_missing_shebang_interpreter(self) -> None:
        (self.repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
        bindir = self.tmp / "bin"
        bindir.mkdir()
        os.symlink(sys.executable, bindir / "fakenode")
        body = "[reviewer] 판정: 결함 없음\n## 결함\n없음\n## 완료 기준 대조\n- 충족\n"
        fake = self._fake_with_body(body)
        text = fake.read_text(encoding="utf-8").split("\n", 1)[1]
        agy = bindir / "agy"
        agy.write_text("#!/no/such/bin/env fakenode\n" + text, encoding="utf-8")
        agy.chmod(0o755)
        env = self._base_env(fake)
        del env["TG_REVIEW_AGY"]
        env["PATH"] = f"{bindir}{os.pathsep}{env['PATH']}"
        res = subprocess.run([sys.executable, str(TG_REVIEW), str(self.repo), "기준"], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_only_secret_changed_returns_3(self) -> None:
        (self.repo / ".env").write_text("KEY=VAL\n", encoding="utf-8")
        fake = _make_fake_agy(self.fake_dir, "import sys; sys.exit(9)")
        res = self._run_review([str(self.repo), "기준"], fake)
        self.assertEqual(res.returncode, 3)
        self.assertIn(".env", res.stderr)

    def test_large_prompt_no_deadlock(self) -> None:
        # 165KB 입력과 동시 stdout 출력이 서로 막히지 않아야 한다.
        (self.repo / "large.txt").write_text(("x" * 99 + "\n") * 1650, encoding="utf-8")
        fake = _make_fake_agy(
            self.fake_dir,
            """
            import json, sys
            # stdin을 읽기 전에 stdout으로 큰 출력을 먼저 쏟아낸다.
            for i in range(40):
                print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": ("[reviewer] 판정: 결함 없음\\n" if i == 0 else "가" * 1000 + "\\n")}}, ensure_ascii=False), flush=True)
            data = sys.stdin.read()
            assert len(data) > 140000
            body = "[reviewer] 판정: 결함 없음\\n## 결함\\n없음\\n## 완료 기준 대조\\n- 충족\\n"
            print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "result": body}}, ensure_ascii=False), flush=True)
            """,
        )
        res = self._run_review([str(self.repo), "기준"], fake, timeout=15.0)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertTrue(res.stdout.startswith("[reviewer] 판정: 결함 없음"))

    def test_stale_state_cleanup_and_early_verdict(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        old_file = self.state_dir / "old-1.json"
        fresh_file = self.state_dir / "fresh-2.json"
        old_file.write_text("{}", encoding="utf-8")
        fresh_file.write_text("{}", encoding="utf-8")
        old_ts = time.time() - 90_000
        os.utime(old_file, (old_ts, old_ts))

        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        go_file = self.tmp / "go"
        fake = _make_fake_agy(
            self.fake_dir,
            f"""
            import json, sys, time
            from pathlib import Path
            sys.stdin.read()
            print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "agent_response", "text_delta": "[reviewer] 판정: 결함 있음\\n"}}}}, ensure_ascii=False), flush=True)
            deadline = time.monotonic() + 5.0
            while not Path({str(go_file)!r}).exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            body = "[reviewer] 판정: 결함 있음\\n## 결함\\n1. new.py:1 — 테스트 — 설명\\n## 완료 기준 대조\\n- 미충족\\n"
            print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "result": body}}}}, ensure_ascii=False), flush=True)
            """,
        )
        proc = subprocess.Popen(
            [sys.executable, str(TG_REVIEW), str(self.repo), "기준"],
            env=self._base_env(fake),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            seen_writing = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                for f in self.state_dir.glob("*.json"):
                    if f.name == "fresh-2.json":
                        continue
                    try:
                        d = json.loads(f.read_text(encoding="utf-8"))
                    except json.JSONDecodeError:
                        continue
                    if d.get("state") == "writing" and d.get("verdict") == "결함 있음":
                        seen_writing = True
                        break
                if seen_writing:
                    break
                time.sleep(0.02)
            go_file.write_text("ok", encoding="utf-8")
            out, err = proc.communicate(timeout=10.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        self.assertTrue(seen_writing, "writing 중 판정 조기 기록을 관찰하지 못함")
        self.assertEqual(proc.returncode, 0, msg=err)
        self.assertTrue(out.startswith("[reviewer] 판정: 결함 있음"))
        self.assertFalse(old_file.exists(), "24시간 지난 상태 파일이 남아 있음")
        self.assertTrue(fresh_file.exists(), "최근 상태 파일이 잘못 삭제됨")


if __name__ == "__main__":
    unittest.main()

# gemini-edited: 2026-12-30 | Gemini Helium (High) | tg_review.py 단위 시험 신규 작성
