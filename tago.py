"""Serial TAGO collection. Never expose request URLs, credentials or response bodies."""

import json
import re
import socket
import ssl
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode

from catalog import CITY_CODE, Catalog, Route, Stop, sort_key, validate

ROUTES = "getRouteNoList"
STOPS = "getRouteAcctoThrghSttnList"
DETAIL = "getRouteInfoIem"
PAGE_SIZE = 300
MAX_PAGES = 20
MAX_RETRIES = 32
TRANSIENT_WAITS = (2, 8, 25, 60)


class ProviderError(Exception):
    """Only fixed, non-sensitive error codes are allowed."""


class CatalogUnreachable(ProviderError):
    """All attempts to fetch the first route page failed in transport."""


def retry_after(value, now):
    value = (value or "").strip()
    if re.fullmatch("[0-9]+", value):
        return max(10, float(value))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(10, date.timestamp() - now)
    except (ValueError, TypeError, OverflowError, OSError):
        return 60


class Client:
    def __init__(self, key, *, clock=time.monotonic, sleep=time.sleep):
        if not key:
            raise ProviderError("MissingKey")
        self.key = key
        self.clock, self.sleep = clock, sleep
        self.ready = 0
        self.requests = self.retries = 0
        self.connection = None

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def send(self, endpoint, params):
        if self.connection is None:
            self.connection = HTTPSConnection("apis.data.go.kr", timeout=20)
        query = urlencode(dict(params, cityCode=CITY_CODE, _type="json", serviceKey=self.key))
        path = "/1613000/BusRouteInfoInqireService/" + endpoint + "?" + query
        self.connection.request("GET", path, headers={"Accept": "application/json"})
        self.stage = "Headers"
        with self.connection.getresponse() as response:
            if response.status != 200:
                return response.status, response.getheader("Retry-After"), None
            self.stage = "Body"
            payload = response.read(8_000_001)
        if len(payload) > 8_000_000:
            raise ProviderError("Oversize")
        try:
            obj = json.loads(payload)
        except (UnicodeError, json.JSONDecodeError):
            raise ProviderError("NonJSON") from None
        if not isinstance(obj, dict) or "OpenAPI_ServiceResponse" in obj:
            raise ProviderError("PortalRejected")
        return 200, None, obj.get("response")

    def __call__(self, endpoint, **params):
        # Never restart a partial collection or retry an upstream rejection elsewhere.
        unreachable = self.requests == 0 and endpoint == ROUTES and params.get("pageNo") == 1
        for attempt in range(5):
            self.sleep(max(0, self.ready - self.clock()))
            self.ready = self.clock() + 0.5
            self.requests += 1
            self.stage = "Request"
            try:
                status, retry, response = self.send(endpoint, params)
            except ssl.SSLError:
                raise ProviderError("TLS") from None
            except TimeoutError:
                reason, waits = "Timeout" + self.stage, TRANSIENT_WAITS
            except socket.gaierror:
                reason, waits = "DNS", TRANSIENT_WAITS
            except (OSError, HTTPException):
                reason, waits = "Network", TRANSIENT_WAITS
            else:
                unreachable = False
                if status == 429:
                    delay = retry_after(retry, time.time())
                    if delay > 60:
                        raise ProviderError("RateLimit")
                    reason, waits = "RateLimit", (delay, delay)
                elif status in (408, 500, 502, 503, 504):
                    reason, waits = "HTTPUnavailable", TRANSIENT_WAITS
                elif status != 200:
                    raise ProviderError("HTTPRejected")
                else:
                    if not isinstance(response, dict) or not isinstance(response.get("header"), dict):
                        raise ProviderError("InvalidHeader")
                    code = response["header"].get("resultCode")
                    if code in ("00", "0000"):
                        body = response.get("body")
                        if not isinstance(body, dict):
                            raise ProviderError("InvalidBody")
                        return body
                    if code in ("99", 99):
                        reason, waits = "TAGO99", (1, 2, 15, 60)
                    elif code == "04":
                        reason, waits = "TAGO04", (1, 2)
                    else:
                        raise ProviderError("TAGORejected")
            self.close()
            if attempt >= len(waits) or self.retries >= MAX_RETRIES:
                if unreachable:
                    raise CatalogUnreachable(reason)
                raise ProviderError(reason)
            self.retries += 1
            self.ready = self.clock() + waits[attempt]


