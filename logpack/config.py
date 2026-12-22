"""Settings: config.toml, overridden by LOGPACK_* environment variables, plus the tuning constants.

Everything a user can set lives in Settings. Containers usually skip the file and pass only the
environment; `logpack init` writes the file for everyone else.
"""
import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time
from pathlib import Path

import platformdirs

DEFAULT_PORT = 7575
DEFAULT_SYSLOG_PORT = 5514

# Drain3 clustering (grid search on 11 LogHub datasets, see docs/BUILD_GUIDE.md)
DRAIN_DEPTH = 5
DRAIN_SIM_TH = 0.7
MAX_PATTERNS = 5_000  # least recently used patterns are dropped past this, so memory stays bounded
MAX_LINE_CHARS = 16_000

# Prompt caching. These lifetimes (seconds) are only for caches that are billed by the hour, Gemini behind
# LiteLLM: short for one-off file runs, long for a server. Other providers have fixed lifetimes, see llm.py.
CACHE_TTL_FILE = 120
CACHE_TTL_STREAM = 600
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
    api: str = "auto"  # auto: by the URL | openai | anthropic: which format the endpoint speaks
    cache: str = "auto"  # auto: detect | off: never ask for prompt caching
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
class ConnectorSettings:
    """A log source the user brings along: a Python function or a command. See connectors.py."""
    name: str
    python: str = ""  # file.py, file.py:function or package.module:function
    command: str = ""
    every: float = 10.0  # seconds until it runs again after it has finished
    options: dict = field(default_factory=dict)  # handed to the function, or to the command as LOGPACK_OPT_*


@dataclass
class Settings:
    llm: LLMSettings = field(default_factory=LLMSettings)
    server: ServerSettings = field(default_factory=ServerSettings)
    sources: SourceSettings = field(default_factory=SourceSettings)
    connectors: list[ConnectorSettings] = field(default_factory=list)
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
    "LOGPACK_API": ("llm", "api"),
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


def parse_connector(spec: str, command: bool = False) -> ConnectorSettings:
    """"name=file.py" or "name=command"; for a file the name may be left out."""
    name, eq, rest = spec.partition("=")
    if eq and re.fullmatch(r"[\w.-]+", name.strip()) and rest.strip():
        name, rest = name.strip(), rest.strip()
    elif command:
        raise ConfigError(f"a command connector needs a name: NAME=COMMAND, got {spec!r}")
    else:
        rest = spec.strip()
        name = re.sub(r"[^\w.-]", "-", Path(re.sub(r":\w+$", "", rest)).stem)
    return ConnectorSettings(name, command=rest) if command else ConnectorSettings(name, python=rest)


def _load_connectors(items, where: str) -> list[ConnectorSettings]:
    if not isinstance(items, list):
        raise ConfigError(f"{where}: write connectors as [[connectors]], with two brackets")
    found = []
    for item in items:
        name = str(item.get("name", ""))
        if not re.fullmatch(r"[\w.-]+", name):
            raise ConfigError(f"{where}: every connector needs a name of letters, digits, '.', '_' or '-', got {name!r}")
        unknown = set(item) - {"name", "python", "command", "every", "options"}
        if unknown:
            raise ConfigError(f"{where}: unknown setting {sorted(unknown)[0]!r} in connector {name!r} (its own settings go under [connectors.options])")
        if bool(item.get("python")) == bool(item.get("command")):
            raise ConfigError(f"{where}: connector {name!r} needs either python or command")
        every, options = item.get("every", 10.0), item.get("options", {})
        if isinstance(every, bool) or not isinstance(every, (int, float)) or every < 0 or not isinstance(options, dict):
            raise ConfigError(f"{where}: connector {name!r}: every must be a number of seconds and options a table")
        found.append(ConnectorSettings(name, str(item.get("python", "")), str(item.get("command", "")), float(every), options))
    return found


def check_names(connectors: list[ConnectorSettings]) -> None:
    names = [c.name for c in connectors]
    for name in names:
        if names.count(name) > 1:
            raise ConfigError(f"two connectors are called {name!r}")


def load(path: Path | None = None, env: bool = True) -> Settings:
    """env=False: only what the file says, for changing the file without baking the environment into it."""
    path = path or config_path()
    s = Settings()
    if path.exists():
        try:
            doc = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{path} is not valid TOML: {e}") from None
        if "data_dir" in doc:
            s.data_dir = Path(doc.pop("data_dir")).expanduser()
        s.connectors = _load_connectors(doc.pop("connectors", []), str(path))
        for section, values in doc.items():
            target = getattr(s, section, None)
            if section not in ("llm", "server", "sources") or not isinstance(values, dict):
                raise ConfigError(f"{path}: unknown section [{section}]")
            for key, value in values.items():
                if not hasattr(target, key):
                    raise ConfigError(f"{path}: unknown setting {section}.{key}")
                setattr(target, key, _coerce(key, value, str(path)))
    for var, (section, key) in ENV.items() if env else ():
        value = os.environ.get(var, "").strip()
        if value:  # an empty variable (common in compose files) means "not set"
            setattr(getattr(s, section), key, _coerce(key, value, var))
    if env and os.environ.get("LOGPACK_DATA_DIR"):
        s.data_dir = Path(os.environ["LOGPACK_DATA_DIR"]).expanduser()
    if env:
        s.connectors += [parse_connector(spec) for spec in os.environ.get("LOGPACK_CONNECTORS", "").split(",") if spec.strip()]
    check_names(s.connectors)
    if s.llm.api not in ("auto", "openai", "anthropic"):
        raise ConfigError(f"llm.api must be 'auto', 'openai' or 'anthropic', got {s.llm.api!r}")
    if s.llm.cache not in ("auto", "off"):
        raise ConfigError(f"llm.cache must be 'auto' or 'off', got {s.llm.cache!r}")
    return s


def _toml(value) -> str:
    """JSON strings, numbers, booleans and arrays are valid TOML once non-ASCII is kept as is; tables are not."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k if re.fullmatch(r'[A-Za-z0-9_-]+', k) else json.dumps(k, ensure_ascii=False)} = {_toml(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml, value)) + "]"
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    return json.dumps(value, ensure_ascii=False)


def save(s: Settings, path: Path | None = None) -> Path:
    """Write config.toml, readable only by the owner because it holds the API key."""
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    def line(key, value) -> str:
        if value is None:
            return f"# {key} = "
        return f"{key} = {_toml(value)}"

    out = ["# Written by `logpack init`. Any LOGPACK_* environment variable overrides these values.", ""]
    if s.data_dir != Settings().data_dir:
        out += [line("data_dir", str(s.data_dir)), ""]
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
    for c in s.connectors:
        out.append("[[connectors]]")
        out += [line(k, v) for k, v in vars(c).items() if v or k == "every"] + [""]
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
