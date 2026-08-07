"""Offline tests for :mod:`data_sync`.

Nothing here touches ``opendata.chmi.cz``. The index-parsing tests run against
the captured pages in ``fixtures/index/``, and the end-to-end tests run against
an in-process HTTP server that reproduces the nginx autoindex layout those
fixtures document -- exact byte counts, ``\\r\\n`` line endings, the parent
entry, and long display names truncated with ``..``.

Run with::

    python -m unittest discover -v
"""

from __future__ import annotations

import http.server
import json
import locale
import re
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

import data_sync
from data_sync import Dataset, IndexParseError, RemoteFile

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# One of the real recent/ files, used wherever a test needs plausible bytes.
SAMPLE_JSON = FIXTURES / "recent" / "dly-0-20000-0-11406-202608.sample.json"


# --------------------------------------------------------------------------
# A stand-in for the portal
# --------------------------------------------------------------------------

_NGINX_PAGE = (
    "<html>\r\n"
    "<head><title>Index of {path}</title></head>\r\n"
    "<body>\r\n"
    '<h1>Index of {path}</h1><hr><pre><a href="../">../</a>\r\n'
    "{rows}"
    "</pre><hr></body>\r\n"
    "</html>\r\n"
)


def render_index(path: str, entries: list[tuple[str, str, str]]) -> str:
    """Render an nginx autoindex page for ``entries`` of ``(href, date, size)``."""
    rows = []
    for href, date, size in entries:
        # nginx truncates the *display* text at 50 characters and pads the
        # column; the href stays complete. DATA.md leans on that distinction.
        shown = href if len(href) <= 50 else href[:47] + ".."
        rows.append(
            f'<a href="{href}">{shown}</a>{" " * max(1, 51 - len(shown))}'
            f"{date}{size:>20}\r\n"
        )
    return _NGINX_PAGE.format(path=path, rows="".join(rows))


class _Handler(http.server.BaseHTTPRequestHandler):
    root: Path

    def log_message(self, *args):  # keep the test output clean
        pass

    def _resolve(self) -> Path | None:
        rel = self.path.split("?", 1)[0].lstrip("/")
        target = (self.root / rel).resolve()
        if not str(target).startswith(str(self.root.resolve())):
            return None
        return target

    def _payload(self) -> tuple[int, bytes, str] | tuple[int, None, None]:
        target = self._resolve()
        if target is None or not target.exists():
            return 404, None, None
        if target.is_dir():
            entries = []
            for child in sorted(target.iterdir()):
                stat = child.stat()
                date = data_sync.format_index_date(
                    datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                )
                if child.is_dir():
                    entries.append((child.name + "/", date, "-"))
                else:
                    entries.append((child.name, date, str(stat.st_size)))
            body = render_index(self.path, entries).encode()
            return 200, body, "text/html"
        return 200, target.read_bytes(), "application/octet-stream"

    def do_GET(self):
        code, body, ctype = self._payload()
        if body is None:
            self.send_error(code)
            return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        code, body, ctype = self._payload()
        if body is None:
            self.send_error(code)
            return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()


