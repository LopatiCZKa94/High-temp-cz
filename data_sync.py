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
    python data_sync.py --dataset metadata --dataset recent

``opendata.chmi.cz`` is an **nginx** autoindex tree -- no REST API, no query
parameters -- so the remote listing is obtained by parsing directory index
pages. nginx prints an exact byte count and a minute-resolution mtime per
entry; the byte count is used directly as an integrity check on every
download, while the mtime is recorded in a manifest at download time and
compared against the freshly listed one on the next run (a minute-resolution
timestamp does not survive a round-trip through the filesystem).

The whole ``TMA`` history is 555 files / 365 MB and is refreshed by CHMI only
about once a year, so the local copy is worth keeping; ``recent/`` is the part
that actually moves day to day.
"""

from __future__ import annotations

import argparse
import email.utils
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

log = logging.getLogger("data_sync")

BASE_URL = "https://opendata.chmi.cz/meteorology/climate/"
DATA_DIR = Path(__file__).resolve().parent / "data"
MANIFEST_NAME = ".sync_manifest.json"
USER_AGENT = "High-temp-cz data_sync (+https://github.com/LopatiCZKa94/High-temp-cz)"

DEFAULT_TIMEOUT = 60
DEFAULT_WORKERS = 4
DEFAULT_RETRIES = 3


class IndexParseError(RuntimeError):
    """An index page held links but none of them parsed as a listing row.

    Raised rather than returning an empty listing: "the directory is empty"
    and "the page layout changed" look identical from the outside, and only
    the first of those may be allowed to drive deletions.
    """


def _default_local_path(prefix: str, name: str, match: re.Match[str]) -> str:
    return f"{prefix}{name}"


def _recent_local_path(prefix: str, name: str, match: re.Match[str]) -> str:
    """Place a ``recent/`` station-month under ``<YYYY>-<MM>/``.

    DATA.md: the month in progress sits loose in ``daily/`` while completed
    months sit in a numbered subdirectory, and the year is recoverable only
    from the filename -- ``08/`` held ``202508`` on 2026-08-07. Keying the
    local copy on the filename's ``YYYYMM`` therefore keeps a file at the same
    local path when the server moves it from ``daily/`` into ``daily/MM/`` at
    the month rollover, instead of re-downloading all ~758 station-files and
    deleting the old ones.
    """
    month = match.group("month")
    return f"{month[:4]}-{month[4:]}/{name}"


@dataclass(frozen=True)
class Dataset:
    """One remote directory to mirror into one local subdirectory."""

    key: str
    name: str
    remote: str
    local: str
    pattern: re.Pattern[str]
    #: Which subdirectories to descend into, or None to stay in this directory.
    subdirs: re.Pattern[str] | None = None
    #: Maps a remote (prefix, filename) onto the path used below ``local``.
    localize: Callable[[str, str, re.Match[str]], str] = _default_local_path
    #: Whether local files the server no longer lists are deleted.
    prune: bool = True


# Match on the element suffix and never on the station block: DATA.md's
# headline warning is that there are two WIGOS ID families, and filtering on
# `0-20000-0-` throws away Praha-Klementinum (`0-203-0-11514`), the
# 1775-onwards series. The suffix does have to be exact, though -- T, TMI,
# TMInoc and TPM share the directory with TMA, and the case in `TMInoc` shows
# that the codes are case-sensitive.
DATASETS: tuple[Dataset, ...] = (
    Dataset(
        key="temperature",
        name="daily maximum temperature (TMA)",
        remote="historical_csv/data/daily/temperature/",
        local="historical_csv/daily_temperature",
        pattern=re.compile(r"^dly-.+-TMA\.csv$"),
    ),
    Dataset(
        key="metadata",
        name="station metadata",
        remote="historical_csv/metadata/",
        local="historical_csv/metadata",
        # meta1 stations, meta2 element inventory, meta3 FLAG, meta4 QUALITY.
        pattern=re.compile(r"^meta\d+\.csv$"),
    ),
    Dataset(
        key="recent",
        name="recent daily months",
        remote="recent/data/daily/",
        local="recent/daily",
        # DATA.md step 4: `^dly-.+-\d{6}\.json$`, and parse YYYYMM out of the
        # filename rather than trusting the directory name.
        pattern=re.compile(r"^dly-.+-(?P<month>\d{6})\.json$"),
        # Only the twelve calendar-month directories, nothing deeper.
        subdirs=re.compile(r"^\d{2}$"),
        localize=_recent_local_path,
        # `recent/` is a 13-month rolling window, so the oldest month drops off
        # the server every month. Those months are already covered by the
        # historical tree (which ends at the previous 31 December), but the
        # local copy is kept anyway -- deleting a month the moment it ages out
        # would make the mirror depend on CHMI's annual refresh landing on time.
        prune=False,
    ),
    Dataset(
        key="docs",
        name="documentation",
        remote="",
        local="docs",
        pattern=re.compile(r"^Klimatologicka_data_popis\.pdf$"),
    ),
)

# nginx autoindex rows, e.g.
#
#   <a href="dly-0-20000-0-11406-TMA.csv">dly-0-20000-0-11406-TMA.csv</a>   16-Feb-2026 17:36   2469749
#   <a href="11/">11/</a>                                                   05-Jan-2026 08:03         -
#
# Deliberately line-anchored and *not* re.DOTALL: a row never spans lines, so
# confining `.*?</a>` to one line stops the parent link or a truncated display
# text from swallowing the following row's date and size. Lines end in \r\n --
# hence `\s*$` rather than `$` -- which is DATA.md's first parser gotcha.
_ROW_RE = re.compile(
    r'<a\s+href="(?P<href>[^"]+)"[^>]*>.*?</a>'
    r"\s+(?P<date>\d{1,2}-[A-Za-z]{3}-\d{4}\s+\d{1,2}:\d{2})"
    r"\s+(?P<size>\d+|-)\s*$",
    re.MULTILINE,
)
_HREF_RE = re.compile(r'<a\s+href="([^"]+)"', re.IGNORECASE)

_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
_MONTH_NUM = {name.lower(): i for i, name in enumerate(_MONTHS, start=1)}
_INDEX_DATE_RE = re.compile(
    r"^(\d{1,2})-([A-Za-z]{3})-(\d{4})\s+(\d{1,2}):(\d{2})$"
)


def parse_index_date(value: str) -> datetime | None:
    """Parse ``16-Feb-2026 17:36`` into an aware UTC datetime.

    Hand-rolled rather than ``strptime("%d-%b-%Y %H:%M")`` on purpose: ``%b``
    is locale-dependent, and DATA.md records that the portal emits English
    month abbreviations regardless of the client's locale -- so under, say,
    ``LC_TIME=cs_CZ`` strptime would reject every timestamp on the server.
    nginx prints file mtimes in GMT.
    """
    match = _INDEX_DATE_RE.match(value.strip())
    if not match:
        return None
    day, month, year, hour, minute = match.groups()
    number = _MONTH_NUM.get(month.lower())
    if number is None:
        return None
    try:
        return datetime(
            int(year), number, int(day), int(hour), int(minute),
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None


def format_index_date(moment: datetime) -> str:
    """Render a datetime the way the index does, locale-independently."""
    moment = moment.astimezone(timezone.utc)
    return (
        f"{moment.day:02d}-{_MONTHS[moment.month - 1]}-{moment.year} "
        f"{moment.hour:02d}:{moment.minute:02d}"
    )


def parse_size(value: str) -> int | None:
    """Turn an index size column into a byte count.

    nginx prints exact byte counts for files and ``-`` for directories; unlike
    Apache's FancyIndexing it never abbreviates to ``1.2M``. That exactness is
    what lets the byte count double as a download integrity check.
    """
    value = value.strip()
    return int(value) if value.isdigit() else None


@dataclass(frozen=True)
class RemoteFile:
    """A file as advertised by the server."""

    rel_path: str
    url: str
    date: str
    size: str

    @property
    def size_bytes(self) -> int | None:
        return parse_size(self.size)

    @property
    def timestamp(self) -> float | None:
        """The listed date as an epoch value, or None if it does not parse."""
        moment = parse_index_date(self.date)
        return moment.timestamp() if moment else None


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

    Every entry on the portal carries both columns, so this is pure defence
    against a layout change. The values are rendered in the same shape the
    index uses so that manifest comparisons stay consistent either way.
    """
    with _request(url, method="HEAD", **kw) as resp:
        length = resp.headers.get("Content-Length", "")
        modified = resp.headers.get("Last-Modified", "")
    date = ""
    if modified:
        try:
            # RFC 7231 dates are English by definition; parsedate_to_datetime
            # honours that, where strptime("%a, %d %b %Y ...") would not.
            date = format_index_date(email.utils.parsedate_to_datetime(modified))
        except (TypeError, ValueError):
            date = modified
    return date, length.strip()


