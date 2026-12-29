import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import catalog
import tago
from catalog import (ASSET, Catalog, Route, Stop, digest, manifest, read_manifest,
                     read_snapshot, write_snapshot)


def sample():
    return Catalog([Route("PHB1", "100", None, "기점", "종점", "06:00", "22:30", 20, "시내")],
                   {"PHB1": [Stop("PHB1", 1, "PHB2", "가", 36.0, 129.0),
                             Stop("PHB1", 2, "PHB2", "가", 36.0, 129.0)]})


def page(rows, n=1, count=None):
    return dict(pageNo=n, numOfRows=300, totalCount=len(rows) if count is None else count,
                items=dict(item=rows[0] if len(rows) == 1 else rows))


class ProviderTests(unittest.TestCase):
    def test_static_collection(self):
        rid = "PHB1"
        route = dict(routeid=rid, routeno=100, startnodenm="기점", endnodenm="종점",
                     startvehicletime=360, endvehicletime=360)
        detail = dict(routeid=rid, endtime=2230, intervaltime=20, routetp="시내")
        stops = [dict(nodeord=i, nodeid="PHB2", nodenm="가", routeid=rid,
                      gpslati=129.0, gpslong=36.0) for i in (2, 1)]
        fetch = Mock(side_effect=[page([route]), page(stops), {"items": {"item": detail}}])
        self.assertEqual(tago.collect(fetch), sample())
        self.assertEqual([call.args[0] for call in fetch.call_args_list],
                         [tago.ROUTES, tago.STOPS, tago.DETAIL])
        self.assertEqual(fetch.call_args.kwargs["routeId"], rid)

    def test_page_contract(self):
        head = page([{"id": i} for i in range(300)], count=301)
        tail = page([{"id": 300}], 2, 301)
        for endpoint in (tago.ROUTES, tago.STOPS):
            result = tago.pages(Mock(side_effect=[head, tail]), endpoint)
            self.assertEqual(result[-1], {"id": 300})
            for bad in (dict(tail, pageNo=1), dict(tail, totalCount=299),
                        dict(tail, numOfRows=10), dict(tail, items={"item": []})):
                with self.assertRaises(tago.ProviderError):
                    tago.pages(Mock(side_effect=[head, bad]), endpoint)
        with self.assertRaises(tago.ProviderError):
            tago.pages(Mock(return_value=page([])), tago.ROUTES)

    def test_identity_and_order(self):
        row = dict(routeid="PHB1", routeno="1")
        stop = dict(nodeid="PHB2", nodenm="정류장", nodeord=1)
        for rows in ([stop, stop], [dict(stop, routeid="PHB3")], [dict(stop, nodeord=-1)],
                     [dict(stop, nodeid="")], [dict(stop, nodenm=None)]):
            with self.assertRaises(tago.ProviderError):
                tago.stops("PHB1", rows)
        with self.assertRaises(tago.ProviderError):
            tago.collect(Mock(return_value=page([row, row])))
        with self.assertRaises(tago.ProviderError):
            tago.route(row, {"routeid": "PHB2"})
        self.assertEqual(tago.items({"items": "", "totalCount": 0}), [])

    def test_missing_detail_cannot_be_treated_as_verification(self):
        roster = page([dict(routeid="PHB1", routeno="1")])
        stops = page([dict(nodeid="PHB2", nodenm="정류장", nodeord=1)])
        with self.assertRaisesRegex(tago.ProviderError, "^BadDetail$"):
            tago.collect(Mock(side_effect=[roster, stops, {"items": "", "totalCount": 0}]))

    def test_schedule_normalization(self):
        for raw, expected in (("0600", "06:00"), (330, "05:30"), (223010, "22:30"),
                              (0, None), ("2460", None), (None, None)):
            self.assertEqual(tago.route_time(dict(startvehicletime=raw), "start"), expected)
        r = tago.route(dict(routeid="PHB1", routeno=123, starttime="0600", endtime="0600"))
        self.assertEqual((r.first_time, r.last_time), ("06:00", None))

    def test_backoff_and_quota(self):
        def response(code):
            return 200, None, {"header": {"resultCode": code}, "body": {}}
        client = tago.Client("test", clock=lambda: 0, sleep=Mock())
        client.send = Mock(side_effect=[(429, "10", None), response("99"), response("00")])
        self.assertEqual(client(tago.ROUTES), {})
        self.assertEqual([c.args[0] for c in client.sleep.call_args_list], [0, 10, 2])
        for payload, attempts in ((response(99), 5), ((429, "61", None), 1),
                                  ((429, "10", None), 3), (response("22"), 1), ((302, "", None), 1)):
            client.send = Mock(return_value=payload)
            with self.assertRaises(tago.ProviderError):
                client(tago.STOPS)
            self.assertEqual(client.send.call_count, attempts)
        client.retries = tago.MAX_RETRIES
        client.send = Mock(return_value=response(99))
        with self.assertRaises(tago.ProviderError):
            client(tago.ROUTES)
        self.assertEqual(client.send.call_count, 1)

    def test_transient_failures_recover_on_fourth_retry(self):
        for failure in (OSError("private"), (503, None, None)):
            waits = []
            client = tago.Client("test", clock=lambda: 0, sleep=waits.append)
            success = (200, None, {"header": {"resultCode": "00"}, "body": {"ok": True}})
            client.send = Mock(side_effect=[failure] * 4 + [success])
            self.assertEqual(client(tago.STOPS), {"ok": True})
            self.assertEqual(waits, [0, 2, 8, 25, 60])
            self.assertEqual((client.requests, client.retries), (5, 4))

    def test_transient_retry_limits_and_redaction(self):
        for failure, reason, used, attempts in (
                (OSError("private"), "Network", 0, 5),
                ((504, None, None), "HTTPUnavailable", 0, 5),
                (OSError("private"), "Network", 31, 2),
                (tago.ssl.SSLError("private"), "TLS", 0, 1),
                ((401, None, None), "HTTPRejected", 0, 1)):
            client = tago.Client("test", clock=lambda: 0, sleep=Mock())
            client.retries = used
            client.send = Mock(side_effect=[failure] * 5)
            with self.assertRaisesRegex(tago.ProviderError, f"^{reason}$"):
                client(tago.DETAIL)
            self.assertEqual((client.requests, client.retries), (attempts, used + attempts - 1))

    @patch("tago.HTTPSConnection")
    def test_timeouts_identify_stage_without_private_details(self, connection):
        for stage in ("Request", "Headers", "Body"):
            with self.subTest(stage=stage):
                connection.reset_mock(return_value=True)
                conn = connection.return_value
                response = conn.getresponse.return_value.__enter__.return_value
                response.status = 200
                method = {"Request": conn.request, "Headers": conn.getresponse,
                          "Body": response.read}[stage]
                method.side_effect = TimeoutError("private request URL")
                client = tago.Client("secret", clock=lambda: 0, sleep=lambda _: None)
                with self.assertRaisesRegex(tago.ProviderError, "^Timeout" + stage + "$"):
                    client(tago.STOPS, routeId="PHB1")
                self.assertEqual((client.requests, client.retries), (5, 4))

    @patch("tago.HTTPSConnection")
    def test_tago_scope_and_redaction(self, connection):
        response = connection.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b"invalid confidential response"
        client = tago.Client("test")
        with self.assertRaisesRegex(tago.ProviderError, "^NonJSON$"):
            client(tago.ROUTES)
        self.assertIn("cityCode=37010", connection.return_value.request.call_args.args[1])
        connection.assert_called_once_with("apis.data.go.kr", timeout=20)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.entry = write_snapshot(self.root, sample(), 1700000000)

    def test_round_trip_and_stability(self):
        path = self.root / "latest.json"
        path.write_bytes(manifest(self.entry))
        self.assertEqual(read_manifest(path), self.entry)
        data = read_snapshot(self.root / ASSET, self.entry)
        self.assertEqual(data, sample())
        folder = self.root / "again"
        folder.mkdir()
        later = write_snapshot(folder, data, 1700000010)
        for key in ("sha256", "content_sha256"):
            self.assertEqual(self.entry[key], later[key])
        data.routes[0] = data.routes[0]._replace(interval_minutes=15)
        self.assertNotEqual(self.entry["content_sha256"], catalog.records(data)[0])

    def test_reject_corrupt_and_wrong_identity(self):
        path = self.root / "latest.json"
        for entry in (dict(self.entry, city_code="0"), dict(self.entry, tag="v1"),
                      dict(self.entry, size_bytes=True), dict(self.entry, route_count=0)):
            path.write_bytes(manifest(entry))
            with self.assertRaises(ValueError):
                read_manifest(path)
        path = self.root / ASSET
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE route SET number='changed'")
        for sha in (self.entry["sha256"], digest(path.read_bytes())):
            with self.assertRaises(ValueError):
                read_snapshot(path, dict(self.entry, sha256=sha))

    def test_reject_extra_schema(self):
        path = self.root / ASSET
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE extra(x TEXT)")
        with self.assertRaises(ValueError):
            read_snapshot(path, dict(self.entry, sha256=digest(path.read_bytes()),
                                     size_bytes=path.stat().st_size))

    def test_loss_guard(self):
        baseline = sample()
        for current in (Catalog([], {}), Catalog(baseline.routes, {"PHB1": []})):
            with self.assertRaises(ValueError):
                catalog.compare(baseline, current)
