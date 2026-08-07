"""Synchronise the local ``data/`` tree with the CHMI open data server.

The file selection follows ``DATA.md``: the per-station daily maximum air
temperature (``TMA``) CSVs, the ``historical_csv`` metadata tables, the
``recent`` daily JSON months that close the gap to today, and the
documentation PDF. The ``now/`` (10-minute) tree is intentionally left out --
``DATA.md`` marks it as needed only for intraday work.

Usage as a library::

    from data_sync import sync_data
    status = sync_data()

Usage from the shell::

    python data_sync.py --dry-run

``opendata.chmi.cz`` is a plain Apache autoindex tree, so the remote listing
is obtained by parsing directory index pages. Those pages report a
minute-resolution timestamp and an abbreviated size ("1.2M"), neither of which
survives a round-trip through the filesystem. To compare reliably the server's
own (name, date, size) triple is recorded in a manifest at download time and
compared against the freshly listed triple on the next run; the local file is
checked against its recorded byte count so local damage is also caught.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable

log = logging.getLogger("data_sync")

BASE_URL = "https://opendata.chmi.cz/meteorology/climate/"
DATA_DIR = Path(__file__).resolve().parent / "data"
MANIFEST_NAME = ".sync_manifest.json"
USER_AGENT = "High-temp-cz data_sync (+https://github.com/LopatiCZKa94/High-temp-cz)"

DEFAULT_TIMEOUT = 60
DEFAULT_WORKERS = 4
DEFAULT_RETRIES = 3


@dataclass(frozen=True)
class Dataset:
    """One remote directory to mirror into one local subdirectory."""

    name: str
    remote: str
    local: str
    pattern: re.Pattern[str]
    recursive: bool = False


# Patterns are deliberately loose about the station block: DATA.md derives the
# naming from directory listings rather than from a published schema, and only
# the element suffix actually needs to be exact (T and TMI live in the same
# directory as TMA and must not be pulled).
DATASETS: tuple[Dataset, ...] = (
    Dataset(
        name="daily maximum temperature",
        remote="historical_csv/data/daily/temperature/",
        local="historical_csv/daily_temperature",
        pattern=re.compile(r"^dly-.+-TMA\.csv$", re.IGNORECASE),
    ),
    Dataset(
        name="station metadata",
        remote="historical_csv/metadata/",
        local="historical_csv/metadata",
        pattern=re.compile(r"^meta\d*\.csv$", re.IGNORECASE),
    ),
    Dataset(
        name="recent daily months",
        remote="recent/data/daily/",
        local="recent/daily",
        pattern=re.compile(r"^dly-.+\.json$", re.IGNORECASE),
        # DATA.md flags it as unverified whether these sit directly in daily/
        # or under 01/../12/ subdirectories, so walk the tree either way.
        recursive=True,
    ),
    Dataset(
        name="documentation",
        remote="",
        local="docs",
        pattern=re.compile(r"^Klimatologicka_data_popis\.pdf$", re.IGNORECASE),
    ),
)

# "11-Apr-2025 09:32" -- the timestamp format Apache's FancyIndexing emits.
_INDEX_DATE_FMT = "%d-%b-%Y %H:%M"
_DATE_RE = r"\d{1,2}-[A-Za-z]{3}-\d{4}\s+\d{1,2}:\d{2}(?::\d{2})?"

# Matches a listing row in both autoindex layouts: the <pre> based default and
# the <table> based one (IndexOptions HTMLTable).
_ROW_RE = re.compile(
    # The link text must not swallow a following </a>, or the sort links in the
    # header would absorb the first file row and shift every date/size by one.
    r'<a\s+href="(?P<href>[^"]+)"[^>]*>(?:(?!</?a\b).)*</a>'
    r"(?:\s*</td>\s*<td[^>]*>)?\s*"
    rf"(?P<date>{_DATE_RE})"
    r"(?:\s*</td>\s*<td[^>]*>)?\s*"
    r"(?P<size>[\d.]+\s*[KMGT]?|-)",
    re.IGNORECASE | re.DOTALL,
)
_HREF_RE = re.compile(r'<a\s+href="([^"]+)"', re.IGNORECASE)

_SIZE_RE = re.compile(r"^([\d.]+)\s*([KMGT]?)$", re.IGNORECASE)
_SIZE_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


@dataclass(frozen=True)
class RemoteFile:
    """A file as advertised by the server."""

    rel_path: str
    url: str
    date: str
    size: str

    @property
    def timestamp(self) -> float | None:
        """The listed date as an epoch value, or None if it does not parse."""
        try:
            return datetime.strptime(self.date, _INDEX_DATE_FMT).timestamp()
        except ValueError:
            return None


@dataclass
class SyncResult:
    """Outcome of one synchronisation run."""

    downloaded: int = 0
    removed: int = 0
    unchanged: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.failed and not (self.downloaded or self.removed or self.unchanged):
            return "error"
        if self.failed:
            return "partial"
        return "ok"

    def __str__(self) -> str:
        parts = [
            f"{self.downloaded} downloaded",
            f"{self.removed} removed",
            f"{self.unchanged} unchanged",
        ]
        if self.failed:
            parts.append(f"{self.failed} failed")
        return f"{self.status}: " + ", ".join(parts)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def _request(
    url: str,
    *,
    method: str = "GET",
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    delay: float = 0.0,
):
    """Open ``url``, retrying transient failures with exponential backoff."""
    last: Exception | None = None
    for attempt in range(retries):
        if delay:
            time.sleep(delay)
        req = urllib.request.Request(
            url, method=method, headers={"User-Agent": USER_AGENT}
        )
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            # A 4xx other than 429 will not get better by asking again.
            if exc.code != 429 and 400 <= exc.code < 500:
                raise
            last = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        if attempt < retries - 1:
            backoff = 2**attempt
            log.debug("retrying %s in %ss (%s)", url, backoff, last)
            time.sleep(backoff)
    assert last is not None
    raise last


def _head_meta(url: str, **kw) -> tuple[str, str]:
    """Fetch date and size for a file whose index row could not be parsed.

    The values are rendered in the same shape the index uses so that manifest
    comparisons stay consistent no matter which path produced them.
    """
    with _request(url, method="HEAD", **kw) as resp:
        length = resp.headers.get("Content-Length", "")
        modified = resp.headers.get("Last-Modified", "")
    date = ""
    if modified:
        try:
            date = datetime.strptime(
                modified, "%a, %d %b %Y %H:%M:%S %Z"
            ).strftime(_INDEX_DATE_FMT)
        except ValueError:
            date = modified
    return date, length


# --------------------------------------------------------------------------
# Remote listing
# --------------------------------------------------------------------------


def parse_index(html: str) -> list[tuple[str, str, str]]:
    """Parse an Apache autoindex page into ``(href, date, size)`` triples.

    Hrefs are returned exactly as the server wrote them; a trailing slash marks
    a subdirectory. Sort links, the parent link and anything pointing off this
    directory are dropped. Entries whose date/size columns did not parse come
    back with empty strings so the caller can fall back to a HEAD request.
    """
    meta = {
        m.group("href"): (m.group("date").strip(), m.group("size").strip())
        for m in _ROW_RE.finditer(html)
    }
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for href in _HREF_RE.findall(html):
        if href in seen:
            continue
        seen.add(href)
        # Sort links (?C=N;O=D), the parent entry, absolute and off-site links.
        if (
            "?" in href
            or href.startswith(("/", "#", "http://", "https://", "mailto:"))
            or href in ("../", "..")
        ):
            continue
        date, size = meta.get(href, ("", ""))
        out.append((href, date, size))
    return out


def _list_dir(url: str, **kw) -> list[tuple[str, str, str]]:
    with _request(url, **kw) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        html = resp.read().decode(charset, "replace")
    return parse_index(html)


def list_remote(
    dataset: Dataset, base_url: str, **kw
) -> tuple[dict[str, RemoteFile], bool]:
    """List every file of ``dataset`` on the server.

    Returns the files keyed by path relative to the dataset's local directory,
    and a flag saying whether the listing completed. An incomplete listing must
    never drive deletions -- otherwise a transient server error would wipe the
    local mirror.
    """
    root = urllib.parse.urljoin(base_url, dataset.remote)
    files: dict[str, RemoteFile] = {}
    complete = True
    pending: list[tuple[str, str]] = [(root, "")]
    visited: set[str] = set()

    while pending:
        url, prefix = pending.pop()
        if url in visited:
            continue
        visited.add(url)
        try:
            entries = _list_dir(url, **kw)
        except Exception as exc:
            log.warning("cannot list %s: %s", url, exc)
            complete = False
            continue

        for href, date, size in entries:
            name = urllib.parse.unquote(href.rstrip("/"))
            if not name or "/" in name:
                continue
            if href.endswith("/"):
                if dataset.recursive:
                    pending.append(
                        (urllib.parse.urljoin(url, href), f"{prefix}{name}/")
                    )
                continue
            if not dataset.pattern.match(name):
                continue
            file_url = urllib.parse.urljoin(url, href)
            if not date or not size or size == "-":
                try:
                    date, size = _head_meta(file_url, **kw)
                except Exception as exc:
                    log.warning("cannot stat %s: %s", file_url, exc)
                    complete = False
                    continue
            rel = f"{prefix}{name}"
            files[rel] = RemoteFile(rel_path=rel, url=file_url, date=date, size=size)

    log.info(
        "%s: %d file(s) listed%s",
        dataset.name,
        len(files),
        "" if complete else " (listing incomplete)",
    )
    return files, complete


# --------------------------------------------------------------------------
# Local inventory
# --------------------------------------------------------------------------


def list_local(directory: Path) -> dict[str, int]:
    """Map every file under ``directory`` to its size, keyed by relative path."""
    if not directory.is_dir():
        return {}
    out: dict[str, int] = {}
    for path in directory.rglob("*"):
        if path.is_file():
            out[path.relative_to(directory).as_posix()] = path.stat().st_size
    return out


def _load_manifest(path: Path) -> dict[str, dict[str, object]]:
    try:
        with path.open(encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    files = data.get("files")
    return files if isinstance(files, dict) else {}


def _save_manifest(path: Path, files: dict[str, dict[str, object]]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    payload = {"version": 1, "files": dict(sorted(files.items()))}
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def parse_size(value: str) -> tuple[int, bool] | None:
    """Turn an autoindex size into ``(bytes, exact)``.

    Apache prints byte counts below 1K verbatim and abbreviates everything
    above, so "12345" is exact while "1.2M" is only accurate to the rounding.
    """
    match = _SIZE_RE.match(value.strip())
    if not match:
        return None
    number, unit = match.groups()
    try:
        scale = _SIZE_UNITS[unit.upper()]
        return int(float(number) * scale), scale == 1 and "." not in number
    except (KeyError, ValueError):
        return None


def is_current(remote: RemoteFile, local_size: int | None, entry: object) -> bool:
    """Decide whether the local copy already matches the server's copy.

    The server's advertised date and size are compared against the values
    recorded when the file was downloaded, and the local byte count against the
    count recorded at the same moment. A file with no manifest entry (placed by
    hand, or left over from a lost manifest) is re-fetched once so that its
    provenance is known from then on.
    """
    if local_size is None or not isinstance(entry, dict):
        return False
    if entry.get("date") != remote.date or entry.get("size") != remote.size:
        return False
    return entry.get("bytes") == local_size


# --------------------------------------------------------------------------
# Transfer
# --------------------------------------------------------------------------


def _download(remote: RemoteFile, dest: Path, **kw) -> int:
    """Fetch one file, writing through a temporary so a crash leaves no stub."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    try:
        with _request(remote.url, **kw) as resp, tmp.open("wb") as fh:
            shutil.copyfileobj(resp, fh)
        size = tmp.stat().st_size
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    stamp = remote.timestamp
    if stamp is not None:
        os.utime(dest, (stamp, stamp))
    return size


