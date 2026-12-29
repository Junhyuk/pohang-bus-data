import json
import os
import tempfile
import unittest
from pathlib import Path
from subprocess import CalledProcessError
from unittest.mock import patch

import delivery
import tago
from catalog import ASSET, Route, Stop, manifest, write_snapshot
from changes import compare_stops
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
        self.changes = self.root / "route-changes.json"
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
        self.changes.write_bytes(b"previous")
        with (patch("delivery.release"), patch("delivery.download", side_effect=ValueError),
              patch("delivery.commit_pointer") as commit):
            with self.assertRaises(ValueError):
                delivery.publish(self.folder, self.pointer, "main")
            commit.assert_not_called()
            self.assertEqual(self.pointer.read_bytes(), before)
            self.assertEqual(self.changes.read_bytes(), b"previous")

    def test_retry_uploaded_tag(self):
        def run(*args):
            if args[:3] == ("gh", "release", "create"):
                raise CalledProcessError(1, "gh")

        with (patch("delivery.run", side_effect=run),
              patch("delivery.download", return_value=self.data)):
            delivery.publish(self.folder, self.pointer, "main", seed=True)
        self.assertEqual(self.pointer.read_bytes(), manifest(self.entry))
        self.assertTrue(self.changes.exists())
        result = json.loads(self.changes.read_bytes())
        self.assertIsNone(result["previous_tag"])
        self.assertEqual(result["summary"]["initial"], 1)

    def publish_comparison(self, previous, current=None):
        if current is not None:
            self.data = current
            self.folder = self.root / "updated"
            self.folder.mkdir()
            self.entry = write_snapshot(self.folder, current, 1700000000)
            (self.folder / "latest.json").write_bytes(manifest(self.entry))
        earlier = write_snapshot(self.root, previous, 1699999900)
        self.pointer.write_bytes(manifest(earlier))
        with (patch("delivery.run"), patch("delivery.download", side_effect=[previous, self.data])):
            delivery.publish(self.folder, self.pointer, "main")
        self.assertTrue(self.changes.exists())
        report = json.loads(self.changes.read_bytes())
        self.assertEqual(report["previous_tag"], earlier["tag"])
        self.assertEqual(report["previous_verified_at"], 1699999900)
        self.assertEqual(report["verified_at"], 1700000000)
        return report

    def test_unchanged_updates_verified_time_only(self):
        with patch("delivery.release", side_effect=AssertionError("unexpected release")):
            report = self.publish_comparison(self.data)
        self.assertEqual(report["tag"], report["previous_tag"])
        self.assertEqual(report["summary"]["unchanged"], 1)
        self.assertEqual(report["routes"][0]["status"], "unchanged")
        expected = dict(self.entry, tag=report["previous_tag"], changed_at=1699999900)
        self.assertEqual(self.pointer.read_bytes(), manifest(expected))

    def test_changed_route_and_repeat_visit_details(self):
        previous = sample()
        previous.routes[0] = previous.routes[0]._replace(
            name="예전 이름", start="옛 기점", end="옛 종점", interval_minutes=25)
        previous.stops["PHB1"][1] = Stop("PHB1", 8, "PHB2", "예전 이름", None, None)
        report = self.publish_comparison(previous)
        self.assertEqual(self.pointer.read_bytes(), manifest(self.entry))
        self.assertEqual(report["tag"], self.entry["tag"])
        self.assertEqual(report["summary"]["changed"], 1)
        route = report["routes"][0]
        self.assertEqual(route["status"], "changed")
        self.assertEqual(set(route["fields"]), {"name", "start", "end", "interval_minutes"})
        self.assertEqual(route["fields"]["name"], {"before": "예전 이름", "after": None})
        self.assertFalse(route["stop_order_changed"])
        change, = route["stop_changes"]
        self.assertEqual((change["stop_id"], change["visit"]), ("PHB2", 2))
        self.assertEqual(change["before"]["sequence"], 8)
        self.assertEqual(change["after"]["latitude"], 36.0)
        self.assertEqual(set(change["fields"]), {"name", "latitude", "longitude", "sequence"})

    def test_reordering_same_stops_is_not_an_addition(self):
        previous, current = sample(), sample()
        middle = Stop("PHB1", 3, "PHB3", "나")
        previous.stops["PHB1"].append(middle)
        current.stops["PHB1"].insert(1, middle._replace(sequence=2))
        current.stops["PHB1"][2] = current.stops["PHB1"][2]._replace(sequence=3)
        route, = self.publish_comparison(previous, current)["routes"]
        self.assertTrue(route["stop_order_changed"])
        self.assertEqual({(c["stop_id"], c["visit"], c["status"]) for c in route["stop_changes"]},
                         {("PHB2", 2, "changed"), ("PHB3", 1, "changed")})

    def test_added_and_removed_visits_are_counted_separately(self):
        previous, current = sample(), sample()
        current.stops["PHB1"][1] = Stop("PHB1", 2, "PHB3", "나")
        route, = self.publish_comparison(previous, current)["routes"]
        self.assertFalse(route["stop_order_changed"])
        self.assertEqual({(c["stop_id"], c["visit"], c["status"]) for c in route["stop_changes"]},
                         {("PHB2", 2, "removed"), ("PHB3", 1, "added")})

    def test_repeat_insertion_preserves_common_order(self):
        a = Stop("PHB1", 1, "PHB2", "가")
        b = Stop("PHB1", 3, "PHB3", "나")
        last = a._replace(sequence=4)
        moved, changes = compare_stops([a, b, last], [a, a._replace(sequence=2), b,
                                                      last._replace(sequence=5)])
        self.assertFalse(moved)
        added, = [c for c in changes if c["status"] == "added"]
        self.assertEqual((added["visit"], added["after"]["position"]), (2, 1))
        retained, = [c for c in changes if c["status"] == "changed"]
        self.assertEqual((retained["before"]["visit"], retained["after"]["visit"]), (2, 3))
        self.assertEqual(retained["fields"], ["sequence"])

    def test_first_repeated_visit_is_removed(self):
        a = Stop("PHB1", 1, "PHB2", "가")
        b = Stop("PHB1", 2, "PHB3", "나")
        last = a._replace(sequence=3)
        moved, changes = compare_stops([a, b, last], [b, last])
        self.assertFalse(moved)
        change, = changes
        self.assertEqual((change["status"], change["visit"], change["before"]["visit"]),
                         ("removed", 1, 1))

    def test_same_route_number_does_not_hide_added_or_removed_route_id(self):
        previous, current = sample(), sample()
        for data, ids in ((previous, range(2, 6)), (current, range(3, 7))):
            for i in ids:
                rid = f"PHB{i}"
                data.routes.append(Route(rid, "100"))
                data.stops[rid] = [Stop(rid, 1, "PHB2", "가")]
        report = self.publish_comparison(previous, current)
        self.assertEqual(report["summary"],
                         {"unchanged": 4, "changed": 0, "added": 1, "removed": 1, "initial": 0})
        by_id = {r["route_id"]: r for r in report["routes"]}
        self.assertEqual(by_id["PHB2"]["status"], "removed")
        self.assertEqual(by_id["PHB6"]["status"], "added")
        self.assertEqual(by_id["PHB3"]["status"], "unchanged")

    def test_incomplete_catalog_preserves_both_files(self):
        previous = sample()
        previous.routes.append(Route("PHB3", "200"))
        previous.stops["PHB3"] = [Stop("PHB3", 1, "PHB2", "가")]
        before = manifest(write_snapshot(self.root, previous, 1699999900))
        self.pointer.write_bytes(before)
        self.changes.write_bytes(b"previous")
        with (patch("delivery.download", return_value=previous),
              patch("delivery.run", side_effect=AssertionError("unexpected publish")),
              self.assertRaises(ValueError)):
            delivery.publish(self.folder, self.pointer, "main")
        self.assertEqual(self.pointer.read_bytes(), before)
        self.assertEqual(self.changes.read_bytes(), b"previous")

    def test_missing_key_fails_before_creating_files(self):
        folder = self.root / "new"
        with self.assertRaisesRegex(delivery.ProviderError, "^MissingKey$"):
            delivery.prepare(folder, "")
        self.assertFalse(folder.exists())

    def run_collect(self, replies, *, primary=True):
        folder = self.root / "new"
        output = self.root / "outputs"
        output.write_text("")
        args = ["delivery.py", "collect", str(folder)]
        if primary:
            args.append("--allow-runner-retry")
        env = {"TAGO_SERVICE_KEY": "secret", "GITHUB_OUTPUT": str(output)}
        client = tago.Client("secret", clock=lambda: 0, sleep=lambda _: None)
        with (patch.dict(os.environ, env, clear=True), patch("sys.argv", args),
              patch("delivery.Client", return_value=client),
              patch.object(client, "send", side_effect=replies)):
            delivery.main()
        return output.read_text(), folder.exists(), client.requests

    def test_only_first_runner_can_hand_off_an_unreachable_catalog(self):
        failures = [TimeoutError("private URL")] * 5
        self.assertEqual(self.run_collect(failures), ("retry=true\n", False, 5))
        with self.assertRaisesRegex(tago.ProviderError, "^TimeoutRequest$"):
            self.run_collect(failures, primary=False)
        self.assertEqual((self.root / "outputs").read_text(), "")
        self.assertFalse((self.root / "new").exists())

    def test_no_handoff_after_http_response_or_mid_collection(self):
        network = OSError("secret")
        quota = (429, "10", None)
        roster = (200, None, {"header": {"resultCode": "00"}, "body": {
            "pageNo": 1, "numOfRows": 300, "totalCount": 1,
            "items": {"item": {"routeid": "PHB1", "routeno": "1"}}}})
        for replies in ([quota] * 3, [(401, None, None)], [tago.ssl.SSLError("private")],
                        [quota] + [network] * 4, [roster] + [network] * 5):
            with self.subTest(first=type(replies[0]).__name__):
                with self.assertRaises(tago.ProviderError):
                    self.run_collect(replies)
                self.assertEqual((self.root / "outputs").read_text(), "")
                self.assertFalse((self.root / "new").exists())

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
