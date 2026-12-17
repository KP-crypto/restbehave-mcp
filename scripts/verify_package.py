"""Check release archives without importing the checkout or publishing."""
from pathlib import Path
import tarfile
import zipfile

root = Path(__file__).resolve().parents[1]
dist = root / "dist"
wheel, = dist.glob("*.whl")
sdist, = dist.glob("*.tar.gz")
readme = (root / "README.md").read_bytes()
agents = ("behave-framework-developer.agent.md", "failure-analysis.agent.md")

with zipfile.ZipFile(wheel) as archive:
    names = archive.namelist()
    for module in ("server", "installer"):
        assert f"restbehave/{module}.py" in names, module
    for agent in agents:
        assert f"restbehave/agent_templates/{agent}" in names, agent
    docs = [n for n in names if n.endswith("/share/restbehave/README.md")]
    assert len(docs) == 1 and archive.read(docs[0]) == readme
    assert any(n.endswith("/licenses/LICENSE") for n in names)
    entry, = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
    entries = archive.read(entry).decode()
    assert "restbehave-mcp = restbehave.server:main" in entries
    assert "restbehave-install = restbehave.installer:main" in entries
    assert not any(Path(n).name == ".env" for n in names)

with tarfile.open(sdist, "r:gz") as archive:
    names = archive.getnames()
    prefix = names[0].split("/")[0]
    member = archive.extractfile(f"{prefix}/README.md")
    assert member is not None and member.read() == readme
    assert f"{prefix}/LICENSE" in names
    for agent in agents:
        assert f"{prefix}/src/restbehave/agent_templates/{agent}" in names
    assert not any(Path(n).name == ".env" for n in names)

print("Wheel and source distribution content checks passed.")