def _prune_empty_dirs(root: Path) -> None:
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()


# --------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------


def sync(
    data_dir: Path | str = DATA_DIR,
    *,
    base_url: str = BASE_URL,
    datasets: Iterable[Dataset] = DATASETS,
    workers: int = DEFAULT_WORKERS,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    delay: float = 0.0,
    dry_run: bool = False,
) -> SyncResult:
    """Bring ``data_dir`` in line with the server and report what changed."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = data_dir / MANIFEST_NAME
    manifest = _load_manifest(manifest_path)
    result = SyncResult()
    net = {"timeout": timeout, "retries": retries, "delay": delay}

    for dataset in datasets:
        target = data_dir / dataset.local
        try:
            remote_files, complete = list_remote(dataset, base_url, **net)
        except Exception as exc:
            log.error("%s: listing failed: %s", dataset.name, exc)
            result.failed += 1
            result.errors.append(f"{dataset.name}: {exc}")
            continue

        local_files = list_local(target)

        # Split the remote set into "already have it" and "need it".
        stale: list[RemoteFile] = []
        for rel, remote in sorted(remote_files.items()):
            key = f"{dataset.local}/{rel}"
            if is_current(remote, local_files.get(rel), manifest.get(key)):
                result.unchanged += 1
            else:
                stale.append(remote)

        if dry_run:
            for remote in stale:
                log.info("would download %s/%s", dataset.local, remote.rel_path)
            result.downloaded += len(stale)
        elif stale:
            def fetch(remote: RemoteFile) -> tuple[RemoteFile, int | None, str]:
                try:
                    return remote, _download(remote, target / remote.rel_path, **net), ""
                except Exception as exc:
                    return remote, None, str(exc)

            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                for remote, size, error in pool.map(fetch, stale):
                    key = f"{dataset.local}/{remote.rel_path}"
                    if size is None:
                        log.warning("failed to download %s: %s", key, error)
                        result.failed += 1
                        result.errors.append(f"{key}: {error}")
                        manifest.pop(key, None)
                        continue
                    log.info("downloaded %s (%s)", key, remote.size)
                    manifest[key] = {
                        "date": remote.date,
                        "size": remote.size,
                        "bytes": size,
                    }
                    result.downloaded += 1

        # An incomplete listing cannot tell a deleted file from an unreachable
        # directory, so nothing is removed for that dataset this run.
        if not complete:
            log.warning(
                "%s: listing incomplete, skipping removal of local files",
                dataset.name,
            )
            result.failed += 1
            result.errors.append(f"{dataset.name}: incomplete listing")
            continue

        for rel in sorted(set(local_files) - set(remote_files)):
            key = f"{dataset.local}/{rel}"
            if dry_run:
                log.info("would remove %s", key)
            else:
                try:
                    (target / rel).unlink()
                except OSError as exc:
                    log.warning("failed to remove %s: %s", key, exc)
                    result.failed += 1
                    result.errors.append(f"{key}: {exc}")
                    continue
                log.info("removed %s", key)
                manifest.pop(key, None)
            result.removed += 1

        if not dry_run and target.is_dir():
            _prune_empty_dirs(target)

    if not dry_run:
        _save_manifest(manifest_path, manifest)

    return result


def sync_data(data_dir: Path | str = DATA_DIR, **kwargs) -> str:
    """Synchronise ``data_dir`` and return a one-line status string.

    The string reads ``"<status>: <n> downloaded, <n> removed, <n> unchanged"``
    where status is ``ok``, ``partial`` (some files could not be transferred) or
    ``error`` (nothing succeeded). Use :func:`sync` for the counts as data.
    """
    return str(sync(data_dir, **kwargs))


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--base-url", default=BASE_URL)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES)
    parser.add_argument(
        "--delay",
        type=float,
        default=0.0,
        help="seconds to wait before each request (be polite: hundreds of files)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would change without touching anything",
    )
    parser.add_argument("-q", "--quiet", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    status = sync_data(
        args.data_dir,
        base_url=args.base_url,
        workers=args.workers,
        timeout=args.timeout,
        retries=args.retries,
        delay=args.delay,
        dry_run=args.dry_run,
    )
    print(status)
    return 0 if status.startswith("ok") else 1


if __name__ == "__main__":
    sys.exit(_main())