class PortalTestCase(unittest.TestCase):
    """Base class giving each test a served tree and a local mirror."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.remote_root = self.tmp / "remote"
        self.data_dir = self.tmp / "data"
        self.remote_root.mkdir()

        handler = type("Handler", (_Handler,), {"root": self.remote_root})
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base_url = "http://127.0.0.1:%d/" % self.server.server_address[1]

    def publish(self, rel: str, data: bytes | str = b"x") -> Path:
        path = self.remote_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    def sync(self, datasets, **kw):
        return data_sync.sync(
            self.data_dir,
            base_url=self.base_url,
            datasets=datasets,
            retries=1,
            **kw,
        )

    def mirror(self, dataset: Dataset) -> set[str]:
        return set(data_sync.list_local(self.data_dir / dataset.local))


# --------------------------------------------------------------------------
# Index parsing, against the captured pages
# --------------------------------------------------------------------------


class TestParseIndex(unittest.TestCase):
    def parse(self, name: str) -> dict[str, tuple[str, str]]:
        html = (FIXTURES / "index" / name).read_text(encoding="utf-8")
        return {href: (date, size) for href, date, size in data_sync.parse_index(html)}

    def test_temperature_index(self):
        entries = self.parse("daily_temperature_index.html")
        self.assertEqual(
            entries["dly-0-20000-0-11406-TMA.csv"], ("16-Feb-2026 17:36", "2469749")
        )
        # The other WIGOS family parses identically -- DATA.md's headline trap.
        self.assertIn("dly-0-203-0-42109026001-TMA.csv", entries)
        # The parent entry is never a candidate for download or deletion.
        self.assertNotIn("../", entries)
        # Every row carried both columns, so no HEAD fallback is ever needed.
        self.assertTrue(all(date and size for date, size in entries.values()))

    def test_recent_index_has_both_layouts(self):
        entries = self.parse("recent_daily_index.html")
        # Twelve month directories...
        dirs = {h for h in entries if h.endswith("/")}
        self.assertEqual(dirs, {f"{m:02d}/" for m in range(1, 13)})
        self.assertTrue(all(entries[d][1] == "-" for d in dirs))
        # ...and the month in progress sitting loose beside them.
        self.assertEqual(
            entries["dly-0-20000-0-04030-202608.json"], ("07-Aug-2026 00:46", "715")
        )

    def test_sizes_are_exact_byte_counts(self):
        entries = self.parse("daily_temperature_index.html")
        for href, (_, size) in entries.items():
            with self.subTest(href=href):
                self.assertRegex(size, r"^\d+$")
        self.assertEqual(data_sync.parse_size("2469749"), 2469749)
        self.assertIsNone(data_sync.parse_size("-"))
        # nginx never abbreviates; anything that looks like Apache is a signal
        # that the assumption behind the integrity check no longer holds.
        self.assertIsNone(data_sync.parse_size("1.2M"))

    def test_crlf_line_endings_are_present_in_the_fixture(self):
        raw = (FIXTURES / "index" / "daily_temperature_index.html").read_bytes()
        self.assertIn(b"\r\n", raw)

    def test_name_comes_from_href_not_link_text(self):
        name = "dly-0-203-0-42109026001-TMInoc-and-then-a-good-deal-more.csv"
        html = render_index("/x/", [(name, "01-Jan-2026 00:00", "5")])
        self.assertIn("..</a>", html)  # the display text really was truncated
        (href, date, size), = data_sync.parse_index(html)
        self.assertEqual(href, name)
        self.assertEqual((date, size), ("01-Jan-2026 00:00", "5"))

    def test_empty_directory_parses_as_empty(self):
        self.assertEqual(data_sync.parse_index(render_index("/x/", [])), [])

    def test_unparsable_layout_raises_rather_than_looking_empty(self):
        html = '<html><body><a href="dly-0-20000-0-11406-TMA.csv">go</a></body></html>'
        with self.assertRaises(IndexParseError):
            data_sync.parse_index(html)

    def test_a_row_never_borrows_the_next_rows_columns(self):
        # If `.*?</a>` were allowed to span lines, the dateless parent entry
        # would swallow the first file row and shift every column by one.
        html = render_index("/x/", [("a.csv", "01-Jan-2026 00:00", "10")])
        self.assertEqual(
            data_sync.parse_index(html), [("a.csv", "01-Jan-2026 00:00", "10")]
        )


class TestIndexDate(unittest.TestCase):
    def test_parses_to_utc(self):
        self.assertEqual(
            data_sync.parse_index_date("16-Feb-2026 17:36"),
            datetime(2026, 2, 16, 17, 36, tzinfo=timezone.utc),
        )

    def test_round_trip(self):
        for value in ("16-Feb-2026 17:36", "07-Aug-2026 00:46", "05-Jan-2026 08:03"):
            with self.subTest(value=value):
                moment = data_sync.parse_index_date(value)
                self.assertIsNotNone(moment)
                self.assertEqual(data_sync.format_index_date(moment), value)

    def test_rejects_nonsense(self):
        for value in ("", "-", "32-Feb-2026 17:36", "16-Xxx-2026 17:36", "2026-02-16"):
            with self.subTest(value=value):
                self.assertIsNone(data_sync.parse_index_date(value))

    def test_independent_of_lc_time(self):
        """DATA.md: English month abbreviations regardless of the locale."""
        for name in ("cs_CZ.UTF-8", "de_DE.UTF-8", "fr_FR.UTF-8"):
            try:
                locale.setlocale(locale.LC_TIME, name)
            except locale.Error:
                continue
            self.addCleanup(locale.setlocale, locale.LC_TIME, "C")
            self.assertEqual(
                data_sync.parse_index_date("16-Feb-2026 17:36"),
                datetime(2026, 2, 16, 17, 36, tzinfo=timezone.utc),
            )
            self.assertEqual(
                data_sync.format_index_date(
                    datetime(2026, 2, 16, 17, 36, tzinfo=timezone.utc)
                ),
                "16-Feb-2026 17:36",
            )
            return
        self.skipTest("no non-English locale installed")


# --------------------------------------------------------------------------
# What the datasets select
# --------------------------------------------------------------------------


def dataset(key: str) -> Dataset:
    return next(d for d in data_sync.DATASETS if d.key == key)


class TestDatasetSelection(unittest.TestCase):
    def test_tma_only_and_both_id_families(self):
        pattern = dataset("temperature").pattern
        keep = [
            "dly-0-20000-0-11406-TMA.csv",
            # Praha-Klementinum: the 1775-onwards series, and the one an
            # ID-prefix filter would silently drop.
            "dly-0-203-0-11514-TMA.csv",
            "dly-0-203-0-10102027001-TMA.csv",
        ]
        drop = [
            "dly-0-20000-0-11406-T.csv",
            "dly-0-20000-0-11406-TMI.csv",
            "dly-0-20000-0-11406-TMInoc.csv",
            "dly-0-20000-0-11406-TPM.csv",
            "dly-0-20000-0-11406-tma.csv",  # element codes are case-sensitive
            "mly-0-20000-0-11406-TMA.csv",  # monthly step, not daily
        ]
        for name in keep:
            with self.subTest(name=name):
                self.assertTrue(pattern.match(name))
        for name in drop:
            with self.subTest(name=name):
                self.assertIsNone(pattern.match(name))

    def test_every_tma_file_in_the_real_index_is_selected(self):
        html = (FIXTURES / "index" / "daily_temperature_index.html").read_text(
            encoding="utf-8"
        )
        pattern = dataset("temperature").pattern
        names = [href for href, _, _ in data_sync.parse_index(html)]
        selected = [n for n in names if pattern.match(n)]
        self.assertEqual(selected, [n for n in names if n.endswith("-TMA.csv")])
        self.assertTrue(selected)

    def test_metadata_selects_meta1_to_meta4(self):
        pattern = dataset("metadata").pattern
        for n in range(1, 5):
            self.assertTrue(pattern.match(f"meta{n}.csv"))
        self.assertIsNone(pattern.match("meta.csv"))
        self.assertIsNone(pattern.match("meta1.csv.gz"))

    def test_recent_requires_a_yyyymm_suffix(self):
        pattern = dataset("recent").pattern
        match = pattern.match("dly-0-20000-0-11406-202607.json")
        self.assertEqual(match.group("month"), "202607")
        self.assertIsNone(pattern.match("dly-0-20000-0-11406.json"))
        self.assertIsNone(pattern.match("10m-0-20000-0-11406-20260807.json"))

    def test_recent_local_path_comes_from_the_filename(self):
        ds = dataset("recent")
        name = "dly-0-20000-0-11406-202508.json"
        match = ds.pattern.match(name)
        # Same file, two remote locations, one local path -- and note that the
        # directory says "08" while the data is from 2025, not 2026.
        self.assertEqual(ds.localize("", name, match), f"2025-08/{name}")
        self.assertEqual(ds.localize("08/", name, match), f"2025-08/{name}")

    def test_recent_is_not_pruned(self):
        self.assertFalse(dataset("recent").prune)
        self.assertTrue(dataset("temperature").prune)


class TestIsCurrent(unittest.TestCase):
    def setUp(self):
        self.remote = RemoteFile(
            rel_path="a.csv", url="http://x/a.csv", date="16-Feb-2026 17:36", size="100"
        )
        self.entry = {"date": "16-Feb-2026 17:36", "bytes": 100}

    def test_match(self):
        self.assertTrue(data_sync.is_current(self.remote, 100, self.entry))

    def test_local_file_truncated(self):
        self.assertFalse(data_sync.is_current(self.remote, 99, self.entry))

    def test_republished_at_the_same_size(self):
        newer = RemoteFile("a.csv", "http://x/a.csv", "17-Feb-2026 03:03", "100")
        self.assertFalse(data_sync.is_current(newer, 100, self.entry))

    def test_no_manifest_entry(self):
        self.assertFalse(data_sync.is_current(self.remote, 100, None))

    def test_missing_locally(self):
        self.assertFalse(data_sync.is_current(self.remote, None, self.entry))


# --------------------------------------------------------------------------
# End to end against the stand-in portal
# --------------------------------------------------------------------------


class TestSyncTemperature(PortalTestCase):
    DS = dataset("temperature")

    def setUp(self):
        super().setUp()
        self.csv = (
            FIXTURES / "historical_csv" / "dly-0-203-0-11514-TMA.sample.csv"
        ).read_bytes()
        base = "historical_csv/data/daily/temperature/"
        for name in (
            "dly-0-203-0-11514-TMA.csv",
            "dly-0-20000-0-11406-TMA.csv",
            "dly-0-20000-0-11406-TMI.csv",
            "dly-0-20000-0-11406-T.csv",
        ):
            self.publish(base + name, self.csv)

    def test_downloads_only_tma(self):
        result = self.sync([self.DS])
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.downloaded, 2)
        self.assertEqual(
            self.mirror(self.DS),
            {"dly-0-203-0-11514-TMA.csv", "dly-0-20000-0-11406-TMA.csv"},
        )
        got = (
            self.data_dir / self.DS.local / "dly-0-203-0-11514-TMA.csv"
        ).read_bytes()
        self.assertEqual(got, self.csv)

    def test_second_run_downloads_nothing(self):
        self.sync([self.DS])
        result = self.sync([self.DS])
        self.assertEqual((result.downloaded, result.unchanged), (0, 2))

    def test_republished_file_is_refetched(self):
        self.sync([self.DS])
        target = "historical_csv/data/daily/temperature/dly-0-203-0-11514-TMA.csv"
        self.publish(target, self.csv + b"0-203-0-11514,TMA,20:00,2026-01-01T20:00Z,3.0,,0.0,\n")
        result = self.sync([self.DS])
        self.assertEqual((result.downloaded, result.unchanged), (1, 1))

    def test_locally_damaged_file_is_refetched(self):
        self.sync([self.DS])
        victim = self.data_dir / self.DS.local / "dly-0-203-0-11514-TMA.csv"
        victim.write_bytes(self.csv[:100])
        result = self.sync([self.DS])
        self.assertEqual((result.downloaded, result.unchanged), (1, 1))
        self.assertEqual(victim.read_bytes(), self.csv)

    def test_withdrawn_file_is_removed(self):
        self.sync([self.DS])
        (
            self.remote_root
            / "historical_csv/data/daily/temperature/dly-0-20000-0-11406-TMA.csv"
        ).unlink()
        result = self.sync([self.DS])
        self.assertEqual(result.removed, 1)
        self.assertEqual(self.mirror(self.DS), {"dly-0-203-0-11514-TMA.csv"})

    def test_empty_listing_never_wipes_the_mirror(self):
        self.sync([self.DS])
        for path in (
            self.remote_root / "historical_csv/data/daily/temperature/"
        ).iterdir():
            path.unlink()
        result = self.sync([self.DS])
        self.assertEqual(result.removed, 0)
        self.assertEqual(result.failed, 1)
        self.assertNotEqual(result.status, "ok")
        self.assertEqual(len(self.mirror(self.DS)), 2)

    def test_unreachable_directory_never_wipes_the_mirror(self):
        self.sync([self.DS])
        broken = Dataset(
            key="broken",
            name="broken",
            remote="historical_csv/data/daily/nowhere/",
            local=self.DS.local,
            pattern=self.DS.pattern,
        )
        result = self.sync([broken])
        self.assertEqual(result.removed, 0)
        self.assertEqual(result.status, "error")
        self.assertEqual(len(self.mirror(self.DS)), 2)

    def test_dry_run_touches_nothing(self):
        result = self.sync([self.DS], dry_run=True)
        self.assertEqual(result.downloaded, 2)
        self.assertEqual(self.mirror(self.DS), set())
        self.assertFalse((self.data_dir / data_sync.MANIFEST_NAME).exists())

    def test_truncated_transfer_is_rejected(self):
        real_download = data_sync._download

        def truncating(remote, dest, **kw):
            return real_download(
                RemoteFile(remote.rel_path, remote.url, remote.date, "999999"),
                dest,
                **kw,
            )

        data_sync._download = truncating
        self.addCleanup(setattr, data_sync, "_download", real_download)
        result = self.sync([self.DS])
        self.assertEqual(result.downloaded, 0)
        self.assertEqual(result.failed, 2)
        self.assertEqual(self.mirror(self.DS), set())
        # No half-written file and no ".part" stub left behind.
        self.assertFalse(any((self.data_dir / self.DS.local).glob("*.part")))


class TestSyncRecent(PortalTestCase):
    DS = dataset("recent")

    def setUp(self):
        super().setUp()
        self.blob = SAMPLE_JSON.read_bytes()

    def test_both_layouts_land_in_one_month_tree(self):
        # As of 2026-08-07: 202608 loose, 202607 in 07/, 202508 in 08/.
        self.publish("recent/data/daily/dly-0-20000-0-11406-202608.json", self.blob)
        self.publish("recent/data/daily/07/dly-0-20000-0-11406-202607.json", self.blob)
        self.publish("recent/data/daily/08/dly-0-20000-0-11406-202508.json", self.blob)
        result = self.sync([self.DS])
        self.assertEqual(result.downloaded, 3)
        self.assertEqual(
            self.mirror(self.DS),
            {
                "2026-08/dly-0-20000-0-11406-202608.json",
                "2026-07/dly-0-20000-0-11406-202607.json",
                # The directory said "08"; only the filename knew it was 2025.
                "2025-08/dly-0-20000-0-11406-202508.json",
            },
        )

    def test_month_rollover_causes_no_redownload(self):
        loose = "recent/data/daily/dly-0-20000-0-11406-202608.json"
        self.publish(loose, self.blob)
        self.sync([self.DS])

        # September arrives: the server moves August into 08/.
        (self.remote_root / loose).unlink()
        self.publish("recent/data/daily/08/dly-0-20000-0-11406-202608.json", self.blob)
        result = self.sync([self.DS])
        self.assertEqual((result.downloaded, result.unchanged, result.removed), (0, 1, 0))
        self.assertEqual(
            self.mirror(self.DS), {"2026-08/dly-0-20000-0-11406-202608.json"}
        )

    def test_aged_out_month_is_kept(self):
        old = "recent/data/daily/08/dly-0-20000-0-11406-202508.json"
        self.publish(old, self.blob)
        self.sync([self.DS])
        (self.remote_root / old).unlink()
        result = self.sync([self.DS])
        self.assertEqual(result.removed, 0)
        self.assertEqual(
            self.mirror(self.DS), {"2025-08/dly-0-20000-0-11406-202508.json"}
        )

    def test_stays_out_of_unrelated_subdirectories(self):
        self.publish("recent/data/daily/dly-0-20000-0-11406-202608.json", self.blob)
        self.publish("recent/data/daily/07/06/dly-0-20000-0-11406-202606.json", self.blob)
        self.publish("recent/data/daily/archive/dly-0-20000-0-11406-202501.json", self.blob)
        result = self.sync([self.DS])
        # Only the loose current month: `archive/` is not a month directory,
        # and `07/06/` is a level below where the station-months live.
        self.assertEqual(result.downloaded, 1)
        self.assertEqual(
            self.mirror(self.DS), {"2026-08/dly-0-20000-0-11406-202608.json"}
        )

    def test_settled_copy_wins_a_collision(self):
        name = "dly-0-20000-0-11406-202608.json"
        self.publish(f"recent/data/daily/{name}", b"loose")
        self.publish(f"recent/data/daily/08/{name}", self.blob)
        self.sync([self.DS])
        self.assertEqual(
            (self.data_dir / self.DS.local / f"2026-08/{name}").read_bytes(), self.blob
        )


class TestSyncMetadataAndDocs(PortalTestCase):
    def test_metadata_files(self):
        ds = dataset("metadata")
        for name in ("meta1.csv", "meta2.csv", "meta3.csv", "meta4.csv"):
            source = FIXTURES / "metadata" / name
            if not source.exists():  # meta1/meta2 are stored under other names
                source = next(FIXTURES.glob(f"metadata/{name[:5]}.*"))
            self.publish(f"historical_csv/metadata/{name}", source.read_bytes())
        self.publish("historical_csv/metadata/notes.txt", b"ignore me")
        result = self.sync([ds])
        self.assertEqual(result.downloaded, 4)
        self.assertEqual(
            self.mirror(ds), {f"meta{n}.csv" for n in range(1, 5)}
        )

    def test_malformed_meta4_is_mirrored_byte_for_byte(self):
        """meta4.csv is not valid CSV; the mirror must not try to fix it."""
        ds = dataset("metadata")
        raw = (FIXTURES / "metadata" / "meta4.csv").read_bytes()
        self.publish("historical_csv/metadata/meta4.csv", raw)
        self.sync([ds])
        self.assertEqual((self.data_dir / ds.local / "meta4.csv").read_bytes(), raw)
        rows = raw.decode("utf-8").splitlines()
        self.assertTrue(any(row.count(",") > 2 for row in rows))

    def test_documentation_pdf(self):
        ds = dataset("docs")
        self.publish("Klimatologicka_data_popis.pdf", b"%PDF-1.4 ...")
        self.publish("historical_csv/", b"")  # a sibling directory entry
        result = self.sync([ds])
        self.assertEqual(result.downloaded, 1)
        self.assertEqual(self.mirror(ds), {"Klimatologicka_data_popis.pdf"})


class TestManifest(PortalTestCase):
    DS = dataset("metadata")

    def test_records_date_and_bytes(self):
        raw = (FIXTURES / "metadata" / "meta4.csv").read_bytes()
        self.publish("historical_csv/metadata/meta4.csv", raw)
        self.sync([self.DS])
        payload = json.loads(
            (self.data_dir / data_sync.MANIFEST_NAME).read_text(encoding="utf-8")
        )
        entry = payload["files"][f"{self.DS.local}/meta4.csv"]
        self.assertEqual(entry["bytes"], len(raw))
        self.assertRegex(entry["date"], data_sync._INDEX_DATE_RE.pattern)

    def test_lost_manifest_refetches_once(self):
        self.publish("historical_csv/metadata/meta4.csv", b"0,Good\n")
        self.sync([self.DS])
        (self.data_dir / data_sync.MANIFEST_NAME).unlink()
        first = self.sync([self.DS])
        second = self.sync([self.DS])
        self.assertEqual(first.downloaded, 1)
        self.assertEqual((second.downloaded, second.unchanged), (0, 1))


class TestFixtureContent(unittest.TestCase):
    """Guard the claims DATA.md makes about the files being mirrored."""

    def test_klementinum_csv_shape(self):
        path = FIXTURES / "historical_csv" / "dly-0-203-0-11514-TMA.sample.csv"
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "STATION,ELEMENT,TIMEFUNC,DT,VALUE,FLAG,QUALITY,")
        row = lines[1].split(",")
        self.assertEqual(row[0], "0-203-0-11514")
        self.assertEqual(row[1], "TMA")
        self.assertEqual(row[2], "20:00")
        self.assertEqual(row[-1], "")  # the trailing comma DATA.md warns about

    def test_cheb_csv_has_both_forms_of_missing_data(self):
        path = FIXTURES / "historical_csv" / "dly-0-20000-0-11406-TMA.sample.csv"
        text = path.read_text(encoding="utf-8")
        # Present but null: row exists, VALUE empty, QUALITY 4.
        self.assertRegex(text, r"\n0-20000-0-11406,TMA,20:00,[\d-]+T20:00Z,,,4\.0,")
        # Absent entirely: the file jumps from 1919 to 1955.
        dates = re.findall(r"T\d\d:\d\dZ", text)
        self.assertTrue(dates)
        years = [int(m) for m in re.findall(r",(\d{4})-\d\d-\d\dT", text)]
        self.assertTrue(max(b - a for a, b in zip(years, years[1:])) > 1)

    def test_recent_json_schema(self):
        payload = json.loads(SAMPLE_JSON.read_text(encoding="utf-8"))
        block = payload["data"]["data"]
        self.assertEqual(block["header"], "STATION,ELEMENT,VTYPE,DT,VAL,FLAG,QUALITY")
        columns = block["header"].split(",")
        rows = block["values"]
        self.assertTrue(all(len(row) == len(columns) for row in rows))
        tma = [row for row in rows if row[1] == "TMA"]
        self.assertTrue(tma)
        for row in tma:
            self.assertEqual(row[2], "20:00")
            # DT carries seconds here, unlike the CSV.
            self.assertRegex(row[3], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertTrue(row[4] == "" or -45.0 <= float(row[4]) <= 55.0)

    def test_both_recent_layouts_are_captured(self):
        self.assertTrue(SAMPLE_JSON.exists())
        self.assertTrue(
            (FIXTURES / "recent" / "07" / "dly-0-20000-0-11406-202607.sample.json").exists()
        )


if __name__ == "__main__":
    unittest.main()
