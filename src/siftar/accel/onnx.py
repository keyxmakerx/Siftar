"""Open an ONNX Runtime session on a chosen backend, falling back to the CPU.

A GPU provider that fails to load, or that onnxruntime silently swaps for the
CPU, is reported as a fallback, so the speed test never credits the GPU with
CPU timings.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import Backend

MIGRAPHX = "MIGraphXExecutionProvider"
CPU = "CPUExecutionProvider"

_webgpu_registered = False
# Models that work at the same time (see worker.py) take turns on the graphics
# card, for loading too: not every provider's sessions are known to be safe to
# use from several threads, and a card does one thing at a time anyway.
_gpu = threading.RLock()


class _TakesTurns:
    """A GPU session whose runs wait for the card."""

    def __init__(self, session: Any) -> None:
        self._session = session

    def run(self, *args: Any, **kw: Any) -> Any:
        with _gpu:
            return self._session.run(*args, **kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


@dataclass
class Opened:
    session: Any
    backend: Backend
    fell_back: bool


def _options(threads: int) -> Any:
    import onnxruntime as ort

    so = ort.SessionOptions()
    so.intra_op_num_threads = max(1, threads)
    so.inter_op_num_threads = 1
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    so.log_severity_level = 3  # errors only; ORT's own messages never reach our logs
    return so


def _cpu(path: Path, threads: int) -> Any:
    import onnxruntime as ort

    return ort.InferenceSession(str(path), sess_options=_options(threads), providers=[CPU])


def _webgpu(path: Path, threads: int, adapter: int) -> Any:
    global _webgpu_registered
    import onnxruntime as ort
    import onnxruntime_ep_webgpu as webgpu  # type: ignore[import-not-found]

    if not _webgpu_registered:
        ort.register_execution_provider_library("webgpu", webgpu.get_library_path())
        _webgpu_registered = True
    devices = [d for d in ort.get_ep_devices() if d.ep_name == webgpu.get_ep_name()]
    if not devices:
        raise RuntimeError("no webgpu device")
    so = _options(threads)
    so.add_provider_for_devices([devices[0]], {"adapterIndex": str(adapter)})
    sess = ort.InferenceSession(str(path), sess_options=so)
    if webgpu.get_ep_name() not in sess.get_providers():
        raise RuntimeError("webgpu not used")
    return sess


def _migraphx(path: Path, threads: int, device: int) -> Any:
    import onnxruntime as ort

    if MIGRAPHX not in ort.get_available_providers():
        raise RuntimeError("migraphx not installed")
    sess = ort.InferenceSession(
        str(path),
        sess_options=_options(threads),
        providers=[(MIGRAPHX, {"device_id": device}), CPU],
    )
    if sess.get_providers()[0] != MIGRAPHX:
        raise RuntimeError("migraphx not used")
    return sess


def open_session(
    path: Path, backend: Backend, *, threads: int = 4, device: int = 0, allow_fallback: bool = True
) -> Opened:
    if backend is Backend.CPU:
        return Opened(_cpu(path, threads), Backend.CPU, False)
    try:
        with _gpu:
            open_on = _webgpu if backend is Backend.VULKAN else _migraphx
            return Opened(_TakesTurns(open_on(path, threads, device)), backend, False)
    except Exception:  # noqa: BLE001 - any GPU failure means: use the CPU
        if not allow_fallback:
            raise
        return Opened(_cpu(path, threads), Backend.CPU, True)
