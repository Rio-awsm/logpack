"""Settings: config.toml, overridden by LOGPACK_* environment variables, plus the tuning constants.

Everything a user can set lives in Settings. Containers usually skip the file and pass only the
environment; `logpack init` writes the file for everyone else.
"""
import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import platformdirs

DEFAULT_PORT = 7575
DEFAULT_SYSLOG_PORT = 5514

# Drain3 clustering (grid search on 11 LogHub datasets, see docs/BUILD_GUIDE.md)
DRAIN_DEPTH = 5
DRAIN_SIM_TH = 0.7
MAX_PATTERNS = 5_000  # least recently used patterns are dropped past this, so memory stays bounded
MAX_LINE_CHARS = 16_000

# Prompt caching. Explicit caches are billed (or expire) by TTL: short for one-off file runs, long
# for a server, where new patterns can arrive minutes apart.
CACHE_TTL_FILE = "120s"
CACHE_TTL_STREAM = "600s"
RESNAPSHOT_AFTER = 25  # tail patterns before the cached catalog is rebuilt
CATALOG_MAX = 100  # known patterns shown to the model; the rest cost tokens without helping

# Batching new patterns into one LLM call
BATCH_SIZE = 20
BATCH_SECONDS = 3.0


class ConfigError(Exception):
    """A setting is missing or wrong; the message is shown to the user as is."""


@dataclass
class LLMSettings:
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    cache: str = "auto"  # auto: detect | off: never send cache_control
    timeout: float = 120.0
    max_calls_per_hour: int = 120  # spending guard for a server that never stops
    # USD per 1M tokens; without them the dashboard shows tokens but no dollar figures
    price_input: float | None = None
    price_cached: float | None = None
    price_output: float | None = None
    price_cache_storage_hour: float = 0.0

    @property
    def ready(self) -> bool:
        return bool(self.base_url and self.model)

    @property
    def priced(self) -> bool:
        return self.price_input is not None and self.price_output is not None


@dataclass
class ServerSettings:
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    token: str = ""  # when set, needed for the API, for sending logs and for the web dashboard
    web: bool = True


@dataclass
class SourceSettings:
    files: list[str] = field(default_factory=list)  # paths or globs, optionally "name=path"
    docker: list[str] = field(default_factory=list)  # container name globs, "!glob" excludes
    journald: list[str] = field(default_factory=list)  # systemd units, "*" for the whole journal
    syslog_port: int = 0  # UDP and TCP, 0 = off
    backfill_mb: float = 10.0  # how much of an existing file to read the first time it is seen


@dataclass
class Settings:
    llm: LLMSettings = field(default_factory=LLMSettings)
    server: ServerSettings = field(default_factory=ServerSettings)
    sources: SourceSettings = field(default_factory=SourceSettings)
    data_dir: Path = field(default_factory=lambda: Path(platformdirs.user_data_dir("logpack", appauthor=False)))

    @property
    def url(self) -> str:
        """Address a client on this machine uses to reach the server."""
        host = self.server.host
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        return f"http://{f'[{host}]' if ':' in host else host}:{self.server.port}"


def config_path() -> Path:
    override = os.environ.get("LOGPACK_CONFIG")
    return Path(override) if override else Path(platformdirs.user_config_dir("logpack", appauthor=False)) / "config.toml"


