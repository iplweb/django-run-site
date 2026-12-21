"""Local subprocess spawning, supervision, and HTTP probing.

Three flavors of subprocess work here:

- :func:`run_oneshot` — fire-and-wait (migrate, superuser setup, hooks).
  Stdout/stderr is captured or streamed to a multiplexer.
- :class:`ManagedProcess` — long-lived (runserver, celery, extras), tied
  to a multiplexer stream and terminated by :class:`ProcessGroup`. A process
  spawned with a :class:`RestartPolicy` (the Celery worker) is *supervised*:
  its exit is restarted instead of ending the session, and
  :meth:`ProcessGroup.restart` restarts it on demand (code reload).
- :func:`wait_for_http` — readiness probe.
"""

from __future__ import annotations

import errno
import http.client
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from run_site.log_multiplexer import LogMultiplexer, StreamSpec


@dataclass
class ProcessResult:
    """Outcome of a one-shot subprocess invocation."""

    returncode: int
    stdout: str
    stderr: str
    duration: float

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def find_free_port(host: str = "127.0.0.1") -> int:
    """Ask the OS for a free TCP port."""

    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind((host, 0))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return sock.getsockname()[1]


def run_oneshot(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    check: bool = False,
    capture_output: bool = True,
    mux: LogMultiplexer | None = None,
    mux_stream: StreamSpec | None = None,
) -> ProcessResult:
    """Run *argv* to completion. Returns :class:`ProcessResult`.

    With *mux* + *mux_stream*, output is streamed live to the multiplexer
    rather than captured. *check=True* raises :class:`subprocess.CalledProcessError`
    on non-zero exit.
    """

    if mux is not None and mux_stream is not None:
        return _run_oneshot_streamed(
            argv, cwd=cwd, env=env, timeout=timeout, check=check, mux=mux, spec=mux_stream
        )

    started = time.monotonic()
    proc = subprocess.run(
        list(argv),
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        capture_output=capture_output,
        text=True,
        timeout=timeout,
        check=check,
    )
    duration = time.monotonic() - started
    return ProcessResult(
        returncode=proc.returncode,
        stdout=proc.stdout if proc.stdout is not None else "",
        stderr=proc.stderr if proc.stderr is not None else "",
        duration=duration,
    )


def _run_oneshot_streamed(
    argv: Sequence[str],
    *,
    cwd: Path | None,
    env: Mapping[str, str] | None,
    timeout: float | None,
    check: bool,
    mux: LogMultiplexer,
    spec: StreamSpec,
) -> ProcessResult:
    started = time.monotonic()
    proc = subprocess.Popen(
        list(argv),
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        # Binary pipe, as in ProcessGroup.spawn: the mux wraps it for text
        # decoding and closes the wrapper at EOF. A text-mode pipe is passed
        # through unwrapped and never closed, leaking its fd.
    )
    if proc.stdout is not None:
        mux.attach(spec, proc.stdout)
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise
    duration = time.monotonic() - started
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, list(argv))
    return ProcessResult(returncode=proc.returncode, stdout="", stderr="", duration=duration)


@dataclass(frozen=True)
class RestartPolicy:
    """How a supervised process is brought back after it exits on its own.

    The first respawn waits *backoff* seconds, each further quick exit doubles
    that (capped at *max_backoff*). An exit within *quick_exit_seconds* of the
    start counts as a quick one; *max_quick_exits* of them in a row mean the
    process is crash-looping, and supervision gives up — leaving the rest of
    the stack running.
    """

    backoff: float = 1.0
    max_backoff: float = 30.0
    quick_exit_seconds: float = 10.0
    max_quick_exits: int = 5


