"""Workspace policy for MCP-facing filesystem operations.

An approved workspace is trusted local code, not a subprocess sandbox.
"""
import os
from pathlib import Path


def approved_workspace(workspace: str) -> Path:
    configured = os.environ.get("RESTBEHAVE_WORKSPACE", "")
    if not configured or not Path(configured).is_absolute():
        raise ValueError("Configure RESTBEHAVE_WORKSPACE as an absolute trusted directory")
    root = Path(configured).resolve(strict=True)
    requested = Path(workspace).resolve(strict=True)
    if not root.is_dir() or requested != root:
        raise ValueError("Workspace must match RESTBEHAVE_WORKSPACE")
    return root


def workspace_path(root: Path, relative: str) -> Path:
    path = root / relative
    if not path.resolve().is_relative_to(root):
        raise ValueError("Workspace path escapes approved directory")
    return path


def check_feature_tree(root: Path) -> None:
    """Reject symlinked feature files/directories before loading trusted code."""
    features = workspace_path(root, "features")
    if features.is_symlink():
        raise ValueError("Symlinked features directory is not supported")
    for path in features.rglob("*"):
        if path.is_symlink():
            raise ValueError("Symlinked feature content is not supported")
