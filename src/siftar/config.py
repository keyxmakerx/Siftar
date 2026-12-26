"""Configuration, loaded from a TOML file.

Config and rules live in files the operator keeps in version control, not in
the control API. Every value has a safe default; writes are off (dry run) until
the operator turns them on per job.
"""

from __future__ import annotations

import enum
import ipaddress
import os
import re
import tomllib
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
TagSegment = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.+-]{0,63}$")]

# A bare address: local@domain, printable ASCII, no spaces, quotes or angle
# brackets, so it can't carry a display name or a second header.
PLAIN_ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")
PLAIN_ADDRESS_MAX = 254

DEFAULT_CONFIG_PATH = Path("/etc/siftar/siftar.toml")
CONFIG_ENV = "SIFTAR_CONFIG"
KEYRING_ENV = "SIFTAR_KEYRING_DIR"
DEFAULT_KEYRING_DIR = Path("/keyring")


class Role(enum.StrEnum):
    TAG = "tag"
    REORGANIZE = "reorganize"
    SOURCE = "source"
    TARGET = "target"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


KeyFile = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]


class InstanceConfig(_Strict):
    name: Slug
    url: str
    # Either a key file in secrets_dir (servers set in this file), or a key the
    # web page sealed for the worker (servers added on the web page, kept in
    # the database; see server_settings.py). Exactly one is set.
    key_file: KeyFile | None = None
    key_sealed: str | None = Field(None, repr=False)
    roles: list[Role] = Field(default_factory=lambda: [Role.TAG])
    ml_url: str | None = None

    @model_validator(mode="after")
    def _one_key(self) -> InstanceConfig:
        if (self.key_file is None) == (self.key_sealed is None):
            raise ValueError("instance needs a key_file")
        return self

    @property
    def from_web(self) -> bool:
        return self.key_sealed is not None

    @field_validator("url", "ml_url")
    @classmethod
    def _url_policy(cls, v: str | None) -> str | None:
        if v is None:
            return v
        check_instance_url(v)
        return v.rstrip("/")


class RailsConfig(_Strict):
    writes_per_minute: int = Field(60, ge=1, le=6000)
    max_writes_per_run: int = Field(2000, ge=1)
    max_tags_per_asset: int = Field(25, ge=1, le=200)
    same_tag_ratio: float = Field(0.9, gt=0, le=1)
    same_tag_min_assets: int = Field(200, ge=1)
    same_tag_exempt: list[str] = Field(default_factory=lambda: ["Style", "Rating"])
    shift_ratio: float = Field(0.3, gt=0, le=1)
    destructive_cap: int = Field(200, ge=0)
    # Album merges and adoptions per run: items moved plus albums adopted.
    album_cap: int = Field(100, ge=0)
    large_change_ratio: float = Field(0.25, gt=0, le=1)
    # Rules on new uploads: a rule may match this much more of the last
    # same_tag_min_assets new items than of the library (0.5 = 50 points).
    rule_jump_ratio: float = Field(0.5, gt=0, le=1)


class BreakerSettings(_Strict):
    consecutive_failures: int = Field(5, ge=1)
    cooldown_s: float = Field(300, ge=1)
    health_window_s: float = Field(300, ge=10)


class TimeoutsConfig(_Strict):
    http_s: float = Field(30, gt=0)
    inference_s: float = Field(120, gt=0)
    video_extract_s: float = Field(300, gt=0)


class RetryConfig(_Strict):
    schedule_s: list[int] = Field(default_factory=lambda: [300, 1800, 10800])


class UpdatePolicy(enum.StrEnum):
    OFF = "off"  # never fetch new versions on its own
    NOTIFY = "notify"  # fetch and test, then ask before switching
    AUTO = "auto"  # switch when agreement and safety checks pass


class ModelsConfig(_Strict):
    dir: Path = Path("/models")
    update_policy: UpdatePolicy = UpdatePolicy.NOTIFY
    agreement_threshold: float = Field(0.95, gt=0, le=1)
    # How often the fetcher looks for new versions of followed models.
    check_every_h: int = Field(24, ge=1, le=24 * 30)
    # Public, safe-for-work pictures with an expect.toml, used to test new
    # versions. Never pictures from the library.
    test_images: Path | None = None


class AccelConfig(_Strict):
    backend: Literal["auto", "cpu", "vulkan", "rocm"] = "auto"
    # "auto" tries ROCm as is, then with the override suggested for this GPU.
    hsa_override: Annotated[str, StringConstraints(pattern=r"^(auto|off|\d+\.\d+\.\d+)$")] = "auto"
    cpu_threads: int = Field(4, ge=1, le=256)
    llama_cpp: dict[Literal["cpu", "vulkan", "rocm"], Path] = Field(default_factory=dict)