def field(row, name):
    value = row.get(name)
    return (str(value).strip() or None) if type(value) in (str, int, float) else None


def integer(row, name):
    value = field(row, name)
    if value and re.fullmatch("[0-9]+", value):
        return int(value)
    raise ProviderError("InvalidInteger")


def items(body):
    values = body.get("items")
    if isinstance(values, dict):
        values = values.get("item")
    if isinstance(values, dict):
        return [values]
    if isinstance(values, list) and all(isinstance(row, dict) for row in values):
        return values
    if values in (None, "") and integer(body, "totalCount") == 0:
        return []
    raise ProviderError("InvalidItems")


def pages(fetch, endpoint, **params):
    result, total = [], None
    for n in range(1, MAX_PAGES + 1):
        body = fetch(endpoint, pageNo=n, numOfRows=PAGE_SIZE, **params)
        count = integer(body, "totalCount")
        if (integer(body, "pageNo") != n or integer(body, "numOfRows") != PAGE_SIZE
                or not 1 <= count <= PAGE_SIZE * MAX_PAGES or total not in (None, count)):
            raise ProviderError("InvalidPage")
        total = count
        chunk = items(body)
        if len(chunk) != min(PAGE_SIZE, total - len(result)):
            raise ProviderError("IncompletePage")
        result.extend(chunk)
        if len(result) == total:
            return result
    raise ProviderError("PageLimit")


def route_time(row, prefix):
    # TimeFormatter.normalizedVehicleTime interprets short vehicle values as minutes.
    value = field(row, prefix + "time")
    if not value:
        value = field(row, prefix + "vehicletime")
        if value and re.fullmatch("[0-9]+", value):
            if len(value) < 4:
                minutes = int(value)
                return "%02d:%02d" % divmod(minutes, 60) if minutes else None
            value = value[:4]
    if not value:
        return None
    match = re.fullmatch(r"([01][0-9]|2[0-3]):?([0-5][0-9])", value)
    return ":".join(match.groups()) if match else None


def route(row, detail=None):
    rid = field(row, "routeid")
    number = field(row, "routeno")
    if not rid or not number or not re.fullmatch("PHB[0-9]{1,27}", rid):
        raise ProviderError("InvalidRoute")
    if detail is not None and field(detail, "routeid") != rid:
        raise ProviderError("WrongDetail")
    first = last = interval = kind = None
    for source in (row, detail or {}):
        first = route_time(source, "start") or first
        end = route_time(source, "end")
        if end and end != first:
            last = end
        if field(source, "intervaltime"):
            interval = integer(source, "intervaltime") or interval
        kind = field(source, "routetp") or kind
    return Route(rid, number, field(row, "routenm"), field(row, "startnodenm"),
                 field(row, "endnodenm"), first, last, interval, kind)


def coordinates(row):
    try:
        lat = float(field(row, "gpslati") or field(row, "gpslatitude") or "")
        lon = float(field(row, "gpslong") or field(row, "gpslongitude") or "")
    except ValueError:
        return None, None
    for y, x in ((lat, lon), (lon, lat)):
        if 35.6 <= y <= 36.5 and 128.8 <= x <= 130:
            return y, x
    return None, None


def stops(rid, rows):
    result = []
    for row in rows:
        if "routeid" in row and field(row, "routeid") != rid:
            raise ProviderError("WrongRoute")
        sid, name = field(row, "nodeid"), field(row, "nodenm")
        if not sid or not name:
            raise ProviderError("InvalidStop")
        result.append(Stop(rid, integer(row, "nodeord"), sid, name, *coordinates(row)))
    if len(result) != len({s.sequence for s in result}):
        raise ProviderError("DuplicateSequence")
    return sorted(result, key=lambda stop: stop.sequence)


def collect(fetch):
    rows = pages(fetch, ROUTES)
    roster = [route(row) for row in rows]
    if len({r.id for r in roster}) != len(roster):
        raise ProviderError("DuplicateRoute")
    routes, occurrences = [], {}
    for row, r in zip(rows, roster):
        occurrences[r.id] = stops(r.id, pages(fetch, STOPS, routeId=r.id))
        body = fetch(DETAIL, routeId=r.id)
        details = items(body)
        if len(details) != 1 or ("totalCount" in body and integer(body, "totalCount") != 1):
            raise ProviderError("BadDetail")
        routes.append(route(row, details[0]))
    data = Catalog(sorted(routes, key=sort_key), occurrences)
    validate(data)
    return data
