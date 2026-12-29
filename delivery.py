"""Collect a local candidate or publish it from the authorized Actions workflow."""

import argparse
import json
import os
import subprocess
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from catalog import ASSET, compare, manifest, read_manifest, read_snapshot, write_snapshot
from changes import route_changes
from tago import CatalogUnreachable, Client, ProviderError, collect

ROOT = Path(__file__).resolve().parent
REPO = "Junhyuk/pohang-bus-data"
NOTES = """포항시 노선과 경유 정류소를 정렬·정규화한 비공식 SQLite 자료입니다.
실시간 차량 및 도착 정보는 포함하지 않습니다.

원자료 제공 기관은 국토교통부입니다.
[공공데이터포털 국토교통부 (TAGO) 버스노선정보](https://www.data.go.kr/data/15098529/openapi.do)"""


def report(message):
    print(message, flush=True)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            print(message + "\n", file=stream)


def prepare(folder, key):
    if folder.exists():
        raise FileExistsError("choose a new candidate directory")
    with closing(Client(key)) as client:
        try:
            data = collect(client)
        finally:
            report(f"TAGO requests {client.requests}, retries {client.retries}")
    folder.parent.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(dir=folder.parent) as tmp:
        candidate = Path(tmp)
        entry = write_snapshot(candidate, data, int(time.time()))
        if key.encode() in (candidate / ASSET).read_bytes():
            raise ProviderError("UnexpectedResponse")
        (candidate / "latest.json").write_bytes(manifest(entry))
        if read_snapshot(candidate / ASSET, read_manifest(candidate / "latest.json")) != data:
            raise ValueError("snapshot round-trip mismatch")
        candidate.rename(folder)
    report(f"Verified {entry['route_count']} routes and {entry['occurrence_count']} stop occurrences")


def run(*args):
    return subprocess.run(args, cwd=ROOT, check=True, capture_output=True, timeout=180).stdout.strip()


def download(folder, entry):
    folder.mkdir()
    release_info = json.loads(run("gh", "release", "view", entry["tag"], "--repo", REPO,
                                  "--json", "tagName,isDraft,isPrerelease"))
    if release_info != {"tagName": entry["tag"], "isDraft": False, "isPrerelease": False}:
        raise ValueError("release is not public")
    run("gh", "release", "download", entry["tag"], "--repo", REPO,
        "--pattern", ASSET, "--dir", str(folder))
    return read_snapshot(folder / ASSET, entry)


def release(folder, entry, commit):
    try:
        run("gh", "release", "create", entry["tag"], str(folder / ASSET), "--repo", REPO,
            "--target", commit, "--title", entry["tag"], "--notes", NOTES)
    except subprocess.SubprocessError:
        # A previous attempt may have uploaded this exact version before a push failed.
        # Never replace the tag. The caller must verify a public release and its bytes.
        report("Creation did not complete. Checking for an existing identical release.")


def commit_pointer(path, entry, changes):
    report("Committing the validated manifest and route comparison")
    files = {
        path.name: manifest(entry),
        "route-changes.json": (json.dumps(changes, ensure_ascii=False, allow_nan=False,
                                         indent=2) + "\n").encode(),
    }
    with TemporaryDirectory(dir=path.parent) as tmp:
        for name, payload in files.items():
            (Path(tmp) / name).write_bytes(payload)
        for name in files:
            (Path(tmp) / name).replace(path.parent / name)
    run("git", "add", "--", *files)
    run("git", "-c", "user.name=github-actions[bot]", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "--only", "-m", "Verify Pohang catalog " + entry["tag"], "--", *files)
    run("gh", "auth", "setup-git", "--hostname", "github.com", "--force")
    run("git", "push", "origin", "HEAD:refs/heads/main")


def authorized(seed):
    if (os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("GITHUB_REPOSITORY") != REPO
            or not (ROOT / ".git").is_dir() or not os.getenv("GH_TOKEN")):
        return False
    event, ref = os.getenv("GITHUB_EVENT_NAME"), os.getenv("GITHUB_REF")
    if seed:
        return event == "push" and ref == "refs/heads/seed-pohang"
    return ref == "refs/heads/main" and (
        event == "schedule" or (event == "workflow_dispatch" and os.getenv("CATALOG_MODE") == "publish")
    )


def publish(folder, pointer, commit, *, seed=False):
    report("Validating the local manifest and asset")
    previous = read_manifest(pointer)
    if seed and previous is not None:
        report("Already published. Initial seed skipped.")
        return
    entry = read_manifest(folder / "latest.json")
    if (not entry or entry["verified_at"] != entry["changed_at"] or entry["verified_at"] > time.time() + 60
            or (previous and previous["verified_at"] >= entry["verified_at"])):
        raise ValueError("invalid or stale candidate")
    data = read_snapshot(folder / ASSET, entry)
    baseline = None
    with TemporaryDirectory() as tmp:
        if previous:
            report("Downloading and validating the previous release")
            baseline = download(Path(tmp) / "previous", previous)
            compare(baseline, data)
        unchanged = previous is not None and previous["content_sha256"] == entry["content_sha256"]
        if unchanged:
            if data != baseline:
                raise ValueError("inconsistent data")
            entry = dict(previous, verified_at=entry["verified_at"])
        else:
            report("Creating a versioned release")
            release(folder, entry, commit)
            report("Verifying the published asset by downloading it")
            if download(Path(tmp) / "released", entry) != data:
                raise ValueError("published asset mismatch")
    changes = route_changes(baseline, data, previous, entry)
    commit_pointer(pointer, entry, changes)
    report("Routes — " + ", ".join(f"{k} {v}" for k, v in changes["summary"].items()))
    report("Unchanged. Updated verified_at only in latest.json." if unchanged
           else f"Published and verified {entry['tag']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("collect", "publish", "seed"))
    parser.add_argument("folder", type=Path)
    parser.add_argument("--allow-runner-retry", action="store_true",
                        help="Hand off a first-page transport failure to the fallback Actions job")
    args = parser.parse_args()
    key = os.environ.pop("TAGO_SERVICE_KEY", "").strip()
    if args.action == "collect":
        try:
            prepare(args.folder, key)
        except CatalogUnreachable as exc:
            output = os.getenv("GITHUB_OUTPUT")
            if not args.allow_runner_retry or not output:
                raise
            report(f"TAGO first route page unreachable ({exc}). Retrying on a fresh runner.")
            with open(output, "a", encoding="utf-8") as stream:
                print("retry=true", file=stream)
        return
    seed = args.action == "seed"
    if not authorized(seed):
        raise PermissionError("publication disabled")
    report("Checking the current main commit")
    commit = run("git", "rev-parse", "HEAD")
    run("git", "fetch", "--no-tags", "origin", "refs/heads/main")
    if run("git", "rev-parse", "FETCH_HEAD") != commit:
        raise ValueError("main moved during collection")
    publish(args.folder, ROOT / "latest.json", commit.decode("ascii"), seed=seed)


if __name__ == "__main__":
    try:
        main()
    except ProviderError as exc:
        raise SystemExit(f"TAGO collection failed ({exc})") from None
    except Exception as exc:
        # Redact URLs, response bodies, subprocess output and all dynamic exception text.
        raise SystemExit("Catalog operation failed (" + type(exc).__name__ + ")") from None
