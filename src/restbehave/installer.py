"""Install packaged Copilot agents and MCP configuration into a workspace."""
import argparse
import json
from importlib.resources import files
from pathlib import Path

AGENTS = ("behave-framework-developer.agent.md", "failure-analysis.agent.md")


def install(workspace: Path, *, apply: bool = False) -> list[str]:
    """Preview or install missing files; never replace customized agents."""
    root = workspace.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Workspace must be a directory")
    config = root / ".vscode" / "mcp.json"
    targets = [config, *(root / ".github" / "agents" / name for name in AGENTS)]
    for target in targets:
        for part in (target, *target.parents):
            if part == root:
                break
            if part.is_symlink():
                raise ValueError("Symlink in installation path")
    original = config.read_text(encoding="utf-8") if config.exists() else None
    data = json.loads(original) if original is not None else {}
    if not isinstance(data, dict):
        raise ValueError("MCP configuration must be a JSON object")
    servers = data.setdefault("servers", {})
    if not isinstance(servers, dict):
        raise ValueError("MCP servers must be a JSON object")
    changes = []
    if "restbehave" not in servers:
        servers["restbehave"] = {
            "type": "stdio", "command": "uvx",
            "args": ["restbehave-mcp@latest"],
            "env": {"RESTBEHAVE_WORKSPACE": "${workspaceFolder}"},
        }
        changes.append((config, json.dumps(data, indent=2) + "\n"))
    resources = files("restbehave").joinpath("agent_templates")
    for name, target in zip(AGENTS, targets[1:]):
        if not target.exists():
            changes.append((target, resources.joinpath(name).read_text(encoding="utf-8")))
    if apply:
        for target, content in changes:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target == config and original is not None:
                if target.read_text(encoding="utf-8") != original:
                    raise ValueError("MCP configuration changed during installation")
                # Preserve the original before modifying it; never overwrite a backup.
                with target.with_name("mcp.json.restbehave.bak").open("x", encoding="utf-8") as backup:
                    backup.write(original)
                target.write_text(content, encoding="utf-8")
            else:
                with target.open("x", encoding="utf-8") as output:
                    output.write(content)
    return [str(target.relative_to(root)) for target, _ in changes]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--apply", action="store_true", help="Apply changes after preview")
    args = parser.parse_args()
    try:
        changes = install(args.workspace, apply=args.apply)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Installation refused: {exc}\n")
    print(("Installed: " if args.apply else "Preview (use --apply): ") + ", ".join(changes or ["no changes"]))