@dataclass
class ManagedProcess:
    """A long-lived subprocess plumbed into the log multiplexer."""

    name: str
    argv: tuple[str, ...]
    cwd: Path
    env: Mapping[str, str]
    color: str
    popen: subprocess.Popen[bytes] | None = None
    returncode: int | None = None
    # Set by the process's watch thread once it has been reaped. This is the
    # single source of truth for "has this process exited?" — terminate_all
    # waits on it instead of calling Popen.wait itself, so the two never race
    # on the same child. For a supervised process it means "supervision has
    # ended and no child is left" (stopped, or gave up after a crash loop).
    exited: threading.Event = field(default_factory=threading.Event)
    restart_policy: RestartPolicy | None = None
    # How many times the supervisor has started a fresh child.
    restarts: int = 0
    # True once supervision gave up on a crash-looping process.
    gave_up: bool = False
    # Per-child bookkeeping for supervised processes (replaced on each start).
    child_exited: threading.Event = field(default_factory=threading.Event)
    started_at: float = 0.0
    # Set by ProcessGroup.restart(): the next exit is a requested restart.
    restart_requested: threading.Event = field(default_factory=threading.Event)
    # Cuts a supervisor's backoff sleep short (restart or shutdown).
    wakeup: threading.Event = field(default_factory=threading.Event)
    # Bumped whenever a supervisor thread starts, so a finished supervisor
    # can tell it was superseded (restart() revived the process) and must not
    # touch the new child's events.
    supervisor_generation: int = 0

    @property
    def supervised(self) -> bool:
        return self.restart_policy is not None

    def is_running(self) -> bool:
        return self.popen is not None and self.popen.poll() is None


