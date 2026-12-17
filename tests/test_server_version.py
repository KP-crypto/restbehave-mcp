"""The MCP server must report the package version, not the SDK version."""

from importlib.metadata import version

from restbehave import __version__
from restbehave.server import mcp


def test_server_reports_package_version() -> None:
    assert __version__ == version("restbehave-mcp")
    assert mcp._mcp_server.version == __version__
