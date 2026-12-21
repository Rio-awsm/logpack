"""logpack: group logs into patterns, classify each new pattern once with an LLM, watch them live."""
from logpack.client import LogpackHandler

__version__ = "0.1.0"
__all__ = ["LogpackHandler", "__version__"]