# environment variable -> (section, key)
ENV = {
    "LOGPACK_BASE_URL": ("llm", "base_url"),
    "LOGPACK_API_KEY": ("llm", "api_key"),
    "LOGPACK_MODEL": ("llm", "model"),
    "LOGPACK_CACHE": ("llm", "cache"),
    "LOGPACK_LLM_TIMEOUT": ("llm", "timeout"),
    "LOGPACK_MAX_CALLS_PER_HOUR": ("llm", "max_calls_per_hour"),
    "LOGPACK_PRICE_INPUT": ("llm", "price_input"),
    "LOGPACK_PRICE_CACHED": ("llm", "price_cached"),
    "LOGPACK_PRICE_OUTPUT": ("llm", "price_output"),
    "LOGPACK_PRICE_CACHE_STORAGE_HOUR": ("llm", "price_cache_storage_hour"),
    "LOGPACK_HOST": ("server", "host"),
    "LOGPACK_PORT": ("server", "port"),
    "LOGPACK_TOKEN": ("server", "token"),
    "LOGPACK_WEB": ("server", "web"),
    "LOGPACK_FILES": ("sources", "files"),
    "LOGPACK_DOCKER": ("sources", "docker"),
    "LOGPACK_JOURNALD": ("sources", "journald"),
    "LOGPACK_SYSLOG_PORT": ("sources", "syslog_port"),
    "LOGPACK_BACKFILL_MB": ("sources", "backfill_mb"),
}
KINDS = {"timeout": float, "max_calls_per_hour": int, "price_input": float, "price_cached": float,
         "price_output": float, "price_cache_storage_hour": float, "port": int, "web": bool,
         "files": list, "docker": list, "journald": list, "syslog_port": int, "backfill_mb": float}


def _coerce(key: str, value, where: str):
    kind = KINDS.get(key, str)
    try:
        if kind is bool:
            return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
        if kind is list:
            items = value.split(",") if isinstance(value, str) else value
            return [str(v).strip() for v in items if str(v).strip()]
        return kind(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: {key} must be a {kind.__name__}, got {value!r}") from None


def load(path: Path | None = None) -> Settings:
    path = path or config_path()
    s = Settings()
    if path.exists():
        try:
            doc = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{path} is not valid TOML: {e}") from None
        if "data_dir" in doc:
            s.data_dir = Path(doc.pop("data_dir")).expanduser()
        for section, values in doc.items():
            target = getattr(s, section, None)
            if section not in ("llm", "server", "sources") or not isinstance(values, dict):
                raise ConfigError(f"{path}: unknown section [{section}]")
            for key, value in values.items():
                if not hasattr(target, key):
                    raise ConfigError(f"{path}: unknown setting {section}.{key}")
                setattr(target, key, _coerce(key, value, str(path)))
    for var, (section, key) in ENV.items():
        value = os.environ.get(var, "").strip()
        if value:  # an empty variable (common in compose files) means "not set"
            setattr(getattr(s, section), key, _coerce(key, value, var))
    if os.environ.get("LOGPACK_DATA_DIR"):
        s.data_dir = Path(os.environ["LOGPACK_DATA_DIR"]).expanduser()
    if s.llm.cache not in ("auto", "off"):
        raise ConfigError(f"llm.cache must be 'auto' or 'off', got {s.llm.cache!r}")
    return s


def save(s: Settings, path: Path | None = None) -> Path:
    """Write config.toml, readable only by the owner because it holds the API key."""
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    def line(key, value) -> str:
        if value is None:
            return f"# {key} = "
        # JSON strings, numbers, booleans and arrays are valid TOML once non-ASCII is kept as is
        return f"{key} = {json.dumps(value, ensure_ascii=False)}"

    out = ["# Written by `logpack init`. Any LOGPACK_* environment variable overrides these values.", ""]
    notes = {"price_input": "# USD per 1M tokens, optional: turns on the cost tile",
             "token": "# set a token before listening on anything other than 127.0.0.1",
             "files": '# paths or globs, optionally named: "api=/var/log/api/*.log"',
             "journald": '# systemd units, ["*"] for the whole journal',
             "docker": '# container name globs, "!name" excludes'}
    for section in ("llm", "server", "sources"):
        out.append(f"[{section}]")
        for key, value in vars(getattr(s, section)).items():
            if key in notes:
                out.append(notes[key])
            out.append(line(key, value))
        out.append("")
    # Owner-only from the moment the file exists (no effect on Windows, where the profile dir is private)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out))
    if os.name == "posix":
        path.chmod(0o600)
    return path


def mask(secret: str) -> str:
    if not secret:
        return "(none)"
    return secret[:4] + "..." + secret[-2:] if len(secret) > 8 else "***"
