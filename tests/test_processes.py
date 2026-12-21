"""Process / HTTP probe tests."""

from __future__ import annotations

import contextlib
import errno
import http.server
import os
import signal
import socket
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from run_site.log_multiplexer import LogMultiplexer
from run_site.processes import (
    ProcessGroup,
    RestartPolicy,
    TemplateContext,
    find_free_port,
    run_oneshot,
    wait_for_http,
)


def test_find_free_port_returns_usable_port() -> None:
    port = find_free_port()
    assert 1024 <= port < 65536
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", port))
    finally:
        sock.close()


def test_run_oneshot_captures_stdout() -> None:
    result = run_oneshot(["python", "-c", "print('hi')"])
    assert result.ok
    assert "hi" in result.stdout


def test_run_oneshot_returns_nonzero_without_check() -> None:
    result = run_oneshot(["python", "-c", "import sys; sys.exit(7)"])
    assert result.returncode == 7
    assert not result.ok


def test_template_expansion_basic(tmp_path: Path) -> None:
    manage = tmp_path / "src" / "manage.py"
    manage.parent.mkdir(parents=True)
    manage.touch()
    tmpl = TemplateContext(
        python=("python",),
        manage_py=manage,
        manage_dir=manage.parent,
        project_root=tmp_path,
        port=8000,
    )
    expanded = tmpl.expand(["{python}", "{manage_py}", "qcluster", "--port", "{port}"])
    assert expanded == ("python", str(manage), "qcluster", "--port", "8000")


def test_template_expansion_python_inside_token(tmp_path: Path) -> None:
    manage = tmp_path / "manage.py"
    manage.touch()
    tmpl = TemplateContext(
        python=("uv", "run", "python"),
        manage_py=manage,
        manage_dir=manage.parent,
        project_root=tmp_path,
        port=8000,
    )
    # When {python} is the entire token, expanded inline as multiple tokens.
    expanded = tmpl.expand(["{python}", "-m", "celery"])
    assert expanded == ("uv", "run", "python", "-m", "celery")