class ApiConfig(_Strict):
    host: str = "127.0.0.1"  # keep on 127.0.0.1 until first-run setup is done
    port: int = Field(8780, ge=1, le=65535)
    # The address people type to open the page, when a reverse proxy sits in
    # front (for example "https://siftar.example.org"). Passkeys are tied to
    # it, and a browser's requests must come from it. Unset: the address the
    # browser used, checked against the Host header.
    public_url: str | None = None
    # No longer used: sign-in is set up on the web page. Kept so old config
    # files still load.
    admin_key_file: Annotated[
        str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    ] = "admin.key"

    @field_validator("public_url")
    @classmethod
    def _public_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        parts = urlsplit(v.strip())
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError("public_url must look like https://host or https://host:port")
        return browser_origin(v)


class MailConfig(_Strict):
    """Outgoing mail, for "Forgot password" links. Off unless host and
    from_address are set. The SMTP password lives in its own file in the
    secrets folder, mounted into the web service only."""

    host: str | None = None
    port: int = Field(587, ge=1, le=65535)
    security: Literal["starttls", "tls", "none"] = "starttls"
    from_address: str | None = None
    username: str | None = None
    password_file: Annotated[
        str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    ] = "smtp.password"  # noqa: S105 (a file name, not a password)
    timeout_s: float = Field(10, gt=0, le=60)

    @property
    def configured(self) -> bool:
        return bool(self.host and self.from_address)

    @model_validator(mode="after")
    def _plain_only_locally(self) -> MailConfig:
        # Unencrypted SMTP only to a relay on this machine.
        if self.security == "none" and self.host not in (None, "localhost", "127.0.0.1", "::1"):
            raise ValueError("mail security = none is only allowed for localhost")
        return self

    @field_validator("host")
    @classmethod
    def _host(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v or any(c in v for c in "/ @:\t\r\n"):
            raise ValueError("mail host must be a bare host name")
        return v

    @field_validator("from_address")
    @classmethod
    def _from(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not PLAIN_ADDRESS.fullmatch(v):
            raise ValueError("from_address must be a plain email address")
        return v


class NotifyConfig(_Strict):
    """Notifications when something waits for the operator (see notify/).

    Each channel is off until it is set up here *and* switched on in
    Settings > Notifications after a passed test. Email goes to the account's
    address through ``[mail]``. A webhook or push address can hold a token,
    so it lives in its own file in the secrets folder, mounted into the web
    service only, one file at a time. Messages hold counts and a link only.
    """

    webhook_url_file: KeyFile | None = None  # e.g. "notify-webhook.url"
    webhook_secret_file: KeyFile | None = None  # signs each POST (HMAC-SHA256)
    push_url_file: KeyFile | None = None  # an ntfy-compatible topic URL
    push_token_file: KeyFile | None = None  # sent as a bearer token
    min_gap_minutes: int = Field(15, ge=1, le=24 * 60)  # between two messages
    max_per_day: int = Field(24, ge=1, le=288)  # messages in any 24 hours
    remind_hours: int = Field(24, ge=0, le=24 * 30)  # still waiting: say again (0: never)
    server_down_minutes: int = Field(30, ge=5, le=24 * 60)  # unreachable this long
    disk_percent: int = Field(90, ge=50, le=99)  # a folder fuller than this
    timeout_s: float = Field(10, gt=0, le=60)


class RulesConfig(_Strict):
    # The operator's own rules file. Kept outside the repository.
    file: Path = Path("/etc/siftar/rules/rules.toml")
    # Rules may send items to Immich's trash only when this is on. Off by default.
    allow_trash: bool = False


class VideoConfig(_Strict):
    enabled: bool = True
    frames: int = Field(6, ge=1, le=64)  # the fewest frames a video gets
    frames_per_minute: float = Field(2.0, ge=0, le=60)  # longer videos get more
    max_frames: int = Field(24, ge=1, le=64)  # and never more than this
    min_agree: int = Field(2, ge=1, le=64)  # frames that must show a label
    # Take frames from the middle of shots (one pass over small copies of the
    # frames finds the cuts; longer videos than scene_all_frames_up_to_s use
    # key frames only, which is quicker but can miss a cut). Off, or if the
    # pass fails or times out, frames are evenly spaced.
    scene_cuts: bool = True
    scene_threshold: float = Field(0.3, gt=0, lt=1)
    scene_timeout_s: float = Field(120, gt=0, le=3600)
    scene_all_frames_up_to_s: float = Field(900, ge=0)
    # Learned tags use the CLIP embeddings of the same frames (not only
    # Immich's preview frame).
    learned_frames: bool = True
    max_bytes: int = Field(400 * 1024 * 1024, ge=1024)  # bigger videos are skipped
    max_duration_s: float = Field(4 * 3600, gt=0)
    tmp_dir: Path | None = None  # where a video is held while frames are read (tmpfs is best)

    @model_validator(mode="after")
    def _frames_order(self) -> VideoConfig:
        if self.max_frames < self.frames:
            raise ValueError("max_frames must be at least frames")
        return self


class TaggingConfig(_Strict):
    # The operator's own label-to-tag mapping. Kept outside the repository.
    mapping: Path = Path("/etc/siftar/mapping.toml")
    # A live run needs a finished dry run of the same mapping within this time.
    dry_run_max_age_h: float = Field(72, gt=0)


class AutotagConfig(_Strict):
    # Tag new uploads. Each server is switched on from the web page (off by
    # default); these settings shape how it runs once it is on.
    poll_minutes: int = Field(5, ge=1, le=24 * 60)  # how often Immich is asked what is new
    batch_size: int = Field(50, ge=1, le=500)  # items in one live tag batch
    max_items_per_day: int = Field(2000, ge=1)  # across all batches on one server
    # Each check re-reads this far back, in case a clock is a little off.
    overlap_minutes: int = Field(10, ge=0, le=24 * 60)


class RoutingConfig(_Strict):
    """Style routing with Immich's CLIP (see routing/). Needs ``ml_url`` on the server."""

    enabled: bool = True
    # The CLIP model Immich's ML service should use. Match Immich's smart
    # search model so the service doesn't load a second one.
    clip_model: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,95}$")] = (
        "ViT-B-32__openai"
    )
    second_min: float = Field(0.25, gt=0, lt=0.5)  # keep a second style with this much weight
    min_confidence: float = Field(0.45, gt=0, lt=1)  # below this the style is unknown
    timeout_s: float = Field(30, gt=0, le=300)


