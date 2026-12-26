import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch


DOVECOT = Path(__file__).resolve().parents[2] / "core" / "dovecot"
if not DOVECOT.is_dir():
    raise unittest.SkipTest("Dovecot sources are available in the core Compose suite")

sys.path.insert(0, str(DOVECOT))
import imap_status

socrate_system = ModuleType("socrate.system")
socrate_system.mailbox_shard = lambda _email: "test"
with patch.dict(sys.modules, {"socrate.system": socrate_system}):
    import rebuild_fts
sys.path.pop(0)


class ImapStatusTests(unittest.TestCase):
    def test_queue_status_is_independent_of_completion(self):
        with TemporaryDirectory() as directory:
            marker = Path(directory) / "pending"
            progress = Path(directory) / "status.json"
            progress.write_text(json.dumps({"active": 1, "queued": 60}), encoding="utf-8")
            with (
                patch.object(imap_status, "REBUILD_MARKERS", (marker,)),
                patch.object(imap_status, "PROGRESS_FILE", progress),
                patch.object(imap_status.subprocess, "run") as run,
            ):
                run.return_value = subprocess.CompletedProcess([], 3, "mail-index-rebuild EXITED\n")
                self.assertEqual(imap_status.rebuild_status(), {"state": "complete"})
                marker.touch()
                for worker, expected in (("STARTING", "pending"), ("RUNNING", "running"), ("EXITED", "failed")):
                    with self.subTest(worker=worker):
                        run.return_value = subprocess.CompletedProcess(
                            [], 0 if worker == "RUNNING" else 3, f"mail-index-rebuild {worker}\n",
                        )
                        status = imap_status.rebuild_status()
                        self.assertEqual(status["state"], expected)
                        if worker == "RUNNING":
                            self.assertEqual((status["active"], status["queued"]), (1, 60))

    def test_rebuild_is_pending_until_the_services_start(self):
        # The migration queues the rebuild only after it has moved all mailboxes.
        with (
            TemporaryDirectory() as directory,
            patch.object(imap_status, "REBUILD_MARKERS", (Path(directory) / "pending",)),
            patch.object(imap_status.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 4, "unix:///run/supervisor.sock no such file\n")
            self.assertEqual(imap_status.rebuild_status(), {"state": "pending"})

    def test_rebuild_finishing_during_the_query_is_complete(self):
        with TemporaryDirectory() as directory:
            marker = Path(directory) / "pending"
            marker.touch()

            def finish(*_args, **_kwargs):
                marker.unlink()
                return subprocess.CompletedProcess([], 3, "mail-index-rebuild EXITED\n")

            with (
                patch.object(imap_status, "REBUILD_MARKERS", (marker,)),
                patch.object(imap_status.subprocess, "run", side_effect=finish),
            ):
                self.assertEqual(imap_status.rebuild_status(), {"state": "complete"})

    def test_failed_rebuild_has_no_live_counters(self):
        with TemporaryDirectory() as directory:
            marker = Path(directory) / "pending"
            marker.touch()
            progress = Path(directory) / "status.json"
            progress.write_text(
                json.dumps({"phase": "INBOX indexing", "sampled_at": 1000, "active": 1, "queued": 60}),
                encoding="utf-8",
            )
            with (
                patch.object(imap_status, "REBUILD_MARKERS", (marker,)),
                patch.object(imap_status, "PROGRESS_FILE", progress),
                patch.object(imap_status.subprocess, "run") as run,
            ):
                run.return_value = subprocess.CompletedProcess([], 3, "mail-index-rebuild EXITED\n")
                self.assertEqual(
                    imap_status.rebuild_status(),
                    {"state": "failed", "phase": "INBOX indexing", "sampled_at": 1000},
                )

    def test_progress_with_a_constant_queue(self):
        request = {"username": "user@example.test", "mailbox": "INBOX", "status": "working"}
        with (
            patch.object(rebuild_fts, "pending_index_requests", side_effect=[[request]] * 3 + [[]]),
            patch.object(rebuild_fts, "indexing_errors", return_value=set()),
            patch.object(rebuild_fts, "mailbox_progress", side_effect=[
                ("index at UID 10", (10, 4)),
                ("index at UID 12", (12, 6)),
                ("index stats unavailable", None),
            ]),
            patch.object(rebuild_fts, "report_progress") as report,
            patch.object(rebuild_fts, "log"),
            patch.object(rebuild_fts.time, "monotonic", side_effect=[0, 0, 30, 60, 90, 90]),
            patch.object(rebuild_fts.time, "time", side_effect=[1000, 1030, 1030, 1060, 1090]),
            patch.object(rebuild_fts.time, "sleep"),
        ):
            rebuild_fts.wait_for_indexing({"user@example.test"}, "INBOX indexing", 1, set())
        first, advanced, unavailable, drained = [call.kwargs for call in report.call_args_list]
        self.assertIsNone(first["last_progress_at"])
        self.assertEqual((advanced["active"], advanced["queued"]), (1, 0))
        self.assertEqual(advanced["last_progress_at"], 1030)
        self.assertEqual(unavailable["last_progress_at"], 1030)
        self.assertEqual((drained["active"], drained["queued"]), (0, 0))
