"""Build the Windows-MCP Custom source installer from a committed Git tree."""
import hashlib
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
NAME = "Windows-MCP-Custom"
FIXED = {
    "README.md", "README.zh-CN.md", "AGENTS.md", "NOTICE.md", "VERSION", "LICENSE.md",
    "Install.cmd", "pyproject.toml", "uv.lock", ".python-version",
    "custom/README.md", "custom/settings.json", "custom/setup.ps1",
    "custom/resolve-gsudo.ps1", "custom/export-clients.ps1", "custom/skill/windows-desktop-fast/SKILL.md",
}


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def build(directory):
    head = git("rev-parse", "HEAD").decode().strip()
    names = git("ls-tree", "-r", "--name-only", head, "--", "src/windows_mcp").decode().splitlines()
    paths = FIXED | {n for n in names if PurePosixPath(n).suffix in {".py", ".json"}}
    if "src/windows_mcp/desktop/window_access.py" not in paths:
        raise RuntimeError("Expected the custom source tree")
    directory.mkdir(parents=True, exist_ok=False)
    archive = directory / (NAME + ".zip")
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED) as out:
        for path in sorted(paths):
            data = git("show", f"{head}:{path}")
            if path == "Install.cmd":
                data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            entry = zipfile.ZipInfo(f"{NAME}/{path}", date_time=(2026, 1, 1, 0, 0, 0))
            entry.create_system = 0
            entry.external_attr = 0x20
            out.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        out.writestr(zipfile.ZipInfo(f"{NAME}/COMMIT.txt"), head + "\n")
    with zipfile.ZipFile(archive) as check:
        if check.testzip() is not None or len(check.namelist()) != len(paths) + 1:
            raise RuntimeError("Archive verification failed")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (directory / "SHA256SUMS.txt").write_text(f"{digest}  {archive.name}\n", encoding="ascii", newline="\n")
    print(f"{archive.name}  {digest}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python scripts/build_custom_release.py NEW_DIRECTORY")
    build(Path(sys.argv[1]))
