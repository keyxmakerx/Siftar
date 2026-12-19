from pathlib import Path

import pytest
from pydantic import ValidationError

from siftar.models import store as ms
from siftar.models.fetcher import Fetcher, Refusal, Refused, host_allowed
from siftar.models.manifest import Manifest, dump_manifest, load_manifest
from siftar.models.store import ModelStatus, ModelStore, sniff_ok
from siftar.testing.mock_hf import (
    FAKE_GGUF,
    FAKE_LABELS,
    FAKE_ONNX,
    REPO,
    REVISION,
    MockHF,
    sha256,
)

BASE = {
    "name": "example-tagger",
    "version": "1.0.0",
    "task": "tag",
    "format": "onnx",
    "output": "multilabel",
    "license": "apache-2.0",
    "source": {"repo": REPO, "revision": REVISION},
    "files": [
        {"path": "model.onnx", "role": "model"},
        {"path": "selected_tags.csv", "role": "labels"},
    ],
}


def manifest(**over) -> Manifest:
    return Manifest.model_validate({**BASE, **over})


def write(tmp: Path, m: Manifest) -> Path:
    p = tmp / f"{m.key}.toml"
    p.write_text(dump_manifest(m))
    return p


# -- manifests ----------------------------------------------------------------


@pytest.mark.parametrize("bad", ["model.bin", "model.pt", "weights.pkl", "x.ckpt", "x.npz"])
def test_pickle_formats_refused(bad):
    with pytest.raises(ValidationError):
        manifest(files=[{"path": bad, "role": "model"}])


@pytest.mark.parametrize("bad", ["../model.onnx", "/etc/model.onnx", ".hidden.onnx", "a\\b.onnx"])
def test_paths_must_stay_inside(bad):
    with pytest.raises(ValidationError):
        manifest(files=[{"path": bad, "role": "model"}])


def test_one_model_file_matching_the_format():
    with pytest.raises(ValidationError):
        manifest(files=[{"path": "selected_tags.csv", "role": "labels"}])
    with pytest.raises(ValidationError):
        manifest(format="gguf")
    with pytest.raises(ValidationError):
        manifest(source={"repo": REPO, "revision": "main"})  # must be a commit


def test_round_trip(tmp_path):
    m = manifest()
    assert load_manifest(write(tmp_path, m)) == m
    assert not m.locked


def test_add_manifest_never_changes_a_version(tmp_path):
    store = ModelStore(tmp_path / "models")
    m = manifest()
    store.add_manifest(write(tmp_path, m))
    store.add_manifest(write(tmp_path, m))  # same bytes is fine
    changed = manifest(license="mit")
    with pytest.raises(ValueError):
        store.add_manifest(write(tmp_path, changed))


# -- fetcher ------------------------------------------------------------------


def test_host_allowlist():
    assert host_allowed("https://huggingface.co/x")
    assert host_allowed("https://cdn-lfs.hf.co/x")
    assert host_allowed("https://cas-bridge.xethub.hf.co/x")
    assert not host_allowed("http://huggingface.co/x")
    assert not host_allowed("https://huggingface.co.evil.example/x")
    assert not host_allowed("https://evilhuggingface.co/x")
    assert not host_allowed("https://user:pw@huggingface.co/x")
    assert not host_allowed("https://huggingface.co:8443/x")


def test_lock_then_fetch_then_sync(tmp_path, conn, logbuf):
    hf = MockHF()
    store = ModelStore(tmp_path / "models")
    with Fetcher(store, transport=hf.transport) as f:
        locked = f.lock(manifest())
        assert locked.locked
        assert locked.model_file().sha256 == sha256(FAKE_ONNX)
        store.add_manifest(write(tmp_path, locked))
        rep = f.fetch(locked)
    assert rep.ok and rep.files == 2
    final = store.final_dir(locked)
    assert (final / "model.onnx").read_bytes() == FAKE_ONNX
    assert not (final / "model.onnx").stat().st_mode & 0o222  # read-only
    assert not store.staged_dir(locked).exists()
    assert any("cdn-lfs.hf.co" in u for u in hf.requests)

    assert ms.sync_receipts(conn, store)["verified"] == 1
    assert ms.status(conn, "example-tagger", "1.0.0") is ModelStatus.VERIFIED
    assert ms.sync_receipts(conn, store)["skipped"] == 1


