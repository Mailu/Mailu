import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DOVECOT = ROOT / "core/dovecot"


def run_script(tmp_path, script_name, state="RUNNING"):
    mail = tmp_path / "mail"
    mail.mkdir(exist_ok=True)
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    supervisor = bindir / "supervisorctl"
    supervisor.write_text(
        "#!/bin/sh\n"
        "if [ \"$2\" = mail-index-rebuild ]; then\n"
        "  echo 'mail-index-rebuild " + state + " pid 1'\n"
        "else\n"
        "  echo 'dovecot " + state + " pid 2'\n"
        "  echo 'podop " + state + " pid 3'\n"
        "fi\n"
    )
    supervisor.chmod(0o755)
    script = (DOVECOT / script_name).read_text().replace("/mail/", str(mail) + "/")
    env = dict(os.environ, PATH=str(bindir) + ":" + os.environ.get("PATH", ""))
    return subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)


def test_readiness_waits_for_quota_but_not_fts(tmp_path):
    mail = tmp_path / "mail"
    mail.mkdir()
    (mail / ".fts-rebuild-pending").touch()
    (mail / ".index-rebuild-pending").touch()
    assert run_script(tmp_path, "supervisor-healthcheck").returncode != 0
    (mail / ".index-quota-ready").touch()
    assert run_script(tmp_path, "supervisor-healthcheck").returncode == 0
    assert run_script(tmp_path, "supervisor-healthcheck", "FATAL").returncode != 0


def test_index_status_distinguishes_complete_active_and_failed(tmp_path):
    mail = tmp_path / "mail"
    mail.mkdir()
    assert run_script(tmp_path, "index-rebuild-status").returncode == 0
    (mail / ".fts-rebuild-pending").touch()
    assert run_script(tmp_path, "index-rebuild-status").returncode == 1
    assert run_script(tmp_path, "index-rebuild-status", "EXITED").returncode == 2
    (mail / ".index-rebuild-error").touch()
    assert run_script(tmp_path, "index-rebuild-status").returncode == 2
