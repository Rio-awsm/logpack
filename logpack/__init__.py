"""logpack: group logs into patterns, classify each new pattern once with an LLM, watch them live."""
from logpack.client import LogpackHandler

__version__ = "0.1.0"
__all__ = ["LogpackHandler", "Record", "__version__"]


def __getattr__(name: str):
    if name == "Record":  # for connectors; loaded on demand, so the logging handler stays light
        from logpack.connectors import Record
        return Record
    raise AttributeError(f"module 'logpack' has no attribute {name!r}")