# --------------------------------------------------------------------------
# Remote listing
# --------------------------------------------------------------------------


def parse_index(html: str) -> list[tuple[str, str, str]]:
    """Parse an nginx autoindex page into ``(href, date, size)`` triples.

    Hrefs are returned exactly as the server wrote them; a trailing slash marks
    a subdirectory. The parent entry, sort links and anything pointing off this
    directory are dropped. Entries whose date/size columns did not parse come
    back with empty strings so the caller can fall back to a HEAD request.

    Raises :class:`IndexParseError` if the page offers links but none of them
    parse, which means the layout moved rather than the directory being empty.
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
    if out and not meta:
        raise IndexParseError(
            f"{len(out)} link(s) on the page, none of them a listing row"
        )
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
            # nginx truncates long display text with "..", so the name always
            # comes from the href -- and the href is percent-encoded.
            name = urllib.parse.unquote(href.rstrip("/"))
            if not name or "/" in name:
                continue
            if href.endswith("/"):
                # Only descend one level, into the month directories, and only
                # from the dataset root: `recent/data/daily/MM/` holds files.
                if dataset.subdirs and not prefix and dataset.subdirs.match(name):
                    pending.append(
                        (urllib.parse.urljoin(url, href), f"{prefix}{name}/")
                    )
                continue
            match = dataset.pattern.match(name)
            if not match:
                continue
            file_url = urllib.parse.urljoin(url, href)
            if not date or not size or size == "-":
                try:
                    date, size = _head_meta(file_url, **kw)
                except Exception as exc:
                    log.warning("cannot stat %s: %s", file_url, exc)
                    complete = False
                    continue
            rel = dataset.localize(prefix, name, match)
            previous = files.get(rel)
            if previous is not None:
                # Two remote paths mapped onto one local path. For `recent/`
                # this is the month rollover caught mid-flight, with the same
                # month both loose in daily/ and settled in daily/MM/; the
                # settled copy wins.
                if not prefix:
                    continue
                log.debug("%s: preferring %s over %s", rel, file_url, previous.url)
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


def is_current(remote: RemoteFile, local_size: int | None, entry: object) -> bool:
    """Decide whether the local copy already matches the server's copy.

    The listed byte count is exact, so it is compared against the file on disk
    directly -- that alone catches a truncated or edited local copy. The listed
    mtime is compared against the one recorded when the file was downloaded,
    which is what detects a re-publication of the same size. A file with no
    manifest entry (placed by hand, or left over from a lost manifest) is
    re-fetched once so that its provenance is known from then on.
    """
    if local_size is None or not isinstance(entry, dict):
        return False
    size = remote.size_bytes
    if size is not None and size != local_size:
        return False
    if entry.get("date") != remote.date:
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
        expected = remote.size_bytes
        if expected is not None and size != expected:
            # The index advertises exact byte counts, so a mismatch is either a
            # truncated transfer or a file republished since the listing. Both
            # want a retry on the next run rather than a bad file on disk.
            raise OSError(
                f"size mismatch: got {size} bytes, index advertised {expected}"
            )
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
                    log.info("downloaded %s (%s bytes)", key, size)
                    manifest[key] = {"date": remote.date, "bytes": size}
                    result.downloaded += 1

        if not dataset.prune:
            continue

        # An incomplete listing cannot tell a deleted file from an unreachable
        # directory, so nothing is removed for that dataset this run. An empty
        # one is the same hazard in its most destructive form: every one of
        # these directories is populated, so "no files" means the request or
        # the parse went wrong, not that CHMI withdrew the dataset.
        if not complete:
            log.warning(
                "%s: listing incomplete, skipping removal of local files",
                dataset.name,
            )
            result.failed += 1
            result.errors.append(f"{dataset.name}: incomplete listing")
            continue
        if local_files and not remote_files:
            log.warning(
                "%s: server listed no files but %d are held locally, "
                "skipping removal",
                dataset.name,
                len(local_files),
            )
            result.failed += 1
            result.errors.append(f"{dataset.name}: empty listing")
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
    parser.add_argument(
        "--dataset",
        action="append",
        choices=[d.key for d in DATASETS],
        help="sync only this dataset (repeatable); default is all of them. "
        "'temperature' alone is 555 files / 365 MB.",
    )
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

    chosen = set(args.dataset or [])
    datasets = tuple(d for d in DATASETS if not chosen or d.key in chosen)

    status = sync_data(
        args.data_dir,
        base_url=args.base_url,
        datasets=datasets,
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
