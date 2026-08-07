# Fixtures — real CHMI bytes, captured 2026-08-07

These are **genuine responses from <https://opendata.chmi.cz>**, trimmed for size. They exist so a
parser can be written and tested without network access. Nothing here is synthetic; where rows were
removed the file says so explicitly.

Read [`../DATA.md`](../DATA.md) for what the fields mean. This file only records provenance.

| Path | Source URL (relative to `meteorology/climate/`) | Trimming |
|---|---|---|
| `index/daily_temperature_index.html` | `historical_csv/data/daily/temperature/` | 12 of 2516 entries + last 3, rest replaced by an HTML comment |
| `index/recent_daily_index.html` | `recent/data/daily/` | first entries + last 4, rest elided |
| `historical_csv/dly-0-203-0-11514-TMA.sample.csv` | `historical_csv/data/daily/temperature/dly-0-203-0-11514-TMA.csv` | 65 of 91 676 rows |
| `historical_csv/dly-0-20000-0-11406-TMA.sample.csv` | same dir, `…-11406-TMA.csv` | 70 of 45 869 rows |
| `recent/dly-0-20000-0-11406-202608.sample.json` | `recent/data/daily/dly-0-20000-0-11406-202608.json` | values filtered to `T`/`TMA`/`TMI` (26 elements originally) |
| `recent/07/dly-0-20000-0-11406-202607.sample.json` | `recent/data/daily/07/dly-…-202607.json` | same filter |
| `metadata/meta1.TMA-stations.csv` | `historical_csv/metadata/meta1.csv` | rows for the 557 stations that report `TMA` |
| `metadata/meta2.TMA-only.csv` | `historical_csv/metadata/meta2.csv` | `OBS_TYPE=DLY, EG_EL_ABBREVIATION=TMA` only (7.3 MB → 191 kB) |
| `metadata/meta3.csv`, `metadata/meta4.csv` | `historical_csv/metadata/` | **verbatim, untrimmed** |

## What each fixture is there to prove

**`index/*.html`** — the autoindex dialect. nginx, `\r\n` line endings, and the filename must come
from `href`, not the link text. `recent_daily_index.html` also shows the current month sitting
loose among the `01/`…`12/` directory entries.

**`dly-0-20000-0-11406-TMA.sample.csv` (Cheb)** — the awkward one, on purpose. It contains both
forms of missing data, back to back:

```
0-20000-0-11406,TMA,20:00,1919-12-31T20:00Z,2.2,,0.0,     ← last row before a 35-year absence
0-20000-0-11406,TMA,20:00,1955-01-01T20:00Z,,,4.0,        ← row present, VALUE empty, QUALITY=4
```

A parser that assumes one contiguous daily index, or that treats "no row" and "empty VALUE" the
same way, breaks on this file. The real file has 45 869 rows across 58 653 calendar days.

**`dly-0-203-0-11514-TMA.sample.csv` (Praha-Klementinum)** — the easy contrarian: 91 676 rows for
91 676 calendar days, 1775-01-01 → 2025-12-31, zero gaps. Also the fixture that proves the
`0-203-0-…` ID family is real and carries the oldest series.

**`recent/*.json`** — both storage layouts of the same station, one month apart, so a loader can be
tested against the loose-current-month and month-subdirectory cases. Note the renamed columns
(`VTYPE`, `VAL`), the seconds in `DT`, and `QUALITY = 5.0` on the freshest day.

**`metadata/meta2.TMA-only.csv`** — the authoritative station list: 2273 rows covering 557 stations
(a station gets one row per reporting period). Join to `meta1` on `WSI`.

**`metadata/meta4.csv`** — kept verbatim *because* it is malformed. Row `2` has unescaped commas,
so a strict CSV reader yields 5 fields where every other row yields 3:

```python
['2', 'Poor/Hodnota s nízkou kvalitou', ' podezřelá', ' zatím nepoužívat', '']
```

## Refreshing

Re-download from the URLs above. Expect the counts and the 2025-12-31 cut-off to have moved; the
formats have been stable across the tree's history and are unlikely to change.
