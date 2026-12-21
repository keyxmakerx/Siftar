"""Hydra (``rr_hydra2``) safetensors -> ONNX, with Siftar's own torch code.

The network is SigLIP2 so400m with NaFlex patch input (27 blocks, width 1152,
a learned 16 x 16 position grid resized to each picture's patch grid), then an
attention pool with one query per label and a linear head that gives one logit
per label. Written from the published architecture (Apache-2.0, Project
RedRocket); no code from the model's repository is imported or run.

The ONNX model takes ``patches`` [1, rows, cols, 768] (scoring/imaging.py,
``resize = "naflex"``) and returns ``logits`` [1, labels]. The position grid is
resized inside the graph with the same antialiased bilinear weights as torch's
``interpolate(..., antialias=True)``, written as two small matrix products so
every ONNX runtime can run it.

Needs torch, safetensors and onnx: run only in the converter image.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..failures import ErrorCode
from . import ConvertError, Header, Recipe, Step, read_header

PATCH = 16
MAX_PATCHES = 1024
GRID = 16
LABEL_SLICE = 1024  # labels pooled at a time (memory; see Pool.forward)


@dataclass(frozen=True)
class Dims:
    """Network sizes. HYDRA2 is the published model; tests use a tiny one."""

    width: int = 1152
    depth: int = 27
    heads: int = 16
    mlp: int = 4304
    pool_dim: int = 2048
    pool_head: int = 64
    pool_ff: int = 5120


HYDRA2 = Dims()
# Shapes the parity check runs at: square, wide and tall patch grids.
CHECK_GRIDS: tuple[tuple[int, int], ...] = ((32, 32), (12, 80), (45, 20))


def _torch() -> Any:
    import torch

    return torch


def labels_from_metadata(meta: dict[str, str]) -> list[tuple[str, str]]:
    """(name, category) per output, in order, from the file's own metadata."""
    raw = meta.get("classifier.labels", "")
    out: list[tuple[str, str]] = []
    for row in raw.split("\n"):
        fields = row.split(" ")
        if len(fields) < 2 or not fields[0] or not fields[1]:
            raise ConvertError(ErrorCode.MODEL_OUTPUT)
        out.append((fields[0], fields[1]))
    if not out:
        raise ConvertError(ErrorCode.MODEL_OUTPUT)
    return out


