"""`logpack init` and `logpack doctor`: connect an endpoint, prove that it works, choose log sources."""
import glob
import re
import shutil
import subprocess
from pathlib import Path

from rich.console import Console
from rich.prompt import Confirm, FloatPrompt, Prompt

from logpack import config, llm
from logpack.pipeline import describe_error

PROFILE = "llm_profiles.json"
ENDPOINTS = [
    ("OpenAI", "https://api.openai.com/v1"),
    ("Anthropic (Claude)", "https://api.anthropic.com"),
    ("OpenRouter", "https://openrouter.ai/api/v1"),
    ("Groq", "https://api.groq.com/openai/v1"),
    ("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai"),
    ("Ollama", "http://localhost:11434/v1"),
    ("LiteLLM, vLLM, LM Studio...", "your own URL"),
]
COMMON_LOGS = ["/var/log/nginx/*.log", "/var/log/apache2/*.log", "/var/log/httpd/*_log", "/var/log/syslog",
               "/var/log/messages", "/var/log/auth.log"]


def test_connection(s: config.Settings, console: Console) -> bool:
    """Probe the endpoint and print what was found. Remembers the result for the server."""
    client = llm.connect(s.llm, s.data_dir / PROFILE, max_retries=1)
    console.print(f"Testing [bold]{client.model}[/] at {client.base_url} (a few small requests)...")
    try:
        result = client.probe(lambda msg: console.print(f"  {'-' if msg.startswith(('no ', 'rate ')) else '[green]✓[/]'} {msg}"))
    except (*client.ERRORS, llm.BadReply) as e:
        console.print("  [red]✗[/] " + describe_error(e).replace("[", r"\["), soft_wrap=True)
        return False
    for v in result.verdicts:
        console.print(f"    {v.name}: {v.severity} / {v.action}", style="dim", markup=False)
    console.print(f"  setup used {result.usage.prompt:,} prompt tokens, once for this model", style="dim")
    return True


def _choose_model(s: config.Settings, console: Console) -> None:
    client = llm.connect(s.llm, max_retries=0)
    names: list[str] = []
    try:
        with console.status("Asking the endpoint for its models..."):
            names = client.models()
    except client.ERRORS as e:
        console.print("  Could not list models (" + describe_error(e).replace("[", r"\[") + "). You can still type one.", style="yellow")
    s.llm.base_url = client.base_url
    if names:
        shown = names[:30]
        console.print(f"  {len(names)} models: " + ", ".join(shown) + (" ..." if len(names) > 30 else ""), style="dim", markup=False)
    while True:
        s.llm.model = Prompt.ask("Model name", console=console, default=s.llm.model or None) or ""
        if not s.llm.model:
            continue
        close = [n for n in names if s.llm.model.lower() in n.lower()]
        if not names or s.llm.model in names or not close:
            return
        console.print("  Did you mean: " + ", ".join(close[:15]), style="dim", markup=False)
        if Confirm.ask(f"Use {s.llm.model!r} anyway?", console=console, default=False):
            return


def _choose_sources(s: config.Settings, console: Console) -> None:
    console.print("\n[bold]2. Where are your logs?[/]  Pick any mix; HTTP input is always on.")
    found = [p for p in COMMON_LOGS if glob.glob(p)]
    answer = Prompt.ask("Log files to follow (paths or globs, comma separated, empty for none)", console=console,
                        default=",".join(s.sources.files or found), show_default=bool(s.sources.files or found))
    s.sources.files = [p.strip() for p in answer.split(",") if p.strip()]

    if shutil.which("docker"):
        try:
            ps = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=10)
            names = ps.stdout.split() if ps.returncode == 0 else []
        except (OSError, subprocess.TimeoutExpired):
            names = []
        if names:
            console.print("  Running containers: " + ", ".join(names[:20]), style="dim", markup=False)
            answer = Prompt.ask("Containers to follow (names or globs, * for all, empty for none)", console=console,
                                default=",".join(s.sources.docker), show_default=bool(s.sources.docker))
            s.sources.docker = [p.strip() for p in answer.split(",") if p.strip()]
    if shutil.which("journalctl"):
        answer = Prompt.ask("systemd units to follow (comma separated, * for the whole journal, empty for none)", console=console,
                            default=",".join(s.sources.journald), show_default=bool(s.sources.journald))
        s.sources.journald = [u.strip() for u in answer.split(",") if u.strip()]
    if Confirm.ask(f"Accept syslog on port {config.DEFAULT_SYSLOG_PORT} (nginx and Docker can send it)?", console=console,
                   default=bool(s.sources.syslog_port)):
        s.sources.syslog_port = s.sources.syslog_port or config.DEFAULT_SYSLOG_PORT
    else:
        s.sources.syslog_port = 0
    _choose_connector(s, console)


