"""Pohang static catalog v1. All timestamps are UTC Unix seconds."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

CITY = "pohang"
CITY_CODE = "37010"
NAMESPACE = "tago"
ASSET = "pohang.sqlite"
MAX_BYTES = 64 * 1024 * 1024
MAX_ROUTES = 10_000
MAX_OCCURRENCES = 500_000
SCHEMA = (
    "CREATE TABLE metadata(city TEXT,namespace TEXT,content_sha256 TEXT,city_code TEXT)",
    "CREATE TABLE route(route_index INTEGER,route_id TEXT,number TEXT,name TEXT,"
    "start_name TEXT,end_name TEXT,first_time TEXT,last_time TEXT,interval_minutes INTEGER,"
    "route_type TEXT,stop_count INTEGER)",
    "CREATE TABLE occurrence(route_id TEXT,position INTEGER,variant_id TEXT,"
    "sequence INTEGER,stop_id TEXT,name TEXT,latitude REAL,longitude REAL)",
)


class Route(NamedTuple):
    id: str
    number: str
    name: str | None = None
    start: str | None = None
    end: str | None = None
    first_time: str | None = None
    last_time: str | None = None
    interval_minutes: int | None = None
    route_type: str | None = None


class Stop(NamedTuple):
    variant_id: str
    sequence: int
    id: str
    name: str
    latitude: float | None = None
    longitude: float | None = None


class Catalog(NamedTuple):
    routes: list[Route]
    stops: dict[str, list[Stop]]


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def tag(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("v%Y%m%d-%H%M%S")


def manifest(entry):
    obj = {"schema_version": 1, "cities": {CITY: entry}}
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def read_manifest(path: Path):
    obj = json.loads(path.read_bytes())
    if (obj.keys() != {"schema_version", "cities"} or type(obj["schema_version"]) is not int
            or obj["schema_version"] != 1 or not isinstance(obj["cities"], dict)):
        raise ValueError("invalid manifest")
    if not obj["cities"]:
        return None
    if obj["cities"].keys() != {CITY}:
        raise ValueError("wrong city")
    entry = obj["cities"][CITY]
    numbers = {"route_count", "occurrence_count", "size_bytes", "verified_at", "changed_at"}
    fields = numbers | {"namespace", "city_code", "tag", "sha256", "content_sha256"}
    if (entry.keys() != fields or entry["namespace"] != NAMESPACE or entry["city_code"] != CITY_CODE
            or any(type(entry[k]) is not int for k in numbers)
            or not 1 <= entry["size_bytes"] <= MAX_BYTES
            or not 1 <= entry["route_count"] <= MAX_ROUTES
            or not entry["route_count"] <= entry["occurrence_count"] <= MAX_OCCURRENCES
            or not 0 < entry["changed_at"] <= entry["verified_at"]
            or entry["tag"] != tag(entry["changed_at"])
            or not all(re.fullmatch("[0-9a-f]{64}", entry[k]) for k in ("sha256", "content_sha256"))):
        raise ValueError("bad manifest entry")
    return entry


def sort_key(route):
    parts = re.split("([0-9]+)", route.number.casefold())
    return (bool(re.search("[가-힣]", route.number)),
            tuple(int(p) if i % 2 else p for i, p in enumerate(parts)), route.id)


def check_text(value):
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value.encode()) > 4096 or re.search(r"[\x00-\x1f\x7f]", value)):
        raise ValueError("invalid text")


def validate(data):
    ids = {r.id for r in data.routes}
    if (not 1 <= len(data.routes) <= MAX_ROUTES or ids != data.stops.keys()
            or len(ids) != len(data.routes) or sum(map(len, data.stops.values())) > MAX_OCCURRENCES
            or sorted(data.routes, key=sort_key) != data.routes):
        raise ValueError("incomplete or unordered roster")
    for route in data.routes:
        rid = route.id
        if not re.fullmatch("PHB[0-9]{1,27}", rid) or not data.stops[rid]:
            raise ValueError("missing route or stops")
        check_text(route.number)
        for value in (route.name, route.start, route.end, route.route_type):
            if value is not None:
                check_text(value)
        for value in (route.first_time, route.last_time):
            if value is not None and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
                raise ValueError("invalid time")
        interval = route.interval_minutes
        if interval is not None and (type(interval) is not int or not 1 <= interval <= 1440):
            raise ValueError("invalid interval")
        previous = -1
        for stop in data.stops[rid]:
            if (stop.variant_id != rid or not re.fullmatch("PHB[0-9]{1,27}", stop.id)
                    or type(stop.sequence) is not int or not previous < stop.sequence < 2**63):
                raise ValueError("invalid stop identity or sequence")
            previous = stop.sequence
            check_text(stop.name)
            lat, lon = stop.latitude, stop.longitude
            if (lat is not None or lon is not None) and not (
                type(lat) is float and type(lon) is float and 35.6 <= lat <= 36.5 and 128.8 <= lon <= 130
            ):
                raise ValueError("invalid coordinates")


def records(data):
    validate(data)
    routes = [(i, *r, len(data.stops[r.id])) for i, r in enumerate(data.routes)]
    stops = [(r.id, i, *s) for r in data.routes for i, s in enumerate(data.stops[r.id])]
    logical = [1, CITY, NAMESPACE, CITY_CODE, routes, stops]
    content = digest(json.dumps(logical, ensure_ascii=False, separators=(",", ":"),
                                allow_nan=False).encode())
    return content, routes, stops


def write_snapshot(folder: Path, data: Catalog, epoch: int):
    content, routes, stops = records(data)
    path = folder / ASSET
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA page_size=4096")
        db.execute("PRAGMA user_version=1")
        for sql in SCHEMA:
            db.execute(sql)
        db.execute("INSERT INTO metadata VALUES (?,?,?,?)", (CITY, NAMESPACE, content, CITY_CODE))
        db.executemany("INSERT INTO route VALUES (?,?,?,?,?,?,?,?,?,?,?)", routes)
        db.executemany("INSERT INTO occurrence VALUES (?,?,?,?,?,?,?,?)", stops)
    size = path.stat().st_size
    if not 1 <= size <= MAX_BYTES:
        raise ValueError("oversized snapshot")
    return dict(namespace=NAMESPACE, city_code=CITY_CODE, tag=tag(epoch), content_sha256=content,
                sha256=digest(path.read_bytes()), size_bytes=size, route_count=len(routes),
                occurrence_count=len(stops), verified_at=epoch, changed_at=epoch)


def read_snapshot(path: Path, entry):
    if path.stat().st_size != entry["size_bytes"] or digest(path.read_bytes()) != entry["sha256"]:
        raise ValueError("asset checksum mismatch")
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if (db.execute("PRAGMA user_version").fetchone() != (1,)
                or db.execute("SELECT sql FROM sqlite_master ORDER BY rowid").fetchall() != [(s,) for s in SCHEMA]
                or db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]):
            raise ValueError("bad schema or integrity")
        if db.execute("SELECT * FROM metadata").fetchall() != [
            (CITY, NAMESPACE, entry["content_sha256"], CITY_CODE)
        ]:
            raise ValueError("wrong metadata")
        routes, stops, counts = [], {}, {}
        for row in db.execute("SELECT * FROM route ORDER BY route_index"):
            if row[0] != len(routes) or row[1] in stops:
                raise ValueError("invalid route index")
            routes.append(Route(*row[1:-1]))
            stops[row[1]] = []
            counts[row[1]] = row[-1]
        for row in db.execute("SELECT * FROM occurrence ORDER BY route_id,position"):
            if row[0] not in stops or row[1] != len(stops[row[0]]):
                raise ValueError("invalid occurrence position")
            stops[row[0]].append(Stop(*row[2:]))
        if any(len(items) != counts[rid] for rid, items in stops.items()):
            raise ValueError("invalid route stop count")
    result = Catalog(routes, stops)
    content, route_rows, stop_rows = records(result)
    if (len(route_rows) != entry["route_count"] or len(stop_rows) != entry["occurrence_count"]
            or content != entry["content_sha256"]):
        raise ValueError("invalid logical hash or counts")
    return result


def compare(old: Catalog, new: Catalog):
    common = old.stops.keys() & new.stops.keys()
    if (len(common) < 0.8 * len(old.routes)
            or sum(map(len, new.stops.values())) < 0.8 * sum(map(len, old.stops.values()))
            or any(len(new.stops[k]) < 0.5 * len(old.stops[k]) for k in common)):
        raise ValueError("unexpected decline")