class OcrConfig(_Strict):
    """Read text in pictures (see describe/ and ocr/). Switched on from the web
    page (off by default); these settings shape how it runs once it is on."""

    model: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")] = "paddle-ocr-en"
    # Pictures that routing sorted into these styles are read. With routing
    # off, or all_images on, every picture is read.
    styles: list[Literal["photo", "drawing", "3d", "text"]] = Field(
        default_factory=lambda: ["text"], max_length=4
    )
    all_images: bool = False
    # A dry run reads this many pictures (each one is real work), counts what
    # would change, and keeps nothing of the text.
    dry_run_sample: int = Field(300, ge=1, le=100_000)
    # A live run needs a finished dry run of the same model and settings within this time.
    dry_run_max_age_h: float = Field(72, gt=0)
    max_chars: int = Field(2000, ge=20, le=4000)  # per picture
    preview_px: int = Field(1440, ge=256, le=4096)


class CaptionsConfig(_Strict):
    """Describe pictures overnight with a local captioning model (see captions/).
    Switched on from the web page (off by default). The model runs in the
    separate ``captioner`` service, which has no network at all."""

    model: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")] = "smolvlm2-2b"
    # Live runs happen only inside this window, local time ("HH:MM-HH:MM",
    # may cross midnight). Dry runs may run at any time.
    window: Annotated[str, StringConstraints(pattern=r"^\d{2}:\d{2}-\d{2}:\d{2}$")] = "01:00-06:00"
    # An IANA time zone such as "Europe/Berlin". Unset: the container's own.
    timezone: (
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z_+-]+(/[A-Za-z0-9_+-]+){0,2}$")] | None
    ) = None
    dry_run_sample: int = Field(20, ge=1, le=10_000)
    # The "every night" runs need a finished dry run of the same model and
    # settings within this time; after that, do a new dry run.
    dry_run_max_age_h: float = Field(24 * 30, gt=0)
    max_chars: int = Field(600, ge=20, le=2000)  # per picture
    max_tokens: int = Field(120, ge=8, le=512)
    preview_px: int = Field(768, ge=128, le=2048)
    # The folder shared with the captioner service (a small RAM disk).
    run_dir: Path = Path("/run/siftar-captioner")
    start_timeout_s: float = Field(900, gt=0, le=3600)
    request_timeout_s: float = Field(180, gt=0, le=3600)
    threads: int = Field(4, ge=1, le=256)

    @field_validator("window")
    @classmethod
    def _window(cls, v: str) -> str:
        for part in v.split("-"):
            h, m = (int(x) for x in part.split(":"))
            if h > 23 or m > 59:
                raise ValueError("window times must be HH:MM, 00:00 to 23:59")
        if v[:5] == v[6:]:
            raise ValueError("window start and end must differ")
        return v