def labels_csv(labels: list[tuple[str, str]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["name", "category"])
    w.writerows(labels)
    return buf.getvalue().encode("utf-8")


def check_header(h: Header, recipe: Recipe, d: Dims = HYDRA2) -> int:
    """Check the file is the architecture the recipe names. Returns the label count."""
    if h.metadata.get("modelspec.architecture") != recipe.architecture:
        raise ConvertError(ErrorCode.MODEL_OUTPUT)
    n = len(labels_from_metadata(h.metadata))
    want = {
        "embeds.pos_embed": [1, GRID, GRID, d.width],
        "embeds.proj.weight": [d.width, PATCH * PATCH * 3],
        "attn_pool.q": [d.pool_dim // d.pool_head, n, d.pool_head],
        "head.weight": [n, d.pool_dim],
    }
    for name, shape in want.items():
        if name not in h.tensors or list(h.tensors[name]["shape"]) != shape:
            raise ConvertError(ErrorCode.MODEL_OUTPUT)
    return n


# -- the network -----------------------------------------------------------------


def aa_weights(torch: Any, out_size: Any, in_size: int, dtype: Any = None) -> Any:
    """[out, in] weights of torch's antialiased bilinear resize (align_corners=False).

    For each output position: centre = scale * (i + 0.5), a triangle filter
    widened by the scale when shrinking, then normalised to sum to one. The
    same numbers as aten's ``_upsample_bilinear2d_aa``, written with plain ops
    so the export keeps ``out_size`` dynamic.
    """
    dtype = dtype or torch.float32
    i = torch.arange(out_size, dtype=dtype)
    j = torch.arange(in_size, dtype=dtype)
    scale = torch.full((), float(in_size), dtype=dtype) / out_size
    support = torch.clamp(scale, min=1.0)
    centre = scale * (i + 0.5)
    x = (j[None, :] - centre[:, None] + 0.5) / support
    w = torch.clamp(1.0 - torch.abs(x), min=0.0)
    return w / w.sum(dim=1, keepdim=True)


def build(n_labels: int, d: Dims = HYDRA2) -> Any:
    """An empty hydra2 network (float32) whose state dict matches the file."""
    torch = _torch()
    nn = torch.nn
    F = torch.nn.functional

    def rms(x: Any) -> Any:  # RMSNorm, eps 1e-5, no weights
        return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + 1e-5)

    class Embeds(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.pos_embed = nn.Parameter(torch.zeros(1, GRID, GRID, d.width))
            self.proj = nn.Linear(PATCH * PATCH * 3, d.width)

        def forward(self, patches: Any) -> Any:  # [1, R, C, 768] -> [1, R*C, W]
            rows, cols = patches.shape[1], patches.shape[2]
            dt = self.pos_embed.dtype
            wr = aa_weights(torch, rows, GRID, dt)  # [R, 16]
            wc = aa_weights(torch, cols, GRID, dt)  # [C, 16]
            grid = self.pos_embed[0]  # [16, 16, W]
            pos = torch.matmul(wr, grid.reshape(GRID, GRID * d.width)).reshape(-1, GRID, d.width)
            pos = torch.matmul(wc, pos)  # [R, C, W]
            x = self.proj(patches) + pos[None]
            return x.reshape(1, -1, d.width)

    class Attn(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.qkv = nn.Linear(d.width, 3 * d.width)
            self.proj = nn.Linear(d.width, d.width)

        def forward(self, x: Any) -> Any:
            s = x.shape[1]
            qkv = self.qkv(x).reshape(1, s, 3, d.heads, d.width // d.heads).permute(2, 0, 3, 1, 4)
            q, k, v = qkv[0], qkv[1], qkv[2]
            a = torch.softmax(
                torch.matmul(q, k.transpose(-1, -2)) / math.sqrt(d.width // d.heads), -1
            )
            y = torch.matmul(a, v).transpose(1, 2).reshape(1, s, d.width)
            return self.proj(y)

    class Mlp(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.fc1 = nn.Linear(d.width, d.mlp)
            self.fc2 = nn.Linear(d.mlp, d.width)

        def forward(self, x: Any) -> Any:
            return self.fc2(F.gelu(self.fc1(x), approximate="tanh"))

    class Block(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.norm1 = nn.LayerNorm(d.width, eps=1e-5)
            self.attn = Attn()
            self.norm2 = nn.LayerNorm(d.width, eps=1e-5)
            self.mlp = Mlp()

        def forward(self, x: Any) -> Any:
            x = x + self.attn(self.norm1(x))
            return x + self.mlp(self.norm2(x))

    class Glu(nn.Module):  # softplus-gated, no bias
        def __init__(self, d_in: int, d_hidden: int) -> None:
            super().__init__()
            self.weight = nn.Parameter(torch.zeros(2 * d_hidden, d_in))

        def forward(self, x: Any) -> Any:
            a, b = torch.matmul(x, self.weight.t()).chunk(2, dim=-1)
            return F.softplus(a) * b

    class FeedForward(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.proj_in = Glu(d.pool_dim, d.pool_ff)
            self.proj_out = nn.Linear(d.pool_ff, d.pool_dim, bias=False)

        def forward(self, x: Any) -> Any:
            x = F.layer_norm(x, (d.pool_dim,), eps=1e-5)  # no weights
            return self.proj_out(self.proj_in(x))

    def heads(x: Any) -> Any:  # [1, S, 2048] -> [1, 32, S, 64]
        return x.reshape(1, x.shape[1], d.pool_dim // d.pool_head, d.pool_head).transpose(1, 2)

    def merge(x: Any) -> Any:  # [1, 32, N, 64] -> [1, N, 2048]
        return x.transpose(1, 2).reshape(1, x.shape[2], d.pool_dim)

    def attend(q: Any, k: Any, v: Any) -> Any:
        a = torch.softmax(torch.matmul(q, k.transpose(-1, -2)) / math.sqrt(d.pool_head), -1)
        return torch.matmul(a, v)

    class MidBlock(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.q_proj = nn.Linear(d.pool_dim, d.pool_dim, bias=False)
            self.o_proj = nn.Linear(d.pool_dim, d.pool_dim, bias=False)
            self.ff = FeedForward()

        def forward(self, x: Any, k: Any, v: Any) -> Any:
            q = rms(heads(self.q_proj(x)))
            x = x + self.o_proj(merge(attend(q, k, v)))
            return x + self.ff(x)

    class Pool(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.q = nn.Parameter(torch.zeros(d.pool_dim // d.pool_head, n_labels, d.pool_head))
            self.kv = nn.Linear(d.width, 2 * d.pool_dim, bias=False)
            self.ff = FeedForward()
            self.mid_blocks = nn.ModuleList([MidBlock()])

        def keys(self, x: Any) -> tuple[Any, Any]:
            kv = self.kv(x)
            return rms(heads(kv[..., : d.pool_dim])), heads(kv[..., d.pool_dim :])

        def forward(self, k: Any, v: Any, start: int, stop: int) -> Any:
            # Every label's query is independent of the others, so labels are
            # pooled in slices: the attention for 8,900 queries at once would
            # need several GB of memory on its own.
            y = merge(attend(self.q[None, :, start:stop], k, v))
            y = y + self.ff(y)
            for blk in self.mid_blocks:
                y = blk(y, k, v)
            return y

    class Head(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.weight = nn.Parameter(torch.zeros(n_labels, d.pool_dim))

        def forward(self, x: Any, start: int, stop: int) -> Any:  # [1, n, 2048] -> [1, n]
            return (x * self.weight[None, start:stop]).sum(-1)

    class Hydra(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.embeds = Embeds()
            self.blocks = nn.ModuleList([Block() for _ in range(d.depth)])
            self.norm = nn.LayerNorm(d.width, eps=1e-5)
            self.attn_pool = Pool()
            self.head = Head()

        def forward(self, patches: Any) -> Any:
            x = self.embeds(patches)
            for blk in self.blocks:
                x = blk(x)
            k, v = self.attn_pool.keys(self.norm(x))
            parts = [
                self.head(
                    self.attn_pool(k, v, a, min(a + LABEL_SLICE, n_labels)),
                    a,
                    min(a + LABEL_SLICE, n_labels),
                )
                for a in range(0, n_labels, LABEL_SLICE)
            ]
            return torch.cat(parts, dim=1)

    return Hydra().eval()


def load(path: Path, recipe: Recipe, d: Dims = HYDRA2) -> tuple[Any, list[tuple[str, str]]]:
    """The network with the file's weights (float32), and its labels."""
    from safetensors import safe_open

    torch = _torch()
    h = read_header(path)
    n = check_header(h, recipe, d)
    net = build(n, d)
    want = net.state_dict()
    got: dict[str, Any] = {}
    with safe_open(str(path), framework="pt", device="cpu") as fh:
        for key in fh.keys():  # noqa: SIM118 - safe_open is not a mapping
            if key == "validation":
                continue  # the publisher's own threshold table; not part of the network
            got[key] = fh.get_tensor(key).to(torch.float32)
    if set(got) != set(want) or any(got[k].shape != want[k].shape for k in want):
        raise ConvertError(ErrorCode.MODEL_OUTPUT)
    net.load_state_dict(got, strict=True)
    net.requires_grad_(False)
    return net, labels_from_metadata(h.metadata)


# -- export and checks -------------------------------------------------------------


def generated_grids(seed: int = 11) -> list[Any]:
    """Deterministic generated inputs (no pictures of anything): [1, R, C, 768] in -1..1."""
    import numpy as np

    rng = np.random.default_rng(seed)
    out = []
    for r, c in CHECK_GRIDS:
        base = np.linspace(-1.0, 1.0, r * c * PATCH * PATCH * 3, dtype=np.float32)
        noise = rng.uniform(-0.5, 0.5, base.shape).astype(np.float32)
        out.append(np.clip(base + noise, -1.0, 1.0).reshape(1, r, c, PATCH * PATCH * 3))
    return out


def export(net: Any, out: Path) -> None:
    """Write model.onnx with its weights in model.onnx_data (one external file)."""
    import tempfile

    import onnx

    torch = _torch()
    dummy = torch.from_numpy(generated_grids()[0])
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        raw = Path(tmp) / "raw.onnx"
        torch.onnx.export(
            net,
            (dummy,),
            str(raw),
            input_names=["patches"],
            output_names=["logits"],
            dynamic_axes={"patches": {1: "rows", 2: "cols"}},
            opset_version=17,
            do_constant_folding=True,
            dynamo=False,
        )
        model = onnx.load(str(raw), load_external_data=True)
    onnx.save_model(
        model,
        str(out / "model.onnx"),
        save_as_external_data=True,
        all_tensors_to_one_file=True,
        location="model.onnx_data",
        size_threshold=1024,
    )


def parity(net: Any, model_path: Path, tol: float) -> float:
    """Largest logit difference between the torch network and the ONNX export."""
    import numpy as np
    import onnxruntime as ort

    torch = _torch()
    sess = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
    worst = 0.0
    for x in generated_grids():
        with torch.no_grad():
            want = net(torch.from_numpy(x)).numpy()
        got = sess.run(None, {"patches": x})[0]
        worst = max(worst, float(np.abs(want - got).max()))
    if not math.isfinite(worst) or worst > tol:
        raise ConvertError(ErrorCode.MODEL_OUTPUT)
    return worst


def reference_check(model_path: Path, ref: dict[str, Any], tol: float) -> float:
    """Compare the export with logits from the publisher's own code (by label number)."""
    import numpy as np
    import onnxruntime as ort

    sess = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
    idx = [int(i) for i in ref["indices"]]
    worst = 0.0
    grids = generated_grids(int(ref["seed"]))
    if len(grids) != len(ref["logits"]):
        raise ConvertError(ErrorCode.MODEL_OUTPUT)
    for x, want in zip(grids, ref["logits"], strict=True):
        got = sess.run(None, {"patches": x})[0][0, idx]
        worst = max(worst, float(np.abs(got - np.asarray(want, dtype=np.float32)).max()))
    if not math.isfinite(worst) or worst > tol:
        raise ConvertError(ErrorCode.MODEL_OUTPUT)
    return worst


def sha256_of(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    n = 0
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
            n += len(chunk)
    return h.hexdigest(), n


def manifest_toml(
    recipe: Recipe, files: dict[str, tuple[str, int, str]], *, linear_resize: bool = False
) -> str:
    """A locked manifest for the converted files: path -> (sha256, bytes, role)."""
    from ..models.manifest import Manifest, dump_manifest

    total = sum(b for _, b, _ in files.values())
    m = Manifest.model_validate(
        {
            "name": recipe.name,
            "version": recipe.version,
            "task": "tag",
            "format": "onnx",
            "output": "multilabel",
            "license": recipe.license,
            "max_total_bytes": max(total, 1),
            "min_ram_mb": 6144,
            "source": {
                "kind": "converted",
                "repo": recipe.repo,
                "revision": recipe.revision,
                "path": recipe.path,
                "sha256": recipe.sha256,
            },
            "files": [
                {"path": p, "role": role, "sha256": sha, "bytes": n}
                for p, (sha, n, role) in files.items()
            ],
            "input": {
                "resize": "naflex",
                "patch": PATCH,
                "max_patches": MAX_PATCHES,
                "channels": "rgb",
                "scale": 1.0 / 127.5,
                "mean": [1.0, 1.0, 1.0],
                "std": [1.0, 1.0, 1.0],
                "activation": "sigmoid",
                "linear_resize": linear_resize,
            },
            "labels": {"name": "name", "category": "category"},
        }
    )
    return dump_manifest(m)


def convert(
    source: Path,
    out: Path,
    recipe: Recipe,
    *,
    reference: dict[str, Any] | None = None,
    tol: float = 2e-3,
    ref_tol: float = 2e-2,
    progress: Callable[[Step], None] = lambda _s: None,
    dims: Dims = HYDRA2,
) -> dict[str, Any]:
    """Convert one checked source file into ``out``. Returns counts only."""
    sha, n = sha256_of(source)
    if sha != recipe.sha256 or n != recipe.bytes:
        raise ConvertError(ErrorCode.MODEL_OUTPUT)
    out.mkdir(parents=True, exist_ok=True)
    progress(Step.LOAD)
    net, labels = load(source, recipe, dims)
    (out / "labels.csv").write_bytes(labels_csv(labels))
    progress(Step.EXPORT)
    export(net, out)
    progress(Step.PARITY)
    worst = parity(net, out / "model.onnx", tol)
    ref_worst = None
    if reference is not None:
        progress(Step.REFERENCE)
        ref_worst = reference_check(out / "model.onnx", reference, ref_tol)
    files = {}
    for p, role in (
        ("model.onnx", "model"),
        ("model.onnx_data", "weights"),
        ("labels.csv", "labels"),
    ):
        s, b = sha256_of(out / p)
        files[p] = (s, b, role)
    # The publisher's file says how pictures were resized in training.
    linear = read_header(source).metadata.get("classifier.resize", "") == "mks2013-linear"
    (out / f"{recipe.name}@{recipe.version}.toml").write_text(
        manifest_toml(recipe, files, linear_resize=linear)
    )
    return {
        "labels": len(labels),
        "max_logit_diff_x1e6": int(worst * 1e6),
        "reference_max_diff_x1e6": None if ref_worst is None else int(ref_worst * 1e6),
        "bytes": sum(b for _, b, _ in files.values()),
    }


def load_reference(recipe: Recipe) -> dict[str, Any] | None:
    from . import RECIPES_DIR

    if recipe.reference is None:
        return None
    return json.loads((RECIPES_DIR / recipe.reference).read_text())
