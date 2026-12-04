"""A release built on someone's working Mac must contain only the selected revision's product inputs."""
import io
import shutil
import subprocess
import tarfile
from pathlib import Path


def test_release_uses_committed_product_sources(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True).strip()

    git("init", "-q")
    sources = ["ap/core.py", "bin/ap-dtest", "desktop/main.cjs", "guard/ap_guard.py", "guard/ap_confirm.swift",
               "guard/build.sh", "ui/src/App.tsx", "prompts/engine/core.md", "prompts/style.default/voice.md",
               "pyproject.toml", "LICENSE", "NOTICE"]
    private = ["config.json", "rules/team.md", "knowledge/history.md", "style/voice.md", "prompts/style/voice.md"]
    for name in sources + private:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "snapshot")
    revision = git("rev-parse", "HEAD")
    (tmp_path / "ap/core.py").write_text("newer commit")
    git("add", "ap/core.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "later")
    (tmp_path / "ap/core.py").write_text("uncommitted edit")
    (tmp_path / "ap/local.py").write_text("private")
    script = Path(__file__).resolve().parents[1] / "desktop" / "release-source.sh"
    data = subprocess.check_output(["sh", script, tmp_path, revision])
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        files = {entry.name for entry in archive if entry.isfile()}
        assert files == set(sources)
        assert archive.extractfile("ap/core.py").read() == b"original"

    shutil.copyfile(script.parents[1] / ".gitignore", tmp_path / ".gitignore")
    for name in private + ["var/cases.db", "secrets.json", "secrets.tmp", "config.json.tmp", "guard/policy.json", "guard/policy.json.tmp"]:
        assert git("check-ignore", "--no-index", name) == name
