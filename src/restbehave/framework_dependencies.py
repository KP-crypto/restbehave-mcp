"""Dependency manifest for generated Behave projects."""
from importlib.metadata import version
from pathlib import Path

from .workspace import workspace_path


def ensure_requirements(root: Path):
    """Create a version-matched manifest without overwriting customer files."""
    path = workspace_path(root, "requirements.txt")
    if path.exists():
        if not path.is_file():
            raise ValueError("requirements.txt must be a file")
        return False
    content = (
        "# Install in your project environment: python -m pip install -r requirements.txt\n"
        f"restbehave-mcp=={version('restbehave-mcp')}\n"
        "behave>=1.2.6,<2\n"
        "python-dotenv>=1.2,<2\n"
    )
    with path.open("x", encoding="utf-8") as stream:
        stream.write(content)
    return True
