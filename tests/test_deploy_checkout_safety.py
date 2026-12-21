import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def bash_path():
    git = shutil.which("git")
    if os.name == "nt" and git:
        candidate = Path(git).resolve().parents[1] / "bin" / "bash.exe"
        if candidate.is_file():
            return str(candidate)
    result = shutil.which("bash")
    if result is None:
        pytest.skip("Bash unavailable")
    return result


def git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def installation(tmp_path):
    checkout = tmp_path / "pixiv-novel-sync"
    (checkout / "config").mkdir(parents=True)
    (checkout / ".env").write_text("old-env", encoding="utf-8")
    (checkout / "config/config.yaml").write_text("old-config", encoding="utf-8")
    (checkout / "config/config.yaml.example").write_text("defaults", encoding="utf-8")
    return checkout


def run_backup_stages(installation, *, before="", database=":", update=":"):
    script = (ROOT / "update.sh").read_text(encoding="utf-8")
    backup = script[:script.index('UPDATE_BRANCH="$(git symbolic-ref')]
    snapshot = next(line for line in backup.splitlines() if 'backup-db "$BACKUP_DIR/library.db"' in line)
    restore = script[script.index("# 5. 恢复配置"):script.index("# 更新 Nginx 配置")]
    block = "\n".join([before, backup.replace(snapshot, database), update, restore])
    return subprocess.run(
        [bash_path(), "--noprofile", "--norc", "-c", block], cwd=installation.parent,
        env={**os.environ, "HOME": installation.parent.as_posix()},
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )


@pytest.mark.parametrize("failed", [False, True])
def test_update_preserves_live_edits_and_recovers_only_missing_config(installation, failed):
    result = run_backup_stages(
        installation,
        update='printf new-env > .env\nmv config/config.yaml config/previous.yaml\n' + ("false" if failed else ":"),
    )
    assert result.returncode == int(failed), result.stderr
    backup, = (installation / ".backup").iterdir()
    assert (backup / ".env").read_text() == "old-env"
    assert (backup / "config.yaml").read_text() == "old-config"
    assert (installation / ".env").read_text() == "new-env"
    assert (installation / "config/config.yaml").read_text() == "old-config"


def test_incomplete_configuration_backup_never_replaces_live_files(installation):
    result = run_backup_stages(
        installation,
        before='cp() { printf partial > "$2"; return 1; }',
        database="touch snapshot-started",
    )
    assert result.returncode != 0
    assert not (installation / "snapshot-started").exists()
    backup, = (installation / ".backup").iterdir()
    assert not list(backup.iterdir())
    assert (installation / ".env").read_text() == "old-env"
    assert (installation / "config/config.yaml").read_text() == "old-config"


def test_failed_database_snapshot_stops_update_and_preserves_live_config(installation):
    result = run_backup_stages(
        installation,
        database="printf new-config > config/config.yaml\nfalse",
        update="touch update-started",
    )
    assert result.returncode != 0
    assert not (installation / "update-started").exists()
    assert (installation / "config/config.yaml").read_text() == "new-config"


def test_updates_in_same_second_keep_distinct_snapshots(installation):
    before = "date() { printf 20261214_070000; }"
    first = run_backup_stages(installation, before=before)
    assert first.returncode == 0, first.stderr
    (installation / ".env").write_text("new-env", encoding="utf-8")
    second = run_backup_stages(installation, before=before)
    assert second.returncode == 0, second.stderr
    assert sorted(path.read_text() for path in (installation / ".backup").glob("*/.env")) == ["new-env", "old-env"]


@pytest.mark.parametrize("script", ["deploy.sh", "update.sh"])
@pytest.mark.parametrize("state", ["clean", "dirty", "staged", "diverged"])
def test_update_keeps_writing_branch_and_never_discards_changes(tmp_path, script, state):
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", str(remote))
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", str(remote), str(checkout))
    git(checkout, "config", "user.name", "test")
    git(checkout, "config", "user.email", "test@example.invalid")
    git(checkout, "switch", "-c", "ai-writing")
    source = checkout / "code.txt"
    source.write_text("base\n", encoding="utf-8")
    git(checkout, "add", "code.txt")
    git(checkout, "commit", "-m", "base")
    git(checkout, "push", "-u", "origin", "ai-writing")
    base = git(checkout, "rev-parse", "HEAD")
    source.write_text("remote\n", encoding="utf-8")
    git(checkout, "commit", "-am", "remote update")
    git(checkout, "push", "origin", "ai-writing")
    upstream = git(checkout, "rev-parse", "HEAD")
    # Reset only this test-created disposable repository to model an old installation.
    git(checkout, "reset", "--hard", base)
    if state != "clean":
        source.write_text("local work\n", encoding="utf-8")
        if state == "staged":
            git(checkout, "add", "code.txt")
        elif state == "diverged":
            git(checkout, "commit", "-am", "local work")
    previous = git(checkout, "rev-parse", "HEAD")
    text = (ROOT / script).read_text(encoding="utf-8")
    start = text.index('UPDATE_BRANCH="$(git symbolic-ref')
    end_token = 'git merge --ff-only "origin/$UPDATE_BRANCH"'
    block = text[start:text.index(end_token, start) + len(end_token)]
    result = subprocess.run(
        [bash_path(), "--noprofile", "--norc", "-e", "-c", block], cwd=checkout,
        env={**os.environ, "BACKUP_DIR": tmp_path.as_posix()}, capture_output=True, text=True,
        encoding="utf-8", timeout=20,
    )
    assert git(checkout, "branch", "--show-current") == "ai-writing"
    if state == "clean":
        assert result.returncode == 0, result.stderr
        assert git(checkout, "rev-parse", "HEAD") == upstream
        assert source.read_text() == "remote\n"
    else:
        assert result.returncode != 0
        assert git(checkout, "rev-parse", "HEAD") == previous
        assert source.read_text() == "local work\n"
        if state == "staged":
            assert git(checkout, "diff", "--cached", "--name-only") == "code.txt"


def test_failed_health_check_reports_failure_and_keeps_backup(tmp_path):
    text = (ROOT / "update.sh").read_text(encoding="utf-8")
    block = text[text.index("HEALTHY=false"):]
    sentinel = tmp_path / "previous-commit.txt"
    sentinel.write_text("old-commit", encoding="utf-8")
    result = subprocess.run(
        [bash_path(), "--noprofile", "--norc", "-e", "-c",
         'sleep() { :; }; sudo() { :; }; curl() { return 22; };\n' + block],
        env={**os.environ, "BACKUP_DIR": tmp_path.as_posix(), "SERVICE_NAME": "test",
             "FLASK_PORT": "1", "RED": "", "GREEN": "", "YELLOW": "", "NC": ""},
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert result.returncode == 1
    assert sentinel.read_text() == "old-commit"