def test_tampered_download_refused_and_cleaned(tmp_path, logbuf):
    hf = MockHF()
    store = ModelStore(tmp_path / "models")
    with Fetcher(store, transport=hf.transport) as f:
        locked = f.lock(manifest())
        hf.tamper.add("model.onnx")
        rep = f.fetch(locked)
    assert not rep.ok and rep.refused == {"model.onnx": Refusal.HASH}
    assert not list(store.staged_dir(locked).glob("*.partial"))
    assert not store.final_dir(locked).exists()
    assert not list(store.receipts.glob("*.json"))


def test_pinned_hash_disagreeing_with_upstream_refused(tmp_path):
    hf = MockHF()
    store = ModelStore(tmp_path / "models")
    wrong = manifest(
        files=[
            {"path": "model.onnx", "role": "model", "sha256": "0" * 64},
            {"path": "selected_tags.csv", "role": "labels"},
        ]
    )
    with Fetcher(store, transport=hf.transport) as f, pytest.raises(Refused) as e:
        f.lock(wrong)
    assert e.value.why is Refusal.HASH


def test_small_file_checked_against_git_oid(tmp_path):
    hf = MockHF()
    hf.tamper.add("selected_tags.csv")
    store = ModelStore(tmp_path / "models")
    with Fetcher(store, transport=hf.transport) as f, pytest.raises(Refused) as e:
        f.lock(manifest())
    assert e.value.why is Refusal.LISTING


def test_redirect_off_allowlist_refused(tmp_path, logbuf):
    hf = MockHF(redirect_to="https://evil.example")
    store = ModelStore(tmp_path / "models")
    with Fetcher(store, transport=hf.transport) as f:
        locked = f.lock(
            manifest().model_copy(
                update={
                    "files": [
                        manifest()
                        .files[0]
                        .model_copy(update={"sha256": sha256(FAKE_ONNX), "bytes": len(FAKE_ONNX)}),
                        manifest()
                        .files[1]
                        .model_copy(
                            update={"sha256": sha256(FAKE_LABELS), "bytes": len(FAKE_LABELS)}
                        ),
                    ]
                }
            )
        )
        rep = f.fetch(locked)
    assert rep.refused == {"model.onnx": Refusal.HOST}
    assert not any("evil.example" in u for u in hf.requests)


def test_unlocked_manifest_not_fetched(tmp_path):
    with Fetcher(ModelStore(tmp_path), transport=MockHF().transport) as f, pytest.raises(Refused):
        f.fetch(manifest())


def test_oversize_stream_refused(tmp_path):
    hf = MockHF()
    store = ModelStore(tmp_path / "models")
    with Fetcher(store, transport=hf.transport) as f:
        locked = f.lock(manifest())
        small = locked.model_copy(
            update={"files": [locked.files[0].model_copy(update={"bytes": 10}), locked.files[1]]}
        )
        rep = f.fetch(small)
    assert rep.refused["model.onnx"] is Refusal.TOO_LARGE


# -- content sniffing ---------------------------------------------------------


def test_sniff(tmp_path):
    from siftar.models.manifest import FileRole, Format

    cases = [
        (b"\x80\x04pickle", "m.onnx", FileRole.MODEL, Format.ONNX, False),
        (b"PK\x03\x04zip", "m.onnx", FileRole.MODEL, Format.ONNX, False),
        (FAKE_ONNX, "m.onnx", FileRole.MODEL, Format.ONNX, True),
        (FAKE_GGUF, "m.gguf", FileRole.MODEL, Format.GGUF, True),
        (b"NOTG", "m.gguf", FileRole.MODEL, Format.GGUF, False),
        (FAKE_LABELS, "l.csv", FileRole.LABELS, Format.ONNX, True),
        (b"a\x00b", "l.csv", FileRole.LABELS, Format.ONNX, False),
    ]
    for data, name, role, fmt, want in cases:
        p = tmp_path / name
        p.write_bytes(data)
        assert sniff_ok(p, role, fmt) is want, name


