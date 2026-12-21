"""``siftar captioner``: the captioner service's supervisor.

It has no network, no database and no Immich key. It reads the worker's lease
from the shared RAM disk, looks the model up by name and version in the
read-only model store (never by a path from the lease), checks every file's
fingerprint, and starts llama.cpp's server on a unix socket with its output
sent nowhere, so no prompt or answer can end up in a log. Only exit codes and
restart counts are logged. When the lease ends or is dropped the server is
stopped.
"""

from __future__ import annotations

import enum
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from .. import safelog
from ..accel import Backend
from ..config import Config
from ..models.manifest import FileRole, Manifest, Task
from ..models.store import ModelStore
from ..safelog import Event, Level, Ref
from . import selftest
from .client import CaptionClient
from .lease import SOCK, Lease, Status, read_lease, write_status

CAPTIONER_STARTED = Event("captioner.started")
CAPTIONER_READY = Event("captioner.ready")
CAPTIONER_STOPPED = Event("captioner.stopped")
CAPTIONER_EXITED = Event("captioner.exited", Level.WARNING)
CAPTIONER_REFUSED = Event("captioner.refused", Level.WARNING)

DEFAULT_DIRS = {
    "vulkan": Path("/opt/llama/vulkan"),
    "rocm": Path("/opt/llama/rocm"),
    "cpu": Path("/opt/llama/cpu"),
}
MAX_RESTARTS = 3  # per lease
GPU_LAYERS = "99"
CONTEXT = "8192"  # room for a long list of tags (see judge/) and a picture


class Code(enum.StrEnum):
    """Why the captioner refused or stopped a model (logged and shown as is)."""

    MODEL_UNKNOWN = "model_unknown"
    NOT_A_CAPTIONER = "not_a_captioner"
    OUTSIDE_STORE = "outside_store"
    MODEL_NOT_VERIFIED = "model_not_verified"
    NOT_ENOUGH_MEMORY = "not_enough_memory"
    NO_LLAMA_SERVER = "no_llama_server"
    START_FAILED = "start_failed"
    SELF_TEST_FAILED = "self_test_failed"
    CRASHED = "crashed"


class Refused(Exception):  # noqa: N818 - a signal with a code
    def __init__(self, code: Code) -> None:
        self.code = code
        super().__init__(code.value)


def resolve(store: ModelStore, lease: Lease) -> tuple[Manifest, Path, Path]:
    """The model and projector files for a lease, inside the model store only."""
    try:
        m = store.get_manifest(lease.model, lease.version)
    except (OSError, ValueError):
        raise Refused(Code.MODEL_UNKNOWN) from None
    if m.task is not Task.CAPTION:
        raise Refused(Code.NOT_A_CAPTIONER)
    root = store.root.resolve()
    folder = store.final_dir(m)
    model = folder / m.model_file().path
    proj = next(f for f in m.files if f.role is FileRole.PROJECTOR)
    projector = folder / proj.path
    for p in (folder, model, projector):
        if p.is_symlink() or not p.resolve().is_relative_to(root):
            raise Refused(Code.OUTSIDE_STORE)
    res = store.verify_dir(m, folder)
    if not res.ok:
        raise Refused(Code.MODEL_NOT_VERIFIED)
    return m, model, projector


CGROUP_MAX = Path("/sys/fs/cgroup/memory.max")
MEMINFO = Path("/proc/meminfo")


