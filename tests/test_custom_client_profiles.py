"""Exercise profile selection without launching an elevated process or using the network."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or not shutil.which("pwsh"),
    reason="Windows PowerShell 7 required",
)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "MCP 测试"
    source = Path(__file__).resolve().parents[1] / "custom"
    tools = root / "custom"
    tools.mkdir(parents=True)
    for name in ("export-clients.ps1", "setup.ps1", "settings.json", "resolve-gsudo.ps1"):
        shutil.copyfile(source / name, tools / name)
    server = root / ".venv/Scripts/windows-mcp.exe"
    server.parent.mkdir(parents=True)
    server.touch()
    return root


def invoke(root, *args):
    return subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-File", "custom/setup.ps1",
         "-SkipInstall", "-SkipSkill", *args],
        cwd=root, capture_output=True, timeout=30,
    )


def test_export_and_legacy_share_admin_default(project):
    helper = project / "custom/resolve-gsudo.ps1"
    helper.write_text("param([string]$GsudoPath)\n'C:\\Tools\\gsudo.exe'\n", encoding="utf8")
    assert invoke(project, "-ExportClients", "out").returncode == 0
    entry = json.loads((project / "out/mcp.json").read_text("utf8"))["mcpServers"]["windows-mcp"]
    assert entry["command"] == r"C:\Tools\gsudo.exe"
    assert entry["args"][:4] == ["--direct", "--loglevel", "Error",
                                 str(project / ".venv/Scripts/windows-mcp.exe")]
    assert "--tools" in entry["args"]
    assert "PowerShell" not in entry["args"][-1]
    cfg = project / "config.json"
    cfg.write_text('{"mcpServers":{"other":{"command":"untouched"}}}', encoding="utf8")
    assert invoke(project, "-AntigravityConfigPath", str(cfg)).returncode == 0
    clients = json.loads(cfg.read_text("utf8"))["mcpServers"]
    assert clients["other"] == {"command": "untouched"}
    assert clients["windows-mcp"] == entry


def test_standard_opt_out_and_invalid_helper(project):
    fake = project / "gsudo.exe"
    fake.write_bytes(b"unsigned")
    assert invoke(project, "-ExportClients", "bad", "-GsudoPath", str(fake)).returncode != 0
    assert not (project / "bad").exists()
    assert invoke(project, "-ExportClients", "conflict", "-StandardDesktop",
                  "-AdminDesktop").returncode != 0
    assert not (project / "conflict").exists()
    assert invoke(project, "-ExportClients", "normal", "-StandardDesktop").returncode == 0
    config = json.loads((project / "normal/mcp.json").read_text("utf8"))
    assert config["mcpServers"]["windows-mcp"]["command"] == str(project / ".venv/Scripts/windows-mcp.exe")
