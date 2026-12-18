"""Non-destructive customer project scaffolding."""
from .workspace import workspace_path

FILES = {
    ".env.example": "# Approved origins only, comma-separated, no paths\nRESTBEHAVE_ALLOWED_ORIGINS=\nRESTBEHAVE_ALLOW_MUTATIONS=1\nAPI_USERNAME=\nAPI_TOKEN=\n",
    ".gitignore": ".env\n.env.*\n!.env.example\n.venv/\n__pycache__/\nreports/*\n!reports/.gitkeep\n",
    "README.md": "# API automation project\n\nCreate a virtual environment and activate it. Run python -m pip install -r requirements.txt.\nCopy .env.example to .env and edit the approved origins and credential values locally.\nThe Behave before_all hook loads .env without overriding existing process variables.\nThe MCP server itself uses its mcp.json environment, not this file.\nKeep .env private; never commit it. If .gitignore already existed, verify it excludes .env.\nUse auth_type and username_env/secret_env names in reviewed detailed scenarios, never literal secrets.\nRun python -m behave --dry-run features, then python -m behave features after approval.\nMutations are enabled by default (RESTBEHAVE_ALLOW_MUTATIONS=1); set it to 0/false/no to disable POST/PUT/PATCH/DELETE.\nconfig, utils, test_data and reports are optional locations for configuration, helpers, fixtures and reports.\nExisting files are preserved; review existing hooks and dependency manifests before execution.\n",
    "config/.gitkeep": "",
    "utils/.gitkeep": "",
    "test_data/.gitkeep": "",
    "reports/.gitkeep": "",
    "features/environment.py": "from pathlib import Path\nfrom dotenv import load_dotenv\n\ndef before_all(context):\n    load_dotenv(Path(__file__).resolve().parent.parent / \".env\", override=False, interpolate=False)\n\ndef before_scenario(context, scenario):\n    context.response = None\n"
}

def ensure_layout(root):
    created = []
    for name, content in FILES.items():
        path = workspace_path(root, name)
        if path.is_symlink():
            raise ValueError("Symlinked scaffold file is not supported")
        if path.exists():
            if not path.is_file():
                raise ValueError("Scaffold path must be a file")
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            stream.write(content)
        created.append(name)
    return created
