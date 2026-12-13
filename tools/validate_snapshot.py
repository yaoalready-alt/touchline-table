"""Public table snapshot: schema, encoding and validation (TL-P6C-011).

Standard library only. Touchline imports this module to build and check what it sends, and the
Pages repository template ships the same file as `tools/validate_snapshot.py`, which the publish
workflow runs before packaging. The workflow treats the snapshot strictly as data: it decodes
it, checks every field against this allowlist and writes a re-serialized copy, so nothing that
is not in the schema can reach the public site.

Usage in the workflow. Every value arrives through the environment, never the command line:

    python3 tools/validate_snapshot.py --out _site                      (build job)
    python3 tools/validate_snapshot.py --deploy-check release/artifact.tar   (deploy job)

    MODE       publish (default) or bootstrap
    SNAPSHOT   the dispatched snapshot (publish mode)
    PAGES_URL  the site's base URL; the live `version.json` is read from it
    GITHUB_API_URL, GITHUB_REPOSITORY, GITHUB_TOKEN   (bootstrap mode: deployment history)

Version guard (TL-P6C-011 fix). A normal publication, Unpublish included, needs a successful
read of a valid live `version.json`, and its version must be strictly higher. Any failure (a
timeout, a network error, a non-200 answer, 404 included, malformed JSON or an invalid marker)
stops the run before anything is written, so no artifact is built and the deployed site stays
as it is. There is no implicit fallback to "nothing is live".

The first deployment is an explicit operator action: MODE=bootstrap. It deploys version 0, an
"unavailable" page with no standings. It runs only on a fresh site: the live `version.json` must
answer exactly 404, and the repository must have no successful github-pages deployment. A rerun
or retry of bootstrap on an initialized site, Unpublish included, is refused, so the guard can
never be reset.

Deploy job (TL-P6C-011, deploy-only reruns). GitHub can rerun the deploy job alone and reuse the
build's artifact. So the deploy job downloads the exact `github-pages` artifact it is about to
deploy, reads that artifact's own version, and checks it again against a fresh live read before
`deploy-pages` runs (`--deploy-check`). A bootstrap artifact (version 0) re-checks that the site is
still fresh; there only a *successful* deployment blocks, because the deploy job's own
`github-pages` deployment is already in progress while the check runs.
"""

import argparse
import base64
import binascii
import gzip
import io
import json
import math
import os
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from datetime import UTC, datetime

SCHEMA = 1
# GitHub limits the inputs of one workflow_dispatch event to 65,535 characters in total. The
# snapshot is the only input; the rest of the budget covers its name and JSON quoting.
DISPATCH_INPUT_LIMIT = 65_535
SNAPSHOT_BUDGET = 65_000
MAX_DECODED_BYTES = 4 * 1024 * 1024
MAX_TOURNAMENTS = 50
MAX_ROWS = 20_000
MAX_TEXT = 120
STATUSES = ("published", "unavailable")
TOURNAMENT_STATUSES = ("active", "paused")
TOP_FIELDS = ("schema", "version", "generated_at", "status", "channel", "career", "tournaments")
TOURNAMENT_FIELDS = ("id", "name", "edition", "status", "updated_at", "rows")
ALL_TIME_FIELDS = ("updated_at", "rows")
ROW_FIELDS = ("rank", "viewer", "points")


class SnapshotError(ValueError):
    """The snapshot is not a valid public table snapshot. The message is a stable code."""


def encode(snapshot):
    """Compact JSON, gzip (fixed mtime) and base64: the one workflow input."""
    raw = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return base64.b64encode(gzip.compress(raw.encode("utf-8"), mtime=0)).decode("ascii")


def decode(text):
    if not isinstance(text, str) or not text or len(text) > DISPATCH_INPUT_LIMIT:
        raise SnapshotError("snapshot_size")
    try:
        packed = base64.b64decode(text.encode("ascii"), validate=True)
        with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
            raw = stream.read(MAX_DECODED_BYTES + 1)
    except (binascii.Error, OSError, EOFError, UnicodeEncodeError):
        raise SnapshotError("snapshot_encoding") from None
    if len(raw) > MAX_DECODED_BYTES:
        raise SnapshotError("snapshot_size")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SnapshotError("snapshot_json") from None


def _text(value, *, optional=False, limit=MAX_TEXT):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise SnapshotError("snapshot_text")
    if any(ord(char) < 32 or 0x7F <= ord(char) < 0xA0 for char in value):
        raise SnapshotError("snapshot_text")
    return value