class ProcessGroup:
    """Track the lifecycle of multiple ManagedProcesses with mux output.

    Use :meth:`spawn` to start a process and attach it to the muxer; use
    :meth:`wait_any` to block until one of them exits *or* shutdown is
    requested; use :meth:`request_shutdown` (Ctrl+C) to unblock it and
    :meth:`terminate_all` to fan out SIGTERM (then SIGKILL after a grace
    period, or immediately on a forced shutdown).

    Processes spawned with ``restart=RestartPolicy(...)`` never wake
    :meth:`wait_any`: when one exits on its own it is restarted (with
    backoff), so a dying Celery worker cannot tear down the web process and
    the containers holding the database.
    """

    GRACE_SECONDS = 5.0
    # SIGTERM → SIGKILL window for :meth:`restart`. Longer than the shutdown
    # grace: a Celery worker finishes its current task on a warm shutdown.
    RESTART_GRACE_SECONDS = 10.0
    # Hard cap on the SIGKILL escalation for a single process. ``os.killpg``
    # can transiently fail (see :meth:`_force_kill`); we retry within this
    # window and then give up so Ctrl+C always returns instead of hanging.
    KILL_SECONDS = 3.0

    def __init__(self, mux: LogMultiplexer) -> None:
        self._mux = mux
        self._procs: list[ManagedProcess] = []
        # Set whenever a managed process exits *or* shutdown is requested —
        # either condition should wake the main loop parked in wait_any().
        self._wake = threading.Event()
        # Tracks Ctrl+C presses: the first requests a graceful stop, a second
        # ("the user is impatient") forces an immediate SIGKILL.
        self._shutdown_requested = threading.Event()
        self._force = threading.Event()
        # Set by terminate_all: supervised processes must not be restarted
        # any more. Checked and set under _lock together with child starts,
        # so a supervisor can never start a child terminate_all won't see.
        self._stopping = threading.Event()
        self._lock = threading.Lock()

    def spawn(
        self,
        *,
        name: str,
        argv: Sequence[str],
        cwd: Path,
        env: Mapping[str, str],
        color: str,
        restart: RestartPolicy | None = None,
    ) -> ManagedProcess:
        proc = ManagedProcess(
            name=name,
            argv=tuple(argv),
            cwd=cwd,
            env=dict(env),
            color=color,
            restart_policy=restart,
        )
        self._start_child(proc)
        self._procs.append(proc)
        if proc.supervised:
            self._start_supervisor(proc)
        else:
            threading.Thread(target=self._watch_one, args=(proc,), daemon=True).start()
        return proc

    def _start_supervisor(self, proc: ManagedProcess) -> None:
        proc.supervisor_generation += 1
        threading.Thread(
            target=self._supervise, args=(proc, proc.supervisor_generation), daemon=True
        ).start()

    def _start_child(self, proc: ManagedProcess) -> None:
        """Start (or re-start) *proc*'s subprocess with its stored argv/env."""

        proc.child_exited = threading.Event()
        proc.started_at = time.monotonic()
        proc.popen = subprocess.Popen(
            list(proc.argv),
            cwd=str(proc.cwd),
            env=dict(proc.env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            # Default buffering: the pipe is binary (the mux does its own
            # line-based text decoding), so bufsize=1 here only earns a
            # "line buffering isn't supported in binary mode" RuntimeWarning
            # for no behavioural gain.
            bufsize=-1,
            preexec_fn=os.setsid if sys.platform != "win32" else None,
        )
        spec = self._mux.stream(proc.name, proc.color)
        if proc.popen.stdout is not None:
            self._mux.attach(spec, proc.popen.stdout)

    def _watch_one(self, proc: ManagedProcess) -> None:
        try:
            if proc.popen is not None:
                proc.returncode = proc.popen.wait()
        finally:
            # This is the ONLY place Popen.wait is called for a managed
            # process, so terminate_all can rely on `exited` without ever
            # touching Popen.wait itself.
            proc.exited.set()
            self._wake.set()

    def _supervise(self, proc: ManagedProcess, generation: int) -> None:
        """Watch thread of a supervised process: reap each child and start a
        new one, until shutdown or a crash loop. Never wakes :meth:`wait_any`.

        Like :meth:`_watch_one`, this is the only caller of ``Popen.wait`` for
        the process.
        """

        policy = proc.restart_policy
        assert policy is not None
        quick_exits = 0
        try:
            while True:
                popen = proc.popen
                if popen is None:
                    return
                proc.returncode = popen.wait()
                proc.child_exited.set()
                if self._stopping.is_set():
                    return
                proc.wakeup.clear()
                if proc.restart_requested.is_set():
                    # Requested by restart() (code reload): start again now.
                    quick_exits = 0
                    delay = 0.0
                else:
                    ran_for = time.monotonic() - proc.started_at
                    quick_exits = quick_exits + 1 if ran_for < policy.quick_exit_seconds else 1
                    if quick_exits >= policy.max_quick_exits and self._give_up(proc, quick_exits):
                        return
                    delay = min(policy.backoff * 2 ** (quick_exits - 1), policy.max_backoff)
                    self._mux.write(
                        "run-site",
                        "yellow",
                        f"[run-site] {proc.name} exited (code {proc.returncode}) — "
                        f"restarting it in {delay:g}s; the rest of the stack stays up",
                    )
                    # Sleep out the backoff, cut short by restart() / shutdown.
                    proc.wakeup.wait(timeout=delay)
                with self._lock:
                    if self._stopping.is_set():
                        return
                    proc.restart_requested.clear()
                    try:
                        self._start_child(proc)
                    except OSError as exc:
                        proc.gave_up = True
                        self._mux.write(
                            "run-site",
                            "yellow",
                            f"[run-site] could not restart {proc.name}: {exc}",
                        )
                        return
                    proc.restarts += 1
        finally:
            with self._lock:
                if proc.supervisor_generation == generation:
                    proc.child_exited.set()
                    proc.exited.set()

    def _give_up(self, proc: ManagedProcess, quick_exits: int) -> bool:
        """End supervision of a crash-looping process. Returns False (keep
        going) if a restart was requested meanwhile — decided under the lock,
        so :meth:`restart` either sees ``exited`` or is seen here."""

        with self._lock:
            if proc.restart_requested.is_set() or self._stopping.is_set():
                return self._stopping.is_set()
            proc.gave_up = True
            proc.exited.set()
        self._mux.write(
            "run-site",
            "yellow",
            f"[run-site] {proc.name} exited {quick_exits} times in a row "
            f"(last exit code {proc.returncode}) — giving up on restarting it. "
            "The web process and the database keep running; fix the problem and "
            "save a .py file (with reload on) or restart run-site to start it again.",
        )
        return True

    def restart(self, proc: ManagedProcess) -> None:
        """Restart a supervised process on demand (code reload): SIGTERM its
        group, wait :attr:`RESTART_GRACE_SECONDS`, SIGKILL if still alive; the
        supervisor then starts it again with the same argv/env. A process
        whose supervision gave up (crash loop) is started afresh. No-op
        during shutdown. Blocks until the old child is gone.
        """

        if not proc.supervised:
            raise ValueError(f"{proc.name} is not a supervised process")
        with self._lock:
            if self._stopping.is_set():
                return
            if proc.exited.is_set():
                # Supervision ended (gave up): start a fresh child + supervisor.
                proc.gave_up = False
                proc.exited.clear()
                proc.restart_requested.clear()
                try:
                    self._start_child(proc)
                except OSError as exc:
                    proc.gave_up = True
                    proc.exited.set()
                    self._mux.write(
                        "run-site", "yellow", f"[run-site] could not restart {proc.name}: {exc}"
                    )
                    return
                proc.restarts += 1
                self._start_supervisor(proc)
                return
            child_exited = proc.child_exited
            proc.restart_requested.set()
            proc.wakeup.set()
            if child_exited.is_set():
                # Between children (backoff sleep): the wakeup starts it now.
                return
            self._signal(proc, signal.SIGTERM)
        if not child_exited.wait(timeout=self.RESTART_GRACE_SECONDS):
            self._force_kill(proc, done=child_exited)

    def all(self) -> list[ManagedProcess]:
        return list(self._procs)

    def primary(self) -> ManagedProcess | None:
        """The first process spawned — typically runserver."""

        return self._procs[0] if self._procs else None

    def request_shutdown(self) -> None:
        """Ask the group to shut down — called from the Ctrl+C handler.

        Safe to invoke from a signal handler: it only sets events and
        returns, doing no blocking work and reaping no children. The first
        call requests a graceful stop and unblocks :meth:`wait_any`; a second
        call (an impatient second Ctrl+C) escalates :meth:`terminate_all`
        straight to SIGKILL.
        """

        if self._shutdown_requested.is_set():
            self._force.set()
        self._shutdown_requested.set()
        self._wake.set()

    def wait_any(self) -> ManagedProcess | None:
        """Block until a managed process exits or shutdown is requested.

        Returns the first exited process, or None if it was a shutdown
        request (or nothing has exited yet) that woke us. Supervised
        processes never end the wait — their exits are restarted instead.
        """

        self._wake.wait()
        for proc in self._procs:
            if not proc.supervised and proc.exited.is_set():
                return proc
        return None

    def terminate_all(self) -> None:
        """Stop every managed process: SIGTERM, then SIGKILL after the grace
        period — or immediately if a forced shutdown was requested.

        Coordination happens purely through each process's ``exited`` event
        (set by its watch thread). This method never calls ``Popen.wait``, so
        it cannot race the watch threads, and the SIGKILL escalation
        (:meth:`_force_kill`) is retried and bounded so it can never block
        indefinitely on a child whose group-kill fails to land.
        """

        with self._lock:
            self._stopping.set()
            for proc in self._procs:
                # Wake supervisors sleeping out a restart backoff.
                proc.wakeup.set()
                self._signal(proc, signal.SIGTERM)
        deadline = time.monotonic() + (0.0 if self._force.is_set() else self.GRACE_SECONDS)
        for proc in self._procs:
            if proc.popen is None:
                continue
            # Wait out the grace window in short slices so a second Ctrl+C
            # (which sets `_force`) cuts it short.
            while not proc.exited.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._force.is_set():
                    break
                proc.exited.wait(timeout=min(remaining, 0.1))
            if not proc.exited.is_set():
                self._force_kill(proc)

    def _force_kill(self, proc: ManagedProcess, done: threading.Event | None = None) -> None:
        """SIGKILL *proc*'s group, **retrying** until it is reaped or the
        :attr:`KILL_SECONDS` deadline passes, then falling back to signalling
        the pid directly.

        Why retry: ``os.killpg`` can transiently fail with ``EPERM`` when the
        target group holds a process the kernel won't let us signal — most
        often a zombie child of the runserver's autoreloader caught mid-reap.
        That drops the SIGKILL for the *whole* group, so a single attempt can
        silently leave the runserver (and its daphne child) alive; the old
        code then blocked forever on an unbounded ``exited.wait()`` — the
        "Ctrl+C never exits" hang. Retrying lands the kill on the entire group
        the moment the zombie clears (no orphaned daphne child); the direct
        ``os.kill`` fallback and the hard deadline guarantee this returns even
        if the group can never be signalled — a leaked child is far better
        than a run-site that never exits.

        *done* is the event that means "the child is gone" — ``proc.exited``
        by default, the current child's ``child_exited`` for a restart.
        """

        if done is None:
            done = proc.exited
        deadline = time.monotonic() + self.KILL_SECONDS
        while not done.is_set():
            self._signal(proc, signal.SIGKILL)
            if done.wait(timeout=0.1):
                return
            if time.monotonic() >= deadline:
                break
        if done.is_set():
            return
        # Group kill never landed (persistent EPERM/ESRCH). Signal the tracked
        # leader pid directly as a last resort, then give up so Ctrl+C returns.
        self._kill_pid(proc, signal.SIGKILL)
        if not done.wait(timeout=self.KILL_SECONDS):
            self._mux.write(
                "run-site",
                "yellow",
                f"[run-site] warning: {proc.name} (pid "
                f"{proc.popen.pid if proc.popen else '?'}) could not be reaped;"
                " abandoning it so shutdown can finish",
            )

    def _kill_pid(self, proc: ManagedProcess, sig: int) -> None:
        """Signal only the tracked process (not its whole group) — the
        last-resort path when :func:`os.killpg` cannot signal the group."""

        if proc.popen is None:
            return
        # Already gone (ProcessLookupError) or unsignalable (PermissionError):
        # nothing to do — the watch thread will still set ``exited``.
        with suppress(ProcessLookupError, PermissionError):
            os.kill(proc.popen.pid, sig)

    def _signal(self, proc: ManagedProcess, sig: int) -> None:
        """Send *sig* to a process's whole group, tolerating an already-gone
        process (its watch thread will have set ``exited`` already)."""

        if proc.popen is None:
            return
        try:
            if sys.platform == "win32":
                # No process groups / SIGKILL on Windows — map onto Popen.
                if sig == signal.SIGTERM:
                    proc.popen.terminate()
                else:
                    proc.popen.kill()
            else:
                os.killpg(os.getpgid(proc.popen.pid), sig)
        except (ProcessLookupError, OSError) as exc:
            if getattr(exc, "errno", None) not in (errno.ESRCH, errno.EPERM):
                raise


def wait_for_http(
    url: str,
    *,
    timeout: float = 60.0,
    interval: float = 0.5,
    accept_below_status: int = 500,
) -> bool:
    """Block until *url* returns a status code below *accept_below_status*,
    or *timeout* seconds elapse.

    Returns True on success, False on timeout. 5xx responses keep retrying;
    connection refused keeps retrying."""

    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        conn: http.client.HTTPConnection | http.client.HTTPSConnection
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=interval * 2)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=interval * 2)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            status = response.status
            response.read()
            if status < accept_below_status:
                return True
        except (
            TimeoutError,
            ConnectionRefusedError,
            ConnectionResetError,
            socket.gaierror,
            http.client.RemoteDisconnected,
            OSError,
        ):
            pass
        finally:
            try:
                conn.close()
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    raise
        time.sleep(interval)
    return False


