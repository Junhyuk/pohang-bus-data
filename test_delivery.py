import tempfile
import unittest
from pathlib import Path
from subprocess import CalledProcessError
from unittest.mock import patch

import delivery
from catalog import ASSET, manifest, write_snapshot
from test_catalog import sample


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        report = patch("delivery.report")
        report.start()
        self.addCleanup(report.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pointer = self.root / "latest.json"
        self.pointer.write_text('{"schema_version":1,"cities":{}}')
        self.folder = self.root / "candidate"
        self.folder.mkdir()
        self.data = sample()
        self.entry = write_snapshot(self.folder, self.data, 1700000000)
        (self.folder / "latest.json").write_bytes(manifest(self.entry))

    def test_reject_incomplete_and_stale(self):
        self.pointer.write_bytes(manifest(self.entry))
        with patch("delivery.run") as run:
            with self.assertRaises(ValueError):
                delivery.publish(self.folder, self.pointer, "main")
            self.assertEqual(self.pointer.read_bytes(), manifest(self.entry))
            delivery.publish(self.folder, self.pointer, "main", seed=True)
            run.assert_not_called()

    def test_publish_after_verification_only(self):
        events = []
        with (patch("delivery.release", side_effect=lambda *a: events.append("create")),
              patch("delivery.download", side_effect=lambda *a: events.append("verify") or self.data),
              patch("delivery.commit_pointer", side_effect=lambda *a: events.append("commit"))):
            delivery.publish(self.folder, self.pointer, "main", seed=True)
            self.assertEqual(events, ["create", "verify", "commit"])

    def test_bad_upload_preserves_pointer(self):
        before = self.pointer.read_bytes()
        with (patch("delivery.release"), patch("delivery.download", side_effect=ValueError),
              patch("delivery.commit_pointer") as commit):
            with self.assertRaises(ValueError):
                delivery.publish(self.folder, self.pointer, "main")
            commit.assert_not_called()
            self.assertEqual(self.pointer.read_bytes(), before)

    def test_retry_uploaded_tag(self):
        with (patch("delivery.run", side_effect=CalledProcessError(1, "gh")),
              patch("delivery.download", return_value=self.data),
              patch("delivery.commit_pointer") as commit):
            delivery.publish(self.folder, self.pointer, "main", seed=True)
            commit.assert_called_once_with(self.pointer, self.entry)

    def test_unchanged_updates_verified_time_only(self):
        earlier = write_snapshot(self.root, self.data, 1699999900)
        self.pointer.write_bytes(manifest(earlier))
        with (patch("delivery.release") as release, patch("delivery.download", return_value=self.data),
              patch("delivery.commit_pointer") as commit):
            delivery.publish(self.folder, self.pointer, "main")
            release.assert_not_called()
            commit.assert_called_once_with(self.pointer, dict(earlier, verified_at=1700000000))

    def test_bad_candidate_never_published(self):
        (self.folder / ASSET).write_bytes(b"bad")
        with patch("delivery.run") as run, self.assertRaises(ValueError):
            delivery.publish(self.folder, self.pointer, "main")
        run.assert_not_called()

    def test_no_token_and_untrusted_branches(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(delivery.authorized(False))
            self.assertFalse(delivery.authorized(True))

    @patch("delivery.collect", return_value=sample())
    def test_local_candidate(self, collect):
        folder = self.root / "new"
        delivery.prepare(folder, "dummy-value")
        self.assertTrue((folder / ASSET).exists())
        self.assertTrue((folder / "latest.json").exists())
        with self.assertRaises(FileExistsError):
            delivery.prepare(folder, "dummy-value")

    @patch("delivery.collect", side_effect=delivery.ProviderError("TAGO99"))
    def test_failure_leaves_no_partial_candidate(self, collect):
        folder = self.root / "new"
        with self.assertRaises(delivery.ProviderError):
            delivery.prepare(folder, "dummy-value")
        self.assertFalse(folder.exists())