@pytest.mark.slow
def test_wait_for_http_succeeds_against_local_server() -> None:
    """Stand up a tiny HTTP server in a thread and probe it."""

    server = http.server.HTTPServer(("127.0.0.1", 0), _OkHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ok = wait_for_http(f"http://127.0.0.1:{port}/", timeout=3.0, interval=0.1)
        assert ok
    finally:
        server.shutdown()
        server.server_close()


def test_wait_for_http_times_out_quickly() -> None:
    # Use a port that's almost certainly closed.
    port = 1
    ok = wait_for_http(
        f"http://127.0.0.1:{port}/",
        timeout=0.5,
        interval=0.1,
    )
    assert ok is False


# --- ProcessGroup shutdown / Ctrl+C handling --------------------------------

# A child that sleeps a long time and ignores SIGTERM, mimicking a worker
# doing a slow "warm shutdown" or a server draining open connections. Only
# SIGKILL stops it — which is exactly the escalation path we exercise.
_STUBBORN = (
    "import signal,time;"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
    "print('up', flush=True);"
    "time.sleep(300)"
)

# A plain long-running child that exits cleanly on SIGTERM.
_SLEEPER = "import time; print('up', flush=True); time.sleep(300)"


@pytest.fixture
def proc_group() -> Iterator[ProcessGroup]:
    """A ProcessGroup whose children and stdout pipes are always cleaned up,
    so a killed subprocess never leaks an open fd into a later test."""

    mux = LogMultiplexer()
    pg = ProcessGroup(mux)
    try:
        yield pg
    finally:
        pg.terminate_all()
        # Killing the children gives the pump threads EOF; joining them lets
        # each close its pipe so no fd leaks into a later test.
        mux.join(timeout=1.0)


def _spawn(pg: ProcessGroup, src: str, name: str = "web") -> None:
    pg.spawn(
        name=name,
        argv=[sys.executable, "-c", src],
        cwd=Path("/tmp"),
        env={},
        color="cyan",
    )


@pytest.mark.integration
def test_request_shutdown_unblocks_wait_any_without_killing(proc_group: ProcessGroup) -> None:
    """A Ctrl+C should be able to unblock the main loop by *requesting*
    shutdown — the signal handler must not have to terminate processes
    itself just to make wait_any() return."""

    _spawn(proc_group, _SLEEPER)
    returned = threading.Event()

    def waiter() -> None:
        proc_group.wait_any()
        returned.set()

    threading.Thread(target=waiter, daemon=True).start()
    time.sleep(0.3)
    assert not returned.is_set()  # no process has exited

    proc_group.request_shutdown()

    # wait_any must return promptly even though the child is still alive.
    assert returned.wait(timeout=2.0)
    assert proc_group.all()[0].is_running()  # we did NOT kill it


@pytest.mark.integration
def test_terminate_all_kills_stubborn_child_after_grace(proc_group: ProcessGroup) -> None:
    """A child that ignores SIGTERM must still be reaped via SIGKILL once
    the grace period elapses — shutdown always completes."""

    proc_group.GRACE_SECONDS = 0.5
    _spawn(proc_group, _STUBBORN)
    time.sleep(0.4)  # let the child install its SIGTERM ignore handler

    start = time.monotonic()
    proc_group.terminate_all()
    elapsed = time.monotonic() - start

    assert not proc_group.all()[0].is_running()
    assert elapsed < 5.0  # grace (0.5s) + reap, nowhere near a hang


@pytest.mark.integration
def test_second_request_forces_immediate_kill(proc_group: ProcessGroup) -> None:
    """A second Ctrl+C while shutting down must escalate straight to SIGKILL
    instead of waiting out the full grace period."""

    proc_group.GRACE_SECONDS = 30.0  # huge grace: only the force path can be fast
    _spawn(proc_group, _STUBBORN)
    time.sleep(0.4)

    proc_group.request_shutdown()  # first Ctrl+C — graceful
    proc_group.request_shutdown()  # second Ctrl+C — force

    start = time.monotonic()
    proc_group.terminate_all()
    elapsed = time.monotonic() - start

    assert not proc_group.all()[0].is_running()
    assert elapsed < 5.0  # forced: must NOT wait the 30s grace


@pytest.mark.integration
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")
def test_terminate_all_recovers_when_group_kill_transiently_fails(
    proc_group: ProcessGroup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``os.killpg`` can transiently fail with EPERM when the target group
    holds a zombie (a runserver autoreloader child caught mid-reap), dropping
    the SIGKILL for the whole group. terminate_all must RETRY the group-kill
    until it lands — reaping the child without hanging on Ctrl+C."""

    proc_group.GRACE_SECONDS = 0.2
    _spawn(proc_group, _STUBBORN)  # ignores SIGTERM -> forces the SIGKILL path
    time.sleep(0.4)

    real_killpg = os.killpg
    state = {"fails_left": 4}

    def flaky_killpg(pgid: int, sig: int) -> None:
        if sig == signal.SIGKILL and state["fails_left"] > 0:
            state["fails_left"] -= 1
            raise PermissionError(errno.EPERM, "Operation not permitted")
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", flaky_killpg)

    start = time.monotonic()
    proc_group.terminate_all()
    elapsed = time.monotonic() - start

    assert not proc_group.all()[0].is_running()
    assert state["fails_left"] == 0  # the retry path was actually exercised
    assert elapsed < 5.0


@pytest.mark.integration
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")
def test_terminate_all_falls_back_to_pid_when_group_kill_never_works(
    proc_group: ProcessGroup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ``os.killpg`` can never signal the group, terminate_all must fall
    back to signalling the tracked pid directly so the child is still reaped
    (rather than orphaned + a hung run-site)."""

    proc_group.GRACE_SECONDS = 0.2
    proc_group.KILL_SECONDS = 0.5
    _spawn(proc_group, _STUBBORN)
    time.sleep(0.4)

    def always_eperm(pgid: int, sig: int) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", always_eperm)
    # os.kill (direct pid) is left intact -> the fallback reaps the child.

    start = time.monotonic()
    proc_group.terminate_all()
    elapsed = time.monotonic() - start

    assert not proc_group.all()[0].is_running()
    assert elapsed < 5.0


@pytest.mark.integration
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")
def test_terminate_all_returns_even_if_every_kill_fails(
    proc_group: ProcessGroup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If neither killpg nor kill can signal the process, terminate_all must
    STILL return within a bounded time — a leaked child is acceptable, a
    run-site that never exits on Ctrl+C is not."""

    proc_group.GRACE_SECONDS = 0.2
    proc_group.KILL_SECONDS = 0.4
    _spawn(proc_group, _STUBBORN)
    time.sleep(0.4)

    real_kill = os.kill

    def eperm(*args: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", eperm)
    monkeypatch.setattr(os, "kill", eperm)

    start = time.monotonic()
    proc_group.terminate_all()  # must NOT hang
    elapsed = time.monotonic() - start
    assert elapsed < 5.0

    # We deliberately blocked every kill, so reap the leaked child ourselves
    # with the real os.kill before the fixture teardown runs.
    proc = proc_group.all()[0]
    if proc.popen is not None:
        with contextlib.suppress(ProcessLookupError):
            real_kill(proc.popen.pid, signal.SIGKILL)


# --- Supervised processes (Celery worker) -----------------------------------

# Exits straight away — a worker crashing on import.
_CRASHER = "import sys; print('up', flush=True); sys.exit(3)"

# Fast policy so crash-loop tests finish in well under a second.
_FAST = RestartPolicy(backoff=0.05, max_backoff=0.1, quick_exit_seconds=5.0, max_quick_exits=3)


def _spawn_supervised(
    pg: ProcessGroup, src: str, name: str = "celery", policy: RestartPolicy = _FAST
):
    return pg.spawn(
        name=name,
        argv=[sys.executable, "-c", src],
        cwd=Path("/tmp"),
        env={},
        color="green",
        restart=policy,
    )


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _wait_any_in_thread(pg: ProcessGroup) -> threading.Event:
    returned = threading.Event()

    def waiter() -> None:
        pg.wait_any()
        returned.set()

    threading.Thread(target=waiter, daemon=True).start()
    return returned


@pytest.mark.integration
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")
def test_killed_supervised_worker_is_restarted_and_stack_stays_up(
    proc_group: ProcessGroup,
) -> None:
    """A Celery worker killed by hand (SIGTERM) must be restarted — and must
    NOT wake wait_any(), which is what tears down web + the containers."""

    _spawn(proc_group, _SLEEPER, name="web")
    worker = _spawn_supervised(proc_group, _SLEEPER)
    returned = _wait_any_in_thread(proc_group)
    assert worker.popen is not None
    first_pid = worker.popen.pid
    time.sleep(0.2)

    os.killpg(os.getpgid(first_pid), signal.SIGTERM)

    assert _wait_for(lambda: worker.restarts == 1 and worker.is_running())
    assert worker.popen.pid != first_pid
    assert not returned.wait(timeout=0.3)  # the session keeps running
    assert proc_group.all()[0].is_running()  # web untouched


@pytest.mark.integration
def test_crash_looping_worker_gives_up_without_tearing_down(
    proc_group: ProcessGroup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After max_quick_exits quick exits in a row, supervision stops trying —
    with a clear message — but the session (web, database) stays up."""

    mux_out: list[str] = []
    monkeypatch.setattr(proc_group._mux, "write", lambda name, color, msg: mux_out.append(msg))
    _spawn(proc_group, _SLEEPER, name="web")
    worker = _spawn_supervised(proc_group, _CRASHER)
    returned = _wait_any_in_thread(proc_group)

    assert worker.exited.wait(timeout=5.0)
    assert worker.gave_up is True
    assert worker.restarts == _FAST.max_quick_exits - 1
    assert worker.returncode == 3
    assert not returned.wait(timeout=0.3)
    assert proc_group.all()[0].is_running()
    assert any("giving up" in line and "keep running" in line for line in mux_out)


@pytest.mark.integration
def test_restart_replaces_child_with_same_command(proc_group: ProcessGroup) -> None:
    """restart() (the code-reload path) stops the running child and starts a
    new one with the same argv/env; the session is not woken."""

    worker = _spawn_supervised(proc_group, _SLEEPER)
    returned = _wait_any_in_thread(proc_group)
    assert worker.popen is not None
    first_pid = worker.popen.pid
    argv = worker.popen.args
    time.sleep(0.2)

    proc_group.restart(worker)

    assert _wait_for(lambda: worker.restarts == 1 and worker.is_running())
    assert worker.popen.pid != first_pid
    assert worker.popen.args == argv
    assert not returned.is_set()


@pytest.mark.integration
def test_restart_kills_child_that_ignores_sigterm(proc_group: ProcessGroup) -> None:
    proc_group.RESTART_GRACE_SECONDS = 0.3
    proc_group.GRACE_SECONDS = 0.3  # the restarted child is stubborn too (teardown)
    worker = _spawn_supervised(proc_group, _STUBBORN)
    assert worker.popen is not None
    first_pid = worker.popen.pid
    time.sleep(0.4)  # let it install its SIGTERM ignore handler

    start = time.monotonic()
    proc_group.restart(worker)
    assert time.monotonic() - start < 5.0

    assert _wait_for(lambda: worker.restarts == 1 and worker.is_running())
    assert worker.popen.pid != first_pid


@pytest.mark.integration
def test_restart_revives_a_worker_that_gave_up(proc_group: ProcessGroup) -> None:
    """Saving a fix (code reload) should bring back a crash-looped worker."""

    worker = _spawn_supervised(proc_group, _CRASHER)
    assert worker.exited.wait(timeout=5.0)
    assert worker.gave_up

    worker.argv = (sys.executable, "-c", _SLEEPER)  # "the code is fixed now"
    proc_group.restart(worker)

    assert _wait_for(worker.is_running)
    assert worker.gave_up is False
    assert not worker.exited.is_set()


@pytest.mark.integration
def test_terminate_all_stops_supervised_worker_during_backoff(proc_group: ProcessGroup) -> None:
    """Shutdown while a worker sleeps out a long restart backoff must return
    promptly and never start a new child."""

    slow = RestartPolicy(backoff=30.0, max_backoff=30.0, max_quick_exits=10)
    worker = _spawn_supervised(proc_group, _CRASHER, policy=slow)
    assert worker.child_exited.wait(timeout=5.0)
    time.sleep(0.1)  # now in the 30s backoff

    start = time.monotonic()
    proc_group.terminate_all()
    assert time.monotonic() - start < 5.0
    assert worker.exited.is_set()
    assert worker.restarts == 0
    assert not worker.is_running()


@pytest.mark.integration
def test_terminate_all_stops_a_running_supervised_worker(proc_group: ProcessGroup) -> None:
    worker = _spawn_supervised(proc_group, _SLEEPER)
    time.sleep(0.2)

    proc_group.terminate_all()

    assert worker.exited.is_set()
    assert worker.restarts == 0  # the shutdown SIGTERM is not "a crash"
    assert not worker.is_running()


@pytest.mark.integration
def test_restart_rejects_unsupervised_process(proc_group: ProcessGroup) -> None:
    _spawn(proc_group, _SLEEPER)
    with pytest.raises(ValueError, match="not a supervised"):
        proc_group.restart(proc_group.all()[0])


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok\n")

    def log_message(self, fmt, *args) -> None:  # silence test logs
        pass