def _choose_connector(s: config.Settings, console: Console) -> None:
    """Anything else: a command that prints logs, or the user's own Python file."""
    from logpack.connectors import ConnectorSource

    if s.connectors:
        console.print("  Custom connectors: " + ", ".join(c.name for c in s.connectors), style="dim", markup=False)
    while Confirm.ask("Connect something else, with a command that prints logs or your own .py file?", console=console, default=False):
        name = Prompt.ask("  Name, as shown in the dashboard", console=console, default="custom")
        what = Prompt.ask("  Command (e.g. kubectl logs -f deploy/api) or path to a .py file", console=console)
        try:
            c = config.parse_connector(f"{name}={what}", command=not re.search(r"\.py(:\w+)?$", what.strip()) or " " in what.strip())
            config.check_names([*s.connectors, c])
            if c.python:
                c.python = absolute(c.python)
            ConnectorSource(c, {})
        except config.ConfigError as e:
            console.print(f"  {e}", style="red", markup=False)
            continue
        s.connectors.append(c)
        console.print(f"  added; `logpack connector test {name}` shows what it reads", style="dim", markup=False)


def absolute(spec: str) -> str:
    """The server may be started from another folder: keep the full path of a connector file."""
    m = re.fullmatch(r"(.+\.py)(:\w+)?", spec)
    return str(Path(m[1]).expanduser().resolve()) + (m[2] or "") if m else spec


def wizard(s: config.Settings, console: Console) -> bool:
    """Fill in the settings by asking. False if the user gave up."""
    console.print("[bold]1. Connect an AI endpoint[/]  Anything that speaks the OpenAI API works, and Claude directly:")
    for name, url in ENDPOINTS:
        console.print(f"   {name:<28} {url}", style="dim", markup=False, highlight=False)
    while True:
        s.llm.base_url = llm.normalise_base_url(Prompt.ask("Base URL", console=console, default=s.llm.base_url or None) or "")
        if not s.llm.base_url:
            continue
        shown = f" (enter keeps {config.mask(s.llm.api_key)})" if s.llm.api_key else " (empty if it needs none)"
        s.llm.api_key = Prompt.ask("API key" + shown, console=console, password=True, default="", show_default=False).strip() or s.llm.api_key
        _choose_model(s, console)
        if test_connection(s, console):
            break
        choice = Prompt.ask("Try again, save anyway or quit?", console=console, choices=["again", "save", "quit"], default="again")
        if choice == "quit":
            return False
        if choice == "save":
            break

    _choose_sources(s, console)

    console.print("\n[bold]3. Prices[/]  Optional, only used to show what you spend and save.")
    if Confirm.ask("Enter the model's prices now?", console=console, default=False):
        s.llm.price_input = FloatPrompt.ask("USD per 1M input tokens", console=console)
        s.llm.price_cached = FloatPrompt.ask("USD per 1M cached input tokens", console=console, default=s.llm.price_input)
        s.llm.price_output = FloatPrompt.ask("USD per 1M output tokens", console=console)
    return True
