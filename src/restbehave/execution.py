"""Execute trusted Behave suites and collect minimal scenario outcomes."""

import json
import os
# Required to execute trusted local Behave suites, not arbitrary shell commands.
import subprocess  # nosec B404
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any


def collect_results(document: Any) -> list[dict[str, str]]:
    """Normalize Behave JSON scenario outcomes without copying step payloads."""
    if not isinstance(document, list):
        raise ValueError("Expected a list of Behave features")
    rows = []
    for feature in document:
        for scenario in feature["elements"]:
            if scenario.get("type") != "scenario":
                continue
            status = scenario.get("status")
            if status in ("passed", "skipped"):
                normalized = status
            elif status in ("failed", "error", "hook_error", "undefined",
                            "pending", "pending_warn", "ambiguous"):
                normalized = "failed"
            elif status == "untested":
                normalized = "skipped"
            else:
                raise ValueError("Unknown Behave scenario status")
            name = scenario["name"]
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Missing scenario name")
            rows.append({"name": name, "status": normalized})
    return rows


def run_behave(workspace, tags=None, dry_run=False, timeout=120, allow_mutations=True):
    """Run Behave and return report-ready outcomes for non-dry runs."""
    root = Path(workspace).resolve()
    if not (root / "features").is_dir():
        raise ValueError("Workspace must contain a features directory")
    if not 1 <= timeout <= 600:
        raise ValueError("Timeout must be between 1 and 600 seconds")
    command = [sys.executable, "-m", "behave", "--no-color"]
    if tags:
        command.extend(["--tags", tags])
    if dry_run:
        command.append("--dry-run")
    with TemporaryDirectory(prefix="restbehave-") as directory:
        output = Path(directory) / "results.json"
        command.extend(["--format", "pretty", "--outfile", "-",
                        "--format", "json", "--outfile", str(output), "features"])
        try:
            # Fixed interpreter/module and argument vector; tags are a single
            # argument, not shell code. The approved workspace must be trusted.
            env = dict(os.environ)
            if type(allow_mutations) is not bool:
                raise ValueError("allow_mutations must be true or false")
            # Mutations default on. An explicit operator opt-out in
            # the environment (0/false/no/off) is not silently
            # overridden by the default; allow_mutations=false
            # always blocks for this run.
            explicit_off = env.get(
                "RESTBEHAVE_ALLOW_MUTATIONS", "").strip().lower() in {
                    "0", "false", "no", "off"}
            env["RESTBEHAVE_ALLOW_MUTATIONS"] = (
                "1" if allow_mutations and not explicit_off else "0")
            result = subprocess.run(command, cwd=root, capture_output=True,  # nosec B603
                                    text=True, timeout=timeout, check=False, shell=False,
                                    env=env)
        except subprocess.TimeoutExpired:
            return {"passed": False, "timed_out": True, "exit_code": None,
                    "results": [], "results_complete": False}
        rows = []
        complete = False
        if not dry_run:
            try:
                if output.stat().st_size > 20_000_000:
                    raise ValueError("Behave result exceeds size limit")
                rows = collect_results(json.loads(output.read_text(encoding="utf-8")))
                complete = bool(rows)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                pass
        return {"passed": result.returncode == 0, "timed_out": False,
                "exit_code": result.returncode, "stdout": result.stdout[-20000:],
                "stderr": result.stderr[-20000:], "results": rows,
                "results_complete": complete}