class JudgeConfig(_Strict):
    """Second opinions on tags from a large, slow picture model (see judge/).
    Each is switched on from the web page (off by default) and runs in the
    ``captioner`` service, in the night window of [captions] unless the page's
    "All day" is on."""

    models: list[Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")]] = Field(
        default_factory=lambda: ["qwen4-35b", "joycaption"], max_length=4
    )
    dry_run_sample: int = Field(20, ge=1, le=10_000)
    # Runs that start by themselves need a finished dry run of the same model
    # and tags within this time.
    dry_run_max_age_h: float = Field(24 * 30, gt=0)
    preview_px: int = Field(768, ge=128, le=2048)
    tags_per_request: int = Field(120, ge=5, le=200)
    # After this long it lets other jobs go first, then goes on by itself.
    turn_minutes: float = Field(15, gt=0, le=24 * 60)
    # Loading a large model takes minutes: the job waits this long for it.
    start_timeout_s: float = Field(1800, gt=0, le=7200)
    request_timeout_s: float = Field(900, gt=0, le=3600)


TimeZone = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_+-]+(/[A-Za-z0-9_+-]+){0,2}$")]


class SpeechConfig(_Strict):
    """Write down speech in videos with whisper.cpp (see speech/). Switched on
    from the web page (off by default). Runs in the worker, at night."""

    model: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")] = "whisper-base"
    whisper_cli: Path = Path("/opt/whisper/whisper-cli")
    # "auto" detects the language of each video; or a code such as "en", "de".
    language: Annotated[str, StringConstraints(pattern=r"^(auto|[a-z]{2,3})$")] = "auto"
    window: Annotated[str, StringConstraints(pattern=r"^\d{2}:\d{2}-\d{2}:\d{2}$")] = "01:00-06:00"
    timezone: TimeZone | None = None
    dry_run_sample: int = Field(10, ge=1, le=10_000)
    dry_run_max_age_h: float = Field(24 * 30, gt=0)
    max_seconds: int = Field(600, ge=5, le=7200)  # of each video's audio
    max_bytes: int = Field(2 * 1024**3, ge=1024)  # of video read from Immich
    max_chars: int = Field(2000, ge=20, le=4000)  # per video
    # Audio quieter than this (RMS, 0..32767) counts as silence and is skipped.
    min_loudness: int = Field(200, ge=0, le=32767)
    timeout_s: float = Field(1800, gt=0, le=6 * 3600)  # for ffmpeg, and again for whisper
    threads: int = Field(4, ge=1, le=256)

    _window = field_validator("window")(CaptionsConfig._window.__func__)  # type: ignore[attr-defined]


class SoundConfig(_Strict):
    """Hear sounds in videos with a sound model (manifest task "sound", see
    scoring/sound.py). Nothing runs until a sound model is added and its labels
    are named in the tag mapping."""

    max_seconds: int = Field(600, ge=5, le=7200)  # of each video's sound
    max_bytes: int = Field(2 * 1024**3, ge=1024)  # of video read from Immich
    window_s: float = Field(10, ge=1, le=120)  # the sound is scored in windows this long
    min_windows: int = Field(2, ge=1, le=64)  # windows that must have a sound for it to count
    timeout_s: float = Field(600, gt=0, le=6 * 3600)  # for ffmpeg, per video


class CheckConfig(_Strict):
    """The accuracy check (see check/)."""

    # A RAM disk shared by the worker and the web page, where a round's
    # pictures wait to be looked at. Anything that isn't one is refused.
    pictures_dir: Path = Path("/run/siftar-check")


class TransferConfig(_Strict):
    # Copying between Immich servers. Sizes are in bytes.
    max_file_bytes: int = Field(20 * 1024 * 1024 * 1024, ge=1024)  # bigger files are left out
    batch_bytes: int = Field(
        20 * 1024 * 1024 * 1024, ge=1024
    )  # pause point: one batch copies at most this
    min_free_bytes: int = Field(
        10 * 1024 * 1024 * 1024, ge=0
    )  # stop before the target has less free
    tmp_dir: Path | None = None  # where one file is held while it is checked (default: data dir)
    # A live run needs a finished dry run of the same transfer within this time.
    dry_run_max_age_h: float = Field(72, gt=0)