# -- status flow --------------------------------------------------------------


def test_status_flow_activate_and_rollback(conn, logbuf):
    v1 = manifest(version="1.0.0")
    v2 = manifest(version="2.0.0")
    for m in (v1, v2):
        ms.record(conn, m, ModelStatus.VERIFIED)
    with pytest.raises(ms.ModelError):
        ms.activate(conn, "example-tagger", "1.0.0")  # not tested yet
    ms.record_test(conn, "example-tagger", "1.0.0", passed=True, counts={"images": 20})
    ms.activate(conn, "example-tagger", "1.0.0")
    assert ms.active_version(conn, "example-tagger") == "1.0.0"
    ms.record_test(conn, "example-tagger", "2.0.0", passed=True, counts={"images": 20})
    ms.activate(conn, "example-tagger", "2.0.0")
    assert ms.status(conn, "example-tagger", "1.0.0") is ModelStatus.RETIRED
    assert ms.rollback(conn, "example-tagger") == "1.0.0"
    assert ms.active_version(conn, "example-tagger") == "1.0.0"
    assert ms.status(conn, "example-tagger", "2.0.0") is ModelStatus.HELD


def test_failed_self_test_holds(conn):
    m = manifest()
    ms.record(conn, m, ModelStatus.VERIFIED)
    ms.record_test(conn, m.name, m.version, passed=False, counts={"schema_errors": 3})
    assert ms.status(conn, m.name, m.version) is ModelStatus.HELD
    with pytest.raises(ms.ModelError):
        ms.activate(conn, m.name, m.version)


def test_cli_models_flow(tmp_path, monkeypatch, logbuf):
    import io
    import json
    from contextlib import redirect_stdout

    from siftar import cli
    from siftar.models import fetcher as fmod

    hf = MockHF()
    real = fmod.Fetcher
    monkeypatch.setattr(cli, "Fetcher", lambda store: real(store, transport=hf.transport))
    conf = tmp_path / "siftar.toml"
    conf.write_text(
        f'[siftar]\ndata_dir = "{tmp_path / "data"}"\n[models]\ndir = "{tmp_path / "models"}"\n'
    )
    src = write(tmp_path, manifest())

    def run(*argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--config", str(conf), *argv])
        text = out.getvalue()
        return code, json.loads(text) if text else None

    assert run("models", "add", str(src))[1] == {"added": "example-tagger@1.0.0", "locked": False}
    assert run("models", "list")[1]["models"] == {"example-tagger@1.0.0": "unlocked"}
    assert run("models", "lock", "example-tagger@1.0.0")[0] == 0
    assert run("models", "fetch")[1] == {"fetched": {"example-tagger@1.0.0": "ok"}}
    assert run("models", "fetch")[1] == {"fetched": {"example-tagger@1.0.0": "present"}}
    assert run("models", "sync")[1]["verified"] == 1
    assert run("models", "list")[1]["models"] == {"example-tagger@1.0.0": "verified"}
    code, out = run("models", "activate", "example-tagger@1.0.0")
    assert code == 2  # not self-tested yet


def test_cli_reports_bad_manifest_fields_not_values(tmp_path, capsys, logbuf):
    from siftar import cli

    bad = tmp_path / "bad.toml"
    bad.write_text('name = "Bad Name"\n')
    conf = tmp_path / "siftar.toml"
    conf.write_text(f'[models]\ndir = "{tmp_path / "models"}"\n')
    assert cli.main(["--config", str(conf), "models", "add", str(bad)]) == 2
    out = capsys.readouterr().out
    assert "name" in out and "Bad Name" not in out
