import pytest
from pydantic import ValidationError

from sifter.config import Config, UrlPolicyError, check_instance_url, load
from sifter.secrets import SecretMissing, SecretStore


@pytest.mark.parametrize(
    "url",
    [
        "http://immich-server:2283",
        "http://192.168.1.10:2283",
        "http://10.0.0.5",
        "http://127.0.0.1:2283",
        "http://100.101.102.103:2283",
        "http://photos.lan",
        "http://nas.home.arpa",
        "https://photos.example.com",
    ],
)
def test_allowed_urls(url):
    check_instance_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://photos.example.com",
        "http://8.8.8.8",
        "ftp://immich",
        "http://user:pw@immich-server",
        "http://immich-server/?x=1",
        "file:///etc/passwd",
    ],
)
def test_refused_urls(url):
    with pytest.raises(UrlPolicyError):
        check_instance_url(url)


def test_example_config_loads():
    from pathlib import Path

    cfg = load(Path(__file__).parent.parent / "config" / "sifter.example.toml")
    assert cfg.instances and cfg.rails.max_writes_per_run == 2000


def test_unknown_keys_refused():
    with pytest.raises(ValidationError):
        Config.model_validate({"rails": {"max_writes": 1}})


def test_instance_names_are_slugs():
    with pytest.raises(ValidationError):
        Config.model_validate(
            {"instances": [{"name": "My Photos", "url": "http://immich", "key_file": "k"}]}
        )


def test_missing_config_gives_defaults(tmp_path):
    cfg = load(tmp_path / "nope.toml")
    assert cfg.sifter.parent_tag == "Sifter"


def test_secrets(tmp_path):
    s = SecretStore(tmp_path)
    with pytest.raises(SecretMissing):
        s.read("main.key")
    (tmp_path / "dir.key").mkdir()  # a bind mount of a missing file
    with pytest.raises(SecretMissing):
        s.read("dir.key")
    k = tmp_path / "main.key"
    k.write_text("abc\n")
    k.chmod(0o644)
    with pytest.raises(SecretMissing):
        s.read("main.key")  # world-readable keys are refused
    k.chmod(0o600)
    assert s.read("main.key") == "abc"
    with pytest.raises(SecretMissing):
        s.read("../main.key")
    assert "abc" not in str(SecretMissing())