def memory_mb(cgroup: Path = CGROUP_MAX, meminfo: Path = MEMINFO) -> int | None:
    """The memory a model could have here: the container's limit or what the
    computer has free, whichever is less. None if neither can be read."""
    found = []
    try:
        raw = cgroup.read_text().strip()
        if raw.isdigit():  # "max" means no limit
            found.append(int(raw) // 1024**2)
    except OSError:
        pass
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                found.append(int(line.split()[1]) // 1024)
    except (OSError, ValueError, IndexError):
        pass
    return min(found, default=None)


def find_server(cfg: Config, backend: str) -> tuple[Path, str] | None:
    """The llama-server binary for a backend, and the backend it really is.

    Falls back to a CPU build, or to a GPU build with no layers on the GPU.
    """
    dirs = {k: Path(v) for k, v in cfg.accel.llama_cpp.items()} or DEFAULT_DIRS
    order = [backend] + [b for b in ("cpu", "vulkan", "rocm") if b != backend]
    for b in order:
        d = dirs.get(b)  # type: ignore[call-overload]
        if d is not None and (d / "llama-server").is_file():
            return d / "llama-server", b
    return None


def command(
    cfg: Config, exe: Path, model: Path, projector: Path, sock: Path, *, gpu: bool
) -> list[str]:
    args = [
        str(exe),
        "-m",
        str(model),
        "--mmproj",
        str(projector),
        "--host",
        str(sock),
        "-np",
        "1",  # one picture at a time
        "-c",
        CONTEXT,
        "-t",
        str(cfg.captions.threads),
        "-ngl",
        GPU_LAYERS if gpu else "0",
        "--reasoning",
        "off",  # answer straight away; a model that thinks aloud takes far longer
        "--cache-ram",
        "0",  # no store of old prompts: it can grow to 8 GB, past the memory limit
        "--no-webui",
        "--offline",
        "--log-disable",
    ]
    if not gpu:
        args.append("--no-mmproj-offload")
    return args


def _env(cfg: Config, backend: str) -> dict[str, str]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp",  # noqa: S108 - the container's private tmpfs
        "LANG": "C.UTF-8",
    }
    ov = cfg.accel.hsa_override
    if backend == "rocm" and ov not in ("auto", "off"):
        env["HSA_OVERRIDE_GFX_VERSION"] = ov
    return env


class Supervisor:
    def __init__(
        self,
        cfg: Config,
        *,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        memory: Callable[[], int | None] = memory_mb,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        client_factory: Callable[[Path], CaptionClient] | None = None,
    ) -> None:
        self.cfg = cfg
        self.run_dir = cfg.captions.run_dir
        self.store = ModelStore(cfg.models.dir)
        self._popen = popen
        self._memory = memory
        self._clock = clock
        self._sleep = sleep
        self._client_factory = client_factory or (
            lambda d: CaptionClient(
                d,
                timeout_s=cfg.captions.request_timeout_s,
                max_tokens=cfg.captions.max_tokens,
            )
        )
        self.proc: subprocess.Popen | None = None
        self.lease: Lease | None = None
        self.backend = ""
        self.restarts = 0
        self.failed_key: tuple[Lease, Code] | None = None

    # -- status --------------------------------------------------------------

    def _status(
        self, state: str, *, code: Code | None = None, exit_code: int | None = None
    ) -> None:
        write_status(
            self.run_dir,
            Status(
                state=state,
                model=self.lease.key if self.lease and state != "stopped" else "",
                backend=self.backend if state != "stopped" else "",
                code=code.value if code else "",
                restarts=self.restarts,
                exit_code=exit_code,
                at=self._clock(),
            ),
        )

    # -- process -------------------------------------------------------------

    def stop(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=20)
            safelog.emit(CAPTIONER_STOPPED, exit_code=self.proc.returncode)
        self.proc = None
        (self.run_dir / SOCK).unlink(missing_ok=True)

    def _spawn(self, args: list[str], backend: str) -> bool:
        """Start the server and wait until it answers. False if it never did."""
        (self.run_dir / SOCK).unlink(missing_ok=True)
        self.proc = self._popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_env(self.cfg, backend),
            close_fds=True,
        )
        deadline = self._clock() + self.cfg.captions.start_timeout_s
        with self._client_factory(self.run_dir) as c:
            while self._clock() < deadline:
                if self.proc.poll() is not None:
                    safelog.emit(
                        CAPTIONER_EXITED, exit_code=self.proc.returncode, backend=Backend(backend)
                    )
                    return False
                if (self.run_dir / SOCK).exists() and c.healthy():
                    return True
                self._sleep(1.0)
        self.stop()
        return False

    def _room(self, lease: Lease) -> None:
        """Refuse a model that doesn't fit, rather than be killed half way."""
        try:
            need = self.store.get_manifest(lease.model, lease.version).min_ram_mb
        except (OSError, ValueError):
            return  # resolve() says what is wrong
        have = self._memory()
        if need is not None and have is not None and have < need:
            raise Refused(Code.NOT_ENOUGH_MEMORY)

    def start(self, lease: Lease) -> None:
        self.stop()
        self.lease = lease
        self.backend = ""
        self._status("starting")
        try:
            self._room(lease)  # before reading tens of gigabytes to check them
            m, model, projector = resolve(self.store, lease)
            found = find_server(self.cfg, lease.backend)
            if found is None:
                raise Refused(Code.NO_LLAMA_SERVER)
        except Refused as r:
            safelog.emit(CAPTIONER_REFUSED, code=r.code)
            self.failed_key = (lease, r.code)
            self._status("failed", code=r.code)
            return
        exe, backend = found
        sock = self.run_dir / SOCK
        if lease.backend == "cpu" or backend == "cpu":
            tries = [("cpu", False)]  # asked for the CPU, or only a CPU build here
        else:
            tries = [(backend, True), ("cpu", False)]  # the GPU wouldn't start: CPU only
        for b, gpu in tries:
            self.backend = b
            safelog.emit(CAPTIONER_STARTED, model=Ref(m.name), backend=Backend(b))
            if self._spawn(command(self.cfg, exe, model, projector, sock, gpu=gpu), b):
                break
            self.stop()
        else:
            self.failed_key = (lease, Code.START_FAILED)
            self._status("failed", code=Code.START_FAILED)
            return
        with self._client_factory(self.run_dir) as c:
            counts = selftest.run(c.caption, max_chars=self.cfg.captions.max_chars)
        if not selftest.passed(counts):
            safelog.emit(CAPTIONER_REFUSED, code=Code.SELF_TEST_FAILED, **counts)
            self.stop()
            self.failed_key = (lease, Code.SELF_TEST_FAILED)
            self._status("failed", code=Code.SELF_TEST_FAILED)
            return
        safelog.emit(CAPTIONER_READY, model=Ref(m.name), backend=Backend(self.backend), **counts)
        self._status("ready")

    # -- one look at the lease ----------------------------------------------

    def step(self) -> None:
        lease = read_lease(self.run_dir)
        now = self._clock()
        if lease is None or lease.until <= now:
            if self.proc is not None or self.lease is not None:
                self.stop()
                self.lease = None
                self.restarts = 0
                self.failed_key = None
                self._status("stopped")
            return
        same = self.lease is not None and (
            self.lease.model,
            self.lease.version,
            self.lease.backend,
        ) == (lease.model, lease.version, lease.backend)
        if same:
            self.lease = lease  # a later "until" only
            if self.failed_key is not None:
                return  # failed for this lease: wait for a new one
            if self.proc is not None and self.proc.poll() is not None:
                code = self.proc.returncode
                safelog.emit(CAPTIONER_EXITED, exit_code=code, restarts=self.restarts)
                self.proc = None
                if self.restarts >= MAX_RESTARTS:
                    self.failed_key = (lease, Code.CRASHED)
                    self._status("failed", code=Code.CRASHED, exit_code=code)
                    return
                self.restarts += 1
                self.start(lease)
            return
        self.restarts = 0
        self.failed_key = None
        self.start(lease)

    def run_forever(self, poll_s: float = 2.0) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.run_dir, 0o700)
        self._status("stopped")
        try:
            while True:
                self.step()
                self._sleep(poll_s)
        finally:
            self.stop()