class SiftarConfig(_Strict):
    data_dir: Path = Path("/data")
    secrets_dir: Path = Path("/run/secrets/siftar")
    # Where the worker keeps the private key that opens Immich API keys saved
    # on the web page. Mount it into the worker only, never inside data_dir
    # (the web service sees that). Default: $SIFTAR_KEYRING_DIR, else /keyring.
    keyring_dir: Path | None = None
    parent_tag: TagSegment = "Siftar"
    batch_size: int = Field(100, ge=1, le=1000)
    log_level: Literal["debug", "info", "warning", "error"] = "info"


class Config(_Strict):
    siftar: SiftarConfig = Field(default_factory=SiftarConfig)
    instances: list[InstanceConfig] = Field(default_factory=list)
    rails: RailsConfig = Field(default_factory=RailsConfig)
    breaker: BreakerSettings = Field(default_factory=BreakerSettings)
    timeouts: TimeoutsConfig = Field(default_factory=TimeoutsConfig)
    retry: RetryConfig = Field(default_factory=RetryConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    accel: AccelConfig = Field(default_factory=AccelConfig)
    tagging: TaggingConfig = Field(default_factory=TaggingConfig)
    autotag: AutotagConfig = Field(default_factory=AutotagConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    video: VideoConfig = Field(default_factory=VideoConfig)
    rules: RulesConfig = Field(default_factory=RulesConfig)
    check: CheckConfig = Field(default_factory=CheckConfig)
    transfer: TransferConfig = Field(default_factory=TransferConfig)
    ocr: OcrConfig = Field(default_factory=OcrConfig)
    captions: CaptionsConfig = Field(default_factory=CaptionsConfig)
    judge: JudgeConfig = Field(default_factory=JudgeConfig)
    speech: SpeechConfig = Field(default_factory=SpeechConfig)
    sound: SoundConfig = Field(default_factory=SoundConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    mail: MailConfig = Field(default_factory=MailConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)

    @field_validator("instances")
    @classmethod
    def _unique(cls, v: list[InstanceConfig]) -> list[InstanceConfig]:
        names = [i.name for i in v]
        if len(names) != len(set(names)):
            raise ValueError("instance names must be unique")
        return v

    def instance(self, name: str) -> InstanceConfig:
        for inst in self.instances:
            if inst.name == name:
                return inst
        raise KeyError("unknown instance")

    @property
    def db_path(self) -> Path:
        return self.siftar.data_dir / "siftar.db"

    @property
    def keyring_path(self) -> Path:
        if self.siftar.keyring_dir is not None:
            return self.siftar.keyring_dir
        env = os.environ.get(KEYRING_ENV)
        return Path(env) if env else DEFAULT_KEYRING_DIR


_PRIVATE_SUFFIXES = (".local", ".internal", ".lan", ".home.arpa", ".ts.net")
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # mesh VPNs such as Tailscale


class UrlPolicyError(ValueError):
    pass


def browser_origin(url: str) -> str:
    """The ``https://host:port`` part of an address opened in a browser.

    Raises ValueError unless it is http or https, without credentials. Plain
    http is fine for any host here: Siftar itself never calls these addresses.
    """
    parts = urlsplit(url.strip())
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        raise ValueError("the address must look like https://host or https://host:port")
    port = parts.port  # raises on a bad port
    default = {"http": 80, "https": 443}[parts.scheme]
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    elif not re.fullmatch(r"[\w.-]+", host):
        raise ValueError("the address has no usable host name")
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


def check_instance_url(url: str) -> None:
    """Refuse a plain-internet URL unless it is HTTPS.

    Plain HTTP is allowed only for addresses that can't be on the public
    internet: private, loopback and CGNAT (mesh VPN) IPs, single-label Docker
    service names, and private DNS suffixes. HTTPS certificates are always
    verified by the client.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise UrlPolicyError("url must be http or https")
    if parts.username or parts.password:
        raise UrlPolicyError("url must not hold credentials")
    if parts.query or parts.fragment:
        raise UrlPolicyError("url must not have a query or fragment")
    host = parts.hostname or ""
    if not host:
        raise UrlPolicyError("url has no host")
    if parts.scheme == "https":
        return
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or host.endswith(_PRIVATE_SUFFIXES):
            return
        raise UrlPolicyError("plain http is only allowed on private hosts") from None
    if ip.is_private or ip.is_loopback or (ip.version == 4 and ip in _CGNAT):
        return
    raise UrlPolicyError("plain http is only allowed on private hosts")


def load(path: Path | None = None) -> Config:
    """Load config from ``path``, ``$SIFTAR_CONFIG`` or the default location."""
    p = path or Path(os.environ.get(CONFIG_ENV, str(DEFAULT_CONFIG_PATH)))
    if not p.exists():
        return Config()
    with p.open("rb") as fh:
        raw = tomllib.load(fh)
    return Config.model_validate(raw)