def _integer(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise SnapshotError("snapshot_number")
    return value


def _exact(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise SnapshotError("snapshot_fields")
    return value


def _rows(rows):
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise SnapshotError("snapshot_rows")
    clean, previous = [], 0
    for row in rows:
        row = _exact(row, ROW_FIELDS)
        rank = _integer(row["rank"], 1, MAX_ROWS)
        if rank < previous:
            raise SnapshotError("snapshot_order")
        previous = rank
        points = row["points"]
        if type(points) not in (int, float) or not math.isfinite(points):
            raise SnapshotError("snapshot_number")
        clean.append({"rank": rank, "viewer": _text(row["viewer"]), "points": points})
    return clean


def validate(snapshot):
    """Return a clean copy containing only allowlisted fields, or raise SnapshotError."""
    has_all_time = isinstance(snapshot, dict) and "all_time" in snapshot
    data = _exact(snapshot, (*TOP_FIELDS, "all_time") if has_all_time else TOP_FIELDS)
    if data["schema"] != SCHEMA or type(data["schema"]) is not int:
        raise SnapshotError("snapshot_schema")
    if data["status"] not in STATUSES:
        raise SnapshotError("snapshot_status")
    clean = {
        "schema": SCHEMA,
        "version": _integer(data["version"], 1, 2**53),
        "generated_at": _text(data["generated_at"], limit=40),
        "status": data["status"],
        "channel": _text(data["channel"], limit=25),
        "career": _text(data["career"], optional=True),
        "tournaments": [],
    }
    tournaments = data["tournaments"]
    if not isinstance(tournaments, list) or len(tournaments) > MAX_TOURNAMENTS:
        raise SnapshotError("snapshot_tournaments")
    if clean["status"] == "unavailable" and (
        tournaments or clean["career"] is not None or has_all_time
    ):
        raise SnapshotError("snapshot_unavailable_has_data")
    seen = set()
    rows_total = 0
    for item in tournaments:
        item = _exact(item, TOURNAMENT_FIELDS)
        identifier = _text(item["id"], limit=80)
        if identifier in seen or not all(c.isalnum() or c in "-_." for c in identifier):
            raise SnapshotError("snapshot_tournament_id")
        seen.add(identifier)
        if item["status"] not in TOURNAMENT_STATUSES:
            raise SnapshotError("snapshot_status")
        rows = _rows(item["rows"])
        rows_total += len(rows)
        if rows_total > MAX_ROWS:
            raise SnapshotError("snapshot_rows")
        clean["tournaments"].append(
            {
                "id": identifier,
                "name": _text(item["name"]),
                "edition": _integer(item["edition"], 1, 10_000),
                "status": item["status"],
                "updated_at": _text(item["updated_at"], optional=True, limit=40),
                "rows": rows,
            }
        )
    if has_all_time:
        all_time = _exact(data["all_time"], ALL_TIME_FIELDS)
        clean["all_time"] = {
            "updated_at": _text(all_time["updated_at"], optional=True, limit=40),
            "rows": _rows(all_time["rows"]),
        }
    return clean


MARKER_FIELDS = ("version", "status")
BOOTSTRAP_VERSION = 0
LIVE_TIMEOUT = 20.0


class LiveReadError(Exception):
    """The live version could not be established. The message says what to do."""


def marker(value):
    """A valid live `version.json` marker's version, or raise SnapshotError."""
    if not isinstance(value, dict) or set(value) != set(MARKER_FIELDS):
        raise SnapshotError("live_marker_invalid")
    version = value["version"]
    if type(version) is not int or not 0 <= version <= 2**53 or value["status"] not in STATUSES:
        raise SnapshotError("live_marker_invalid")
    return version


def _get(url, *, timeout, headers=None):
    """(status, body bytes) for a GET; raises LiveReadError on timeouts and network errors."""
    if not url.startswith(("https://", "http://")):
        raise LiveReadError(f"unsupported URL {url!r}")
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(64 * 1024)
    except urllib.error.HTTPError as error:
        return error.code, b""
    except (TimeoutError, urllib.error.URLError, OSError) as error:
        raise LiveReadError(f"could not read the live version ({type(error).__name__})") from None


def live_url(pages_url, nonce):
    if not pages_url:
        raise LiveReadError("PAGES_URL is empty: is Pages enabled with source GitHub Actions?")
    return f"{pages_url.rstrip('/')}/version.json?ts={nonce}"


def read_live(pages_url, *, timeout=LIVE_TIMEOUT, nonce=None):
    """The live version for a normal publication. Never guesses: any doubt is an error."""
    status, body = _get(live_url(pages_url, nonce or os.getpid()), timeout=timeout)
    if status == 404:
        raise LiveReadError(
            "version.json is missing (404). A first deployment needs the explicit bootstrap "
            "run (mode: bootstrap); a published site with a missing marker needs checking."
        )
    if status != 200:
        raise LiveReadError(f"the live version.json answered HTTP {status}; try again later")
    try:
        return marker(json.loads(body.decode("utf-8")))
    except (UnicodeDecodeError, ValueError, SnapshotError):
        raise LiveReadError("the live version.json is malformed or invalid") from None


def site_is_fresh(
    pages_url,
    api_url,
    repository,
    token,
    *,
    timeout=LIVE_TIMEOUT,
    blocking=("success", "in_progress", "queued", "pending"),
):
    """True only when the site certainly was never deployed; otherwise raise LiveReadError."""
    status, _ = _get(live_url(pages_url, os.getpid()), timeout=timeout)
    if status == 200:
        raise LiveReadError("the site is already initialized; bootstrap is refused")
    if status != 404:
        raise LiveReadError(f"version.json answered HTTP {status}; bootstrap needs a clear 404")
    if not (api_url and repository and token):
        raise LiveReadError("the GitHub API context is missing; bootstrap is refused")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    base = f"{api_url.rstrip('/')}/repos/{repository}/deployments"
    status, body = _get(
        f"{base}?environment=github-pages&per_page=100", timeout=timeout, headers=headers
    )
    if status != 200:
        raise LiveReadError(f"the deployment history answered HTTP {status}; bootstrap refused")
    try:
        deployments = json.loads(body.decode("utf-8"))
        identifiers = [int(item["id"]) for item in deployments]
    except (UnicodeDecodeError, ValueError, TypeError, KeyError):
        raise LiveReadError("the deployment history is unreadable; bootstrap refused") from None
    if len(identifiers) >= 100:
        raise LiveReadError("the site has a deployment history; bootstrap is refused")
    for identifier in identifiers:
        status, body = _get(f"{base}/{identifier}/statuses", timeout=timeout, headers=headers)
        if status != 200:
            raise LiveReadError(f"a deployment status answered HTTP {status}; bootstrap refused")
        try:
            states = {item["state"] for item in json.loads(body.decode("utf-8"))}
        except (UnicodeDecodeError, ValueError, TypeError, KeyError):
            raise LiveReadError("a deployment status is unreadable; bootstrap refused") from None
        if states & set(blocking):
            raise LiveReadError("the site has already been deployed; bootstrap is refused")
    return True


def _write_site(out, standings, version, status):
    """Write both files at once, only after every check passed."""
    parent = os.path.dirname(os.path.abspath(out)) or "."
    staging = tempfile.mkdtemp(prefix=".site-", dir=parent)
    body = json.dumps(standings, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(staging, "standings.json"), "w", encoding="utf-8") as handle:
        handle.write(body)
    with open(os.path.join(staging, "version.json"), "w", encoding="utf-8") as handle:
        json.dump({"version": version, "status": status}, handle)
    if os.path.isdir(out):
        for name in ("standings.json", "version.json"):
            os.replace(os.path.join(staging, name), os.path.join(out, name))
        os.rmdir(staging)
    else:
        os.replace(staging, out)


def _refuse(title, message):
    print(f"::error title={title}::{message}")
    return 1


def _artifact_files(path):
    """`version.json` and `standings.json` read from a Pages artifact tar (no extraction)."""
    found = {}
    try:
        with tarfile.open(path) as archive:
            for member in archive.getmembers():
                name = member.name.removeprefix("./")
                if name in {"version.json", "standings.json"} and member.isfile():
                    if member.size > MAX_DECODED_BYTES:
                        raise SnapshotError("artifact_too_large")
                    found[name] = json.loads(archive.extractfile(member).read().decode("utf-8"))
    except (OSError, tarfile.TarError, UnicodeDecodeError, ValueError) as error:
        raise SnapshotError(f"artifact_unreadable ({type(error).__name__})") from None
    if set(found) != {"version.json", "standings.json"}:
        raise SnapshotError("artifact_incomplete")
    return found["version.json"], found["standings.json"]


def artifact_version(path):
    """The version of the exact artifact about to be deployed, checked for consistency."""
    marker_data, standings = _artifact_files(path)
    version = marker(marker_data)
    if version == BOOTSTRAP_VERSION:
        _exact(standings, TOP_FIELDS)
        if (
            marker_data["status"] != "unavailable"
            or standings.get("schema") != SCHEMA
            or standings.get("version") != BOOTSTRAP_VERSION
            or standings.get("status") != "unavailable"
            or standings.get("tournaments") != []
            or standings.get("career") is not None
            or standings.get("channel") is not None
        ):
            raise SnapshotError("artifact_inconsistent")
        return version
    clean = validate(standings)
    if clean["version"] != version or clean["status"] != marker_data["status"]:
        raise SnapshotError("artifact_inconsistent")
    return version


def deploy_check(path, env, timeout):
    """Run in the deploy job, before deploy-pages, on every attempt (deploy-only reruns too).

    A fresh live read decides; nothing from the build job or an earlier attempt is reused.
    """
    try:
        version = artifact_version(path)
    except SnapshotError as error:
        return _refuse("Artifact rejected", f"{error}. Nothing was deployed.")
    pages_url = env.get("PAGES_URL", "")
    if version == BOOTSTRAP_VERSION:
        try:
            site_is_fresh(
                pages_url,
                env.get("GITHUB_API_URL", ""),
                env.get("GITHUB_REPOSITORY", ""),
                env.get("GITHUB_TOKEN", ""),
                timeout=timeout,
                blocking=("success",),
            )
        except LiveReadError as error:
            return _refuse("Bootstrap deployment refused", f"{error}. Nothing was deployed.")
        print("Deploy check: bootstrap artifact on a fresh site.")
        return 0
    try:
        current = read_live(pages_url, timeout=timeout)
    except LiveReadError as error:
        return _refuse("Live version unavailable", f"{error}. Nothing was deployed.")
    if version <= current:
        return _refuse(
            "Stale artifact",
            f"artifact version {version} is not newer than live {current}. Nothing was deployed.",
        )
    print(f"Deploy check: artifact version {version} over live {current}.")
    return 0


def main(argv=None, environ=None):
    parser = argparse.ArgumentParser(description="Validate and write a public table snapshot.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--out", help="site directory to write standings.json to (build job)")
    target.add_argument(
        "--deploy-check", metavar="ARTIFACT_TAR", help="the Pages artifact about to be deployed"
    )
    args = parser.parse_args(argv)
    env = os.environ if environ is None else environ
    timeout = float(env.get("LIVE_TIMEOUT", LIVE_TIMEOUT))
    if args.deploy_check:
        return deploy_check(args.deploy_check, env, timeout)
    mode = env.get("MODE", "publish") or "publish"
    pages_url = env.get("PAGES_URL", "")
    if mode == "bootstrap":
        try:
            site_is_fresh(
                pages_url,
                env.get("GITHUB_API_URL", ""),
                env.get("GITHUB_REPOSITORY", ""),
                env.get("GITHUB_TOKEN", ""),
                timeout=timeout,
            )
        except LiveReadError as error:
            return _refuse("Bootstrap refused", str(error))
        standings = {
            "schema": SCHEMA,
            "version": BOOTSTRAP_VERSION,
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "status": "unavailable",
            "channel": None,
            "career": None,
            "tournaments": [],
        }
        _write_site(args.out, standings, BOOTSTRAP_VERSION, "unavailable")
        print("Bootstrap: version 0, no standings. Publish from Touchline next.")
        return 0
    if mode != "publish":
        return _refuse("Unknown mode", f"mode must be publish or bootstrap, not {mode!r}")
    try:
        snapshot = validate(decode(env.get("SNAPSHOT", "")))
    except SnapshotError as error:
        return _refuse("Snapshot rejected", str(error))
    try:
        current = read_live(pages_url, timeout=timeout)
    except LiveReadError as error:
        return _refuse("Live version unavailable", f"{error}. Nothing was deployed.")
    if snapshot["version"] <= current:
        # Serialization guard: an older or repeated run never replaces the live table.
        return _refuse(
            "Stale snapshot",
            f"version {snapshot['version']} is not newer than live {current}. Nothing was deployed.",
        )
    _write_site(args.out, snapshot, snapshot["version"], snapshot["status"])
    print(
        f"Snapshot version {snapshot['version']} ({snapshot['status']}) over live {current}: "
        f"{len(snapshot['tournaments'])} tournament(s)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
