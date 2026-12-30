from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _wait_until(pred, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="ignore")
            state = raw.rsplit(") ", 1)[1].split(" ", 1)[0]
            if state in ("Z", "X"):
                return False
        except OSError:
            return False
    return True


def _read_text(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _parse_started_pids(events_path: Path) -> list[int]:
    pids: list[int] = []
    for line in _read_text(events_path).splitlines():
        if line.startswith("started "):
            pids.append(int(line.split()[1]))
    return pids


class _WatchTestsMixin:
    BRIDGE_DIR: str
    WATCH_SCRIPT: str
    BRIDGE_SCRIPT: str

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.state_dir = self.home / ".local" / "state" / self.BRIDGE_DIR
        self.bin_dir = self.home / ".local" / "bin"
        self.cfg_dir = self.home / ".config" / self.BRIDGE_DIR
        self.state_dir.mkdir(parents=True)
        self.bin_dir.mkdir(parents=True)
        self.cfg_dir.mkdir(parents=True)

        self.bridge_path = self.bin_dir / self.BRIDGE_SCRIPT
        self.env_path = self.cfg_dir / "env"
        self.log_path = self.state_dir / "bridge.log"
        self.lock_path = self.state_dir / "watch.lock"
        self.events_path = self.home / "events.log"
        self.watch_path = REPO_ROOT / self.BRIDGE_DIR / self.WATCH_SCRIPT

        self.env_path.write_text("TG_BOT_TOKEN=dummy\n", encoding="utf-8")
        self._procs: list[subprocess.Popen] = []

    def tearDown(self) -> None:
        pids = _parse_started_pids(self.events_path)
        for proc in self._procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    proc.wait(timeout=1.5)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
        for pid in pids:
            if _pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        self._tmp.cleanup()

    def _write_fake_bridge(self, body: str) -> None:
        self.bridge_path.write_text(body, encoding="utf-8")

    def _start_watcher(self, grace: str = "0.4", delay: str = "0.3") -> subprocess.Popen:
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["WATCH_STOP_GRACE_SEC"] = grace
        env["WATCH_RESTART_DELAY_SEC"] = delay
        env["EVENTS_FILE"] = str(self.events_path)
        proc = subprocess.Popen(
            ["bash", str(self.watch_path)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._procs.append(proc)
        return proc

    def test_watcher_term_stops_python_and_watcher(self) -> None:
        self._write_fake_bridge(
            "import os, signal, sys, time\n"
            "ef = os.environ['EVENTS_FILE']\n"
            "def log(m):\n"
            "    with open(ef, 'a', encoding='utf-8') as f:\n"
            "        f.write(m + '\\n')\n"
            "def on_term(signum, frame):\n"
            "    log(f'got_term {os.getpid()}')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "log(f'started {os.getpid()}')\n"
            "while True:\n"
            "    time.sleep(0.5)\n"
        )
        proc = self._start_watcher(grace="1.0", delay="0.3")
        self.assertTrue(_wait_until(lambda: len(_parse_started_pids(self.events_path)) >= 1))
        child_pid = _parse_started_pids(self.events_path)[0]

        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            self.fail("watcher did not exit after SIGTERM")

        self.assertTrue(_wait_until(lambda: not _pid_alive(child_pid), timeout=1.0))
        events = _read_text(self.events_path)
        self.assertIn(f"got_term {child_pid}", events)

    def test_watcher_hup_stops_python_and_watcher(self) -> None:
        self._write_fake_bridge(
            "import os, signal, sys, time\n"
            "ef = os.environ['EVENTS_FILE']\n"
            "def log(m):\n"
            "    with open(ef, 'a', encoding='utf-8') as f:\n"
            "        f.write(m + '\\n')\n"
            "def on_term(signum, frame):\n"
            "    log(f'got_term {os.getpid()}')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "log(f'started {os.getpid()}')\n"
            "while True:\n"
            "    time.sleep(0.5)\n"
        )
        proc = self._start_watcher(grace="1.0", delay="0.3")
        self.assertTrue(_wait_until(lambda: len(_parse_started_pids(self.events_path)) >= 1))
        child_pid = _parse_started_pids(self.events_path)[0]

        proc.send_signal(signal.SIGHUP)
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            self.fail("watcher did not exit after SIGHUP")

        self.assertTrue(_wait_until(lambda: not _pid_alive(child_pid), timeout=1.0))
        events = _read_text(self.events_path)
        self.assertIn(f"got_term {child_pid}", events)

    def test_watcher_term_kills_ignoring_python_after_grace(self) -> None:
        self._write_fake_bridge(
            "import os, signal, time\n"
            "ef = os.environ['EVENTS_FILE']\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "with open(ef, 'a', encoding='utf-8') as f:\n"
            "    f.write(f'started {os.getpid()}\\n')\n"
            "while True:\n"
            "    time.sleep(0.5)\n"
        )
        proc = self._start_watcher(grace="0.4", delay="0.3")
        self.assertTrue(_wait_until(lambda: len(_parse_started_pids(self.events_path)) >= 1))
        child_pid = _parse_started_pids(self.events_path)[0]

        t0 = time.monotonic()
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            self.fail("watcher did not kill TERM-ignoring python and exit")
        elapsed = time.monotonic() - t0

        self.assertGreaterEqual(elapsed, 0.3)
        self.assertFalse(_pid_alive(child_pid))

    def test_watcher_term_during_restart_wait_exits_immediately(self) -> None:
        self._write_fake_bridge(
            "import os, sys\n"
            "ef = os.environ['EVENTS_FILE']\n"
            "with open(ef, 'a', encoding='utf-8') as f:\n"
            "    f.write(f'started {os.getpid()}\\n')\n"
            "sys.exit(0)\n"
        )
        proc = self._start_watcher(grace="0.5", delay="5")
        self.assertTrue(_wait_until(lambda: "restarting in 5s" in _read_text(self.log_path)))

        t0 = time.monotonic()
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            self.fail("watcher did not exit immediately on SIGTERM during restart wait")
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 1.5)
        self.assertEqual(len(_parse_started_pids(self.events_path)), 1)

    def test_python_term_rc0_restarts(self) -> None:
        self._write_fake_bridge(
            "import os, signal, sys, time\n"
            "ef = os.environ['EVENTS_FILE']\n"
            "def on_term(signum, frame):\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "with open(ef, 'a', encoding='utf-8') as f:\n"
            "    f.write(f'started {os.getpid()}\\n')\n"
            "while True:\n"
            "    time.sleep(0.5)\n"
        )
        proc = self._start_watcher(grace="0.5", delay="0.2")
        self.assertTrue(_wait_until(lambda: len(_parse_started_pids(self.events_path)) >= 1))
        first_pid = _parse_started_pids(self.events_path)[0]

        os.kill(first_pid, signal.SIGTERM)
        self.assertTrue(_wait_until(lambda: len(_parse_started_pids(self.events_path)) >= 2, timeout=4.0))
        second_pid = _parse_started_pids(self.events_path)[1]
        self.assertNotEqual(first_pid, second_pid)
        self.assertIn("bridge exited (rc=0) — restarting in 0.2s", _read_text(self.log_path))
        self.assertIsNone(proc.poll())

    def test_python_abnormal_exit_restarts(self) -> None:
        count_file = self.home / "count.txt"
        self._write_fake_bridge(
            f"import os, sys, time\n"
            f"cf = {str(count_file)!r}\n"
            "ef = os.environ['EVENTS_FILE']\n"
            "n = int(open(cf).read()) if os.path.exists(cf) else 0\n"
            "n += 1\n"
            "open(cf, 'w').write(str(n))\n"
            "with open(ef, 'a', encoding='utf-8') as f:\n"
            "    f.write(f'started {os.getpid()}\\n')\n"
            "if n == 1:\n"
            "    sys.exit(7)\n"
            "while True:\n"
            "    time.sleep(0.5)\n"
        )
        proc = self._start_watcher(grace="0.5", delay="0.2")
        self.assertTrue(_wait_until(lambda: len(_parse_started_pids(self.events_path)) >= 2, timeout=4.0))
        self.assertIn("bridge exited (rc=7) — restarting in 0.2s", _read_text(self.log_path))
        self.assertIsNone(proc.poll())

    def test_second_watcher_exits_0_quietly_on_lock(self) -> None:
        self._write_fake_bridge(
            "import os, time\n"
            "with open(os.environ['EVENTS_FILE'], 'a', encoding='utf-8') as f:\n"
            "    f.write(f'started {os.getpid()}\\n')\n"
            "while True:\n"
            "    time.sleep(0.5)\n"
        )
        w1 = self._start_watcher(grace="0.5", delay="0.3")
        self.assertTrue(_wait_until(lambda: len(_parse_started_pids(self.events_path)) >= 1))
        before_log = _read_text(self.log_path)

        w2 = self._start_watcher(grace="0.5", delay="0.3")
        rc2 = w2.wait(timeout=3.0)
        out2, err2 = w2.communicate(timeout=1.0)
        self.assertEqual(rc2, 0)
        self.assertEqual(out2, "")
        self.assertEqual(err2, "")
        self.assertEqual(_read_text(self.log_path), before_log)
        self.assertIsNone(w1.poll())

    def test_missing_bridge_or_env_logs_and_exits_1(self) -> None:
        # Case 1: missing bridge .py
        proc1 = self._start_watcher()
        rc1 = proc1.wait(timeout=3.0)
        self.assertEqual(rc1, 1)
        self.assertIn("missing bridge or env file; exiting", _read_text(self.log_path))

        # Case 2: missing env file
        self.log_path.unlink()
        self.env_path.unlink()
        self._write_fake_bridge("pass\n")
        proc2 = self._start_watcher()
        rc2 = proc2.wait(timeout=3.0)
        self.assertEqual(rc2, 1)
        self.assertIn("missing bridge or env file; exiting", _read_text(self.log_path))

    def test_child_does_not_inherit_lock_fd_9(self) -> None:
        self._write_fake_bridge(
            "import errno, os, time\n"
            "ef = os.environ['EVENTS_FILE']\n"
            "try:\n"
            "    os.fstat(9)\n"
            "    state = 'open'\n"
            "except OSError as e:\n"
            "    state = 'closed' if e.errno == errno.EBADF else f'err:{e.errno}'\n"
            "with open(ef, 'a', encoding='utf-8') as f:\n"
            "    f.write(f'started {os.getpid()}\\n')\n"
            "    f.write(f'fd9={state}\\n')\n"
            "while True:\n"
            "    time.sleep(0.5)\n"
        )
        self._start_watcher(grace="0.5", delay="0.3")
        self.assertTrue(_wait_until(lambda: "fd9=" in _read_text(self.events_path)))
        events = _read_text(self.events_path)
        self.assertIn("fd9=closed", events)
        self.assertNotIn("fd9=open", events)


class TestAgyWatch(_WatchTestsMixin, unittest.TestCase):
    BRIDGE_DIR = "tg_agy_bridge"
    WATCH_SCRIPT = "tg_agy_watch.sh"
    BRIDGE_SCRIPT = "tg_agy_bridge.py"


class TestPiWatch(_WatchTestsMixin, unittest.TestCase):
    BRIDGE_DIR = "tg_pi_bridge"
    WATCH_SCRIPT = "tg_pi_watch.sh"
    BRIDGE_SCRIPT = "tg_pi_bridge.py"


if __name__ == "__main__":
    unittest.main()

# gemini-edited: 2026-12-30 | Gemini Helium (High) | 워처 시그널·재시작·잠금·fd9 차단 단위 테스트 작성
