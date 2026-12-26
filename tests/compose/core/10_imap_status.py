"""Verify that the IMAP status command works in the running Compose stack."""
import json
import subprocess
import sys
from pathlib import Path


if __name__ == "__main__":
    subprocess.run([sys.executable, "-m", "unittest", "tests.unit.test_imap_status"], check=True)
    compose = Path(__file__).with_name("docker-compose.yml")
    status = json.loads(subprocess.check_output(
        ["docker", "compose", "-f", str(compose), "exec", "-T", "imap", "python3", "/imap_status.py"],
        text=True,
    ))
    assert status == {"imap_ready": True, "index_rebuild": {"state": "complete"}}, status