@dataclass
class TemplateContext:
    """Variables substituted into ``extra_processes.command``."""

    python: tuple[str, ...]
    manage_py: Path
    manage_dir: Path
    project_root: Path
    port: int
    extras: dict[str, str] = field(default_factory=dict)

    def expand(self, command: Sequence[str]) -> tuple[str, ...]:
        out: list[str] = []
        for token in command:
            replaced = token
            if "{python}" in replaced:
                # Inline-expand multi-token python prefix only when it's the
                # only contents of the token.
                if replaced == "{python}":
                    out.extend(self.python)
                    continue
                replaced = replaced.replace("{python}", " ".join(self.python))
            replaced = replaced.replace("{manage_py}", str(self.manage_py))
            replaced = replaced.replace("{manage_dir}", str(self.manage_dir))
            replaced = replaced.replace("{project_root}", str(self.project_root))
            replaced = replaced.replace("{port}", str(self.port))
            for key, value in self.extras.items():
                replaced = replaced.replace("{" + key + "}", value)
            out.append(replaced)
        return tuple(out)


def docker_logs_follow(container_id: str) -> tuple[str, ...]:
    """Build a ``docker logs -f`` argv. Returns empty tuple if docker not in PATH."""

    docker = shutil.which("docker")
    if docker is None:
        return ()
    return (docker, "logs", "-f", "--tail", "0", container_id)
