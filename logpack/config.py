"""Settings: gateway credentials from .env, file paths, prices and tuning knobs."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# LiteLLM gateway (OpenAI-compatible)
BASE_URL = os.environ["LITELLM_BASE_URL"]
API_KEY = os.environ["LITELLM_API_KEY"]
MODEL = os.environ.get("LITELLM_MODEL", "gemini-2.5-flash-lite")

# Local state
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "logpack.db"
DRAIN_STATE_PATH = DATA_DIR / "drain3_state.bin"

# USD per 1M tokens, gemini-2.5-flash-lite standard tier (ai.google.dev/pricing, 2026-10-10)
PRICE_INPUT = 0.10
PRICE_CACHED = 0.01
PRICE_OUTPUT = 0.40
PRICE_CACHE_STORAGE_PER_HOUR = 1.00

# Drain3 clustering (tuned on LogHub samples via scripts/scenarios.py, see docs)
DRAIN_DEPTH = 5
DRAIN_SIM_TH = 0.7

# Prompt caching. LiteLLM docs say 1,024, but gemini-2.5-flash-lite rejects explicit caches
# under 2,048 tokens with a 400 ("Cached content is too small"), measured 2026-10-10.
# Storage is billed for the whole TTL, so a file run (done in seconds) uses a short TTL and a live
# stream (new patterns can arrive minutes apart) a long one so the cache isn't re-created.
CACHE_TTL_FILE = "120s"
CACHE_TTL_STREAM = "600s"
CACHE_TTL = CACHE_TTL_STREAM
MIN_CACHE_TOKENS = 2048
RESNAPSHOT_AFTER = 25  # tail patterns before the cached catalog is rebuilt

# Batching new patterns into one LLM call
BATCH_SIZE = 20
BATCH_SECONDS = 3.0


def _mask(secret: str) -> str:
    return secret[:4] + "..." + secret[-2:] if len(secret) > 8 else "***"


if __name__ == "__main__":
    from openai import OpenAI

    print(f"base_url : {BASE_URL}")
    print(f"api_key  : {_mask(API_KEY)}")
    print(f"model    : {MODEL}")
    print(f"data_dir : {DATA_DIR}")
    models = [m.id for m in OpenAI(base_url=BASE_URL, api_key=API_KEY, timeout=30.0).models.list()]
    print(f"gateway  : reachable, {MODEL} {'available' if MODEL in models else 'NOT FOUND'}")
