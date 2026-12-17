"""RESTBehave MCP."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("restbehave-mcp")
except PackageNotFoundError:  # Running from a source tree without installation.
    __version__ = "0+unknown"

__all__ = ["__version__"]
