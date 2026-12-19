"""Find out what this machine can run, without loading any model.

Reads sysfs and /dev only. The result holds counts, sizes, booleans and GPU
architecture names, so it is safe to log and to share.
"""

from __future__ import annotations

import ctypes.util
import importlib.util
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import Backend

AMD_VENDOR = "0x1002"

# GPUs that ROCm often does not list, and the officially supported relative
# whose kernels work on them. Used only when the operator leaves the override
# on "auto" and the plain ROCm attempt fails in the speed test.
GFX_OVERRIDES: dict[str, str] = {
    "gfx1101": "11.0.0",
    "gfx1102": "11.0.0",
    "gfx1103": "11.0.0",  # Radeon 780M / 760M (Phoenix, Hawk Point)
    "gfx1150": "11.0.0",
    "gfx1151": "11.0.0",
    "gfx1031": "10.3.0",
    "gfx1032": "10.3.0",
    "gfx1035": "10.3.0",  # Radeon 680M (Rembrandt)
    "gfx1036": "10.3.0",
}


@dataclass
class GpuInfo:
    gfx: str | None = None
    vram_mb: int | None = None  # dedicated, or the BIOS carve-out on an APU
    gtt_mb: int | None = None  # system memory the GPU may also use


@dataclass
class Probe:
    cpu_threads: int = 1
    ram_mb: int | None = None
    render_nodes: int = 0
    kfd: bool = False
    vulkan_loader: bool = False
    gpus: list[GpuInfo] = field(default_factory=list)
    ort_providers: list[str] = field(default_factory=list)
    webgpu_plugin: bool = False
    hsa_override_env: str | None = None
    llama_builds: dict[str, bool] = field(default_factory=dict)

    def available(self) -> dict[Backend, bool]:
        return {
            Backend.CPU: True,
            Backend.VULKAN: self.render_nodes > 0 and self.vulkan_loader and self.webgpu_plugin,
            Backend.ROCM: self.kfd and "MIGraphXExecutionProvider" in self.ort_providers,
        }

    def suggested_override(self) -> str | None:
        for g in self.gpus:
            if g.gfx in GFX_OVERRIDES:
                return GFX_OVERRIDES[g.gfx]
        return None

    def as_dict(self) -> dict[str, object]:
        d = asdict(self)
        d["available"] = {k.value: v for k, v in self.available().items()}
        d["suggested_override"] = self.suggested_override()
        return d


def gfx_name(target_version: int) -> str | None:
    """Turn KFD's gfx_target_version (110003) into an architecture name (gfx1103)."""
    if target_version <= 0:
        return None
    major, rest = divmod(target_version, 10000)
    minor, step = divmod(rest, 100)
    return f"gfx{major}{minor}{step:x}"


def _read(p: Path) -> str | None:
    try:
        return p.read_text().strip()
    except OSError:
        return None


def _mb(p: Path) -> int | None:
    v = _read(p)
    return int(v) // (1024 * 1024) if v and v.isdigit() else None


def probe(root: Path = Path("/"), llama_dirs: dict[str, Path] | None = None) -> Probe:
    """Inspect the machine. ``root`` lets tests point at a fake sysfs."""
    pr = Probe(cpu_threads=os.cpu_count() or 1)
    meminfo = _read(root / "proc/meminfo") or ""
    m = re.search(r"^MemTotal:\s+(\d+) kB", meminfo, re.M)
    if m:
        pr.ram_mb = int(m.group(1)) // 1024

    dri = root / "dev/dri"
    pr.render_nodes = len(list(dri.glob("renderD*"))) if dri.exists() else 0
    pr.kfd = (root / "dev/kfd").exists()

    # GPU architecture from the KFD topology (present when amdgpu is loaded).
    nodes = root / "sys/class/kfd/kfd/topology/nodes"
    gfx: list[str] = []
    if nodes.exists():
        for props in sorted(nodes.glob("*/properties")):
            m = re.search(r"^gfx_target_version (\d+)$", _read(props) or "", re.M)
            name = gfx_name(int(m.group(1))) if m else None
            if name:
                gfx.append(name)

    # Memory from the DRM device, for AMD cards only.
    drm = root / "sys/class/drm"
    cards = sorted(p for p in drm.glob("card[0-9]*") if "-" not in p.name) if drm.exists() else []
    i = 0
    for card in cards:
        dev = card / "device"
        if _read(dev / "vendor") != AMD_VENDOR:
            continue
        pr.gpus.append(
            GpuInfo(
                gfx=gfx[i] if i < len(gfx) else None,
                vram_mb=_mb(dev / "mem_info_vram_total"),
                gtt_mb=_mb(dev / "mem_info_gtt_total"),
            )
        )
        i += 1

    if root == Path("/"):
        pr.vulkan_loader = ctypes.util.find_library("vulkan") is not None
        pr.webgpu_plugin = importlib.util.find_spec("onnxruntime_ep_webgpu") is not None
        try:
            import onnxruntime as ort

            pr.ort_providers = sorted(ort.get_available_providers())
        except ImportError:
            pr.ort_providers = []
    ov = os.environ.get("HSA_OVERRIDE_GFX_VERSION")
    pr.hsa_override_env = ov if ov and re.fullmatch(r"\d+\.\d+\.\d+", ov) else None
    for name, d in (llama_dirs or {}).items():
        pr.llama_builds[name] = (d / "llama-bench").is_file()
    return pr
