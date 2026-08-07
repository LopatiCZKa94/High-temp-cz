# CHMI open data — where the daily maximum temperature lives

Goal: **daily highest measured air temperature in Czechia, from the start of measurement up to today.**

Source: <https://opendata.chmi.cz> — a plain nginx autoindex file tree (no REST API, no query
parameters). You navigate directories and download files by URL.

> ✅ **Verified 2026-08-07** against the live portal: every path, file-naming pattern, CSV header,
> JSON schema and date range below was confirmed by actually downloading the files. Counts and
> cut-off dates are a snapshot of that day and will drift.
>
> Sanity check that anchors the whole dataset: `dly-0-203-0-11521-TMA.csv` (Dobřichovice) contains
> `2012-08-20 → 40.4 °C`, which is the official Czech national temperature record. The data is the
> real thing.
>
> 📁 **Real trimmed samples of every file type described here live in [`fixtures/`](fixtures/)** —
> index HTML, both CSV shapes, both recent-JSON layouts, and the full station list. Code and test
> against those when the portal is not reachable.

---

## TL;DR — the recommendation

Use **two** datasets and concatenate them:

| Purpose | Path | Format | Covers (as of 2026-08-07) |
|---|---|---|---|
| Bulk history | `meteorology/climate/historical_csv/data/daily/temperature/dly-<WSI>-TMA.csv` | CSV, one file per station | 1775-01-01 → **2025-12-31** |
| The recent tail | `meteorology/climate/recent/data/daily/[MM/]dly-<WSI>-<YYYYMM>.json` | JSON, per station per month | **2025-08-01 → yesterday** |

`TMA` = *maximální teplota vzduchu* (daily maximum air temperature, °C). This is exactly the
pre-processed element we want — CHMI has already reduced the sub-daily measurements to one daily
maximum per station per day, so **no aggregation from hourly/10-minute data is needed.**

The two ranges overlap (Aug–Dec 2025), so there is no gap; the freshest closed day is **D-1**
(published around 00:45 UTC). Only today itself is missing, and `now/` covers that if you want it.

To get **"the highest temperature measured in Czechia on day D"**, download `TMA` for all stations
and take the per-day maximum across stations (`df.groupby("date")["value"].max()`). CHMI does not
publish that country-wide daily record series as a ready-made file.

---

## ⚠️ The one thing that will silently break your pipeline

**There are two WIGOS ID families, not one.**

| Prefix | Count (TMA files) | What it is |
|---|---|---|
| `0-20000-0-<wmo>` | 41 | synoptic stations with a WMO number (`11406` Cheb, `11414`, `11423`, …) |
| `0-203-0-<nnnnnnnnnnn>` | 514 | the national climate network (`11514` Praha-Klementinum, `11521` Dobřichovice, `10102027001`, …) |

Filtering on `0-20000-0` keeps 41 of 555 stations and **throws away Praha-Klementinum
(`0-203-0-11514`), the 1775-onwards series that defines the start of measurement.** Match on the
element suffix (`-TMA.csv`), never on the ID prefix.

---

## Reading the directory listings

There is no file manifest — you discover files by scraping the autoindex. It is **nginx**, not
Apache, which matters if you write a regex against it:

```html
<a href="dly-0-20000-0-11406-TMA.csv">dly-0-20000-0-11406-TMA.csv</a>    16-Feb-2026 17:36    2469749
<a href="11/">11/</a>                                                    05-Jan-2026 08:03           -
```

- **Lines end `\r\n`.** A `$`-anchored regex without `re.M`/`\r?` handling silently matches nothing.
- **Take the filename from `href`, not the link text** — nginx truncates long display text with `..`
  while the href stays complete.
- Directories are the entries whose `href` ends in `/`, with `-` in the size column.
- The trailing column is the size in bytes; the timestamp format is `%d-%b-%Y %H:%M` in C locale
  (English month abbreviations regardless of your locale).
- Every listing starts with a `<a href="../">../</a>` entry — skip it.

Samples: [`fixtures/index/`](fixtures/index/).

---

## The tree

```
opendata.chmi.cz/
├── air_quality/
├── hydrology/
└── meteorology/
    └── climate/
        ├── Klimatologicka_data_popis.pdf   ← the documentation (636 kB)
        ├── historical/          # older JSON layout, one file per station, all elements
        ├── historical_csv/      # ★ CSV by element — what we want
        ├── recent/              # rolling 13 months (JSON)
        └── now/                 # last 3 days, 10-minute resolution (JSON)
```

### 1. `historical_csv/` — the bulk history ★

```
meteorology/climate/historical_csv/
├── data/
│   ├── 10min/  1hour/  monthly/  phenomena/  yearly/
│   └── daily/
│       ├── air_pressure/ cloudiness/ evaporation/ humidity/ precipitation/
│       ├── radiation/ snow/ soil_temperature/ sunshine/ wind/
│       └── temperature/          # 2516 files, 5 elements × ~555 stations
│           ├── dly-0-20000-0-11406-T.csv        # daily mean air temperature
│           ├── dly-0-20000-0-11406-TMA.csv      # ★ daily MAXIMUM air temperature
│           ├── dly-0-20000-0-11406-TMI.csv      #   daily minimum
│           ├── dly-0-20000-0-11406-TMInoc.csv   #   nocturnal minimum
│           ├── dly-0-20000-0-11406-TPM.csv      #   ground minimum, 5 cm
│           └── dly-0-203-0-11514-TMA.csv        #   ← Klementinum, note the other prefix
└── metadata/
    ├── meta1.csv   # station master list                      (530 kB)
    ├── meta2.csv   # which elements each station reports       (7.3 MB)
    ├── meta3.csv   # FLAG dictionary                           (1.2 kB)
    └── meta4.csv   # QUALITY dictionary                        (238 B)
```

**File naming.** `dly-<WSI>-<ELEMENT>.csv`, where `<WSI>` is the full WIGOS identifier including
its prefix (see the warning above). `dly` = daily step; `10m`, `1h`, `mly`, `yr` exist for the
other steps.

**The CSV format — verified, and not what you would guess:**

```
STATION,ELEMENT,TIMEFUNC,DT,VALUE,FLAG,QUALITY,
0-20000-0-11406,TMA,20:00,1865-06-01T20:00Z,21.0,,0.0,
0-20000-0-11406,TMA,20:00,1865-06-18T20:00Z,12.8,,3.0,
```

- **Comma**-separated, not semicolon.
- Header on line 1, **no metadata preamble** — plain `pd.read_csv(path)` works.
- **ASCII / UTF-8**, no CP1250 problem (station names live in the metadata, not the data files).
- Every line ends with a trailing comma → pandas invents an unnamed 8th column. Use
  `usecols=["STATION", "DT", "VALUE", "FLAG", "QUALITY"]` or drop it afterwards.
- `DT` is an ISO timestamp whose **time part is the reading schedule, not the time of the maximum**
  (`20:00Z` = the 20:00 climatological-day convention). Take `DT.str[:10]` as the date.
- `VALUE` is °C with one decimal; empty for missing days.
- `QUALITY` is a float code, decoded by `meta4.csv` (see below).

**Coverage.** Per-station, back to that station's start of measurement. Longest series:
Praha-Klementinum from **1775-01-01**; Cheb from 1865-06-01; most stations start in the 20th
century. The series end uniformly at **2025-12-31**.

**Freshness.** Refreshed in whole-year batches, roughly annually — the current files are stamped
16-Feb-2026 and stop at 2025-12-31. Treat this tree as "everything up to the end of last year" and
get the rest from `recent/`.

**Download volume.** 555 `TMA` CSVs, **365 MB** total. Files change once a year, so cache to disk.

**Why this one and not `historical/`:** `historical/` holds all elements for a station in one JSON
blob — more parsing, more download, same numbers. The `_csv` tree is split by element, so a `TMA`
fetch pulls only the column we care about.

### 2. `recent/` — closing the gap to today ★

```
meteorology/climate/recent/data/daily/
├── 01/ … 12/                              # previous months, one dir per calendar month
│   └── dly-0-20000-0-11406-202607.json
└── dly-0-20000-0-11406-202608.json        # the CURRENT month, loose in daily/
```

**Both layouts are live at once** — this is the part DATA.md previously flagged as unverified. The
month in progress sits directly in `daily/`; each completed month sits in its numbered
subdirectory. The subdirectories are a **13-month rolling window**: on 2026-08-07, `08/` held
`202508` … `12/` held `202512`, `01/`–`07/` held `202601`–`202607`, and `202608` was loose. The
year is only recoverable from the filename, never from the directory name — always parse `YYYYMM`
out of the filename.

**758 station-files per month** — more stations than the historical tree has, of which ~330
actually report `TMA`.

**The JSON schema:**

```json
{
  "zaznamID": "…", "datovyZdrojID": "meteorologie", "datovyTokID": "Open.Data.1D",
  "datumVytvoreni": "2026-08-07T00:46:36.735Z", "verzeDat": "1.0",
  "data": { "type": "DataCollection", "data": {
      "header": "STATION,ELEMENT,VTYPE,DT,VAL,FLAG,QUALITY",
      "values": [
        ["0-20000-0-11406", "TMA", "20:00", "2026-08-04T20:00:00Z", 36.1, "", 0.0],
        ["0-20000-0-11406", "TMA", "20:00", "2026-08-06T20:00:00Z", 29.4, "", 5.0]
      ] } }
}
```

- Payload is at `data.data.values`, a list of positional arrays; column names are a
  **comma-joined string** in `data.data.header`, not a JSON object.
- Same seven columns as the CSV but **renamed**: `TIMEFUNC → VTYPE`, `VALUE → VAL`. Normalise on
  load if you want one schema.
- **All elements share one file** (`API30`, `Casmax`, `T`, `TMA`, `TMI`, `SRA`, `SCE`, …) — filter
  `row[1] == "TMA"` yourself. A station-month is ~350 rows / ~25 kB.
- `DT` has full seconds (`…T20:00:00Z`) where the CSV omits them (`…T20:00Z`). Parse leniently.
- Fresh values often carry `QUALITY = 5.0` ("quality unknown") because QC has not run yet; the same
  day re-published in the historical tree later usually becomes `0.0`.

### 3. `now/` — only if you want *today*

```
meteorology/climate/now/data/10m-0-20000-0-<STATION>-<YYYYMMDD>.json
```

10-minute observations, **3 days deep, synoptic stations only** (41 × `0-20000-0-…`, no
`0-203-0-…`). The current day's file is rewritten roughly every 15 minutes. Needed only for a
running maximum before CHMI closes the day. Note that an official `TMA` is measured over a defined
climatological day, so a value you compute here will not always equal the published `TMA`.

---

## Missing data has two distinct forms

This is the single most likely source of a silent bug, because both forms occur in the same file.

| Form | How it looks | Why |
|---|---|---|
| **Present but null** | row exists, `VALUE`/`VAL` empty, `QUALITY = 4.0` | station was operating, reported nothing that day |
| **Absent entirely** | no row at all for that date | station was not operating in that period |

Cheb (`0-20000-0-11406`) shows both, adjacently — its file jumps straight from 1919 to 1955:

```
0-20000-0-11406,TMA,20:00,1919-12-31T20:00Z,2.2,,0.0,     ← then 35 years with no rows at all
0-20000-0-11406,TMA,20:00,1955-01-01T20:00Z,,,4.0,        ← row present, value empty
```

45 869 rows across 58 653 calendar days: **12 784 days have no row.** Praha-Klementinum
(`0-203-0-11514`) is the opposite — 91 676 rows for 91 676 days, perfectly contiguous since 1775.

Consequences for the loader:

- Never `reindex()` onto a full date range and assume rows exist; never `dropna()` and assume
  you've covered it. Handle both.
- For a country-wide daily maximum this is mostly harmless — you're taking a max across stations, so
  absent stations just don't contribute. It matters for per-station coverage stats and for any
  "how many stations reported on day D" denominator.
- **There are no duplicate `(station, date)` pairs within a single file** (verified on three
  stations spanning 1775–2025), including across relocation boundaries. De-duplication is only
  needed where the historical and recent trees overlap.

Other properties worth asserting on:

- `FLAG` is **empty for 100% of TMA rows** in every station sampled — so `meta3.csv` is effectively
  dead weight for this project. Don't build a join against it without checking it earns its place.
- `TIMEFUNC`/`VTYPE` is always `20:00` for TMA.
- Observed value range across the sampled stations: **−21.5 … 40.4 °C**. Anything outside roughly
  −45 … 45 is a parsing error, not weather.

---

## Metadata — what each file actually contains

`meta3` and `meta4` are **not** what the earlier draft of this document claimed. There is no
element-code dictionary file; element names come from `meta2.NAME`.

**`meta1.csv` — station master list.** One row *per station per siting period*, so a station that
moved or paused appears several times:

```
WSI,GH_ID,BEGIN_DATE,END_DATE,FULL_NAME,GEOGR1,GEOGR2,ELEVATION,
0-203-0-11514,P1PKLE01,1775-01-01T00:00Z,1993-12-31T23:59Z,Praha  Klementinum,14.4164,50.0867,190.7,
```

- `GEOGR1` = **longitude**, `GEOGR2` = **latitude** (Klementinum is 50.09 °N, 14.42 °E — the order
  is the opposite of the usual lat/lon convention).
- `END_DATE = 3999-12-31` marks a currently active period.
- `FULL_NAME` can contain double spaces; Czech diacritics are UTF-8.

**`meta2.csv` — element inventory.** Which element each station reports, over which span:

```
OBS_TYPE,WSI,BEGIN_DATE,END_DATE,EG_EL_ABBREVIATION,NAME,UN_DESCRIPTION,HEIGHT,SCHEDULE,
DLY,0-20000-0-11406,1865-06-01T00:00Z,1919-12-31T23:59Z,TMA,Teplota max,°C,2,"20:00",
```

Filter `OBS_TYPE == "DLY"` and `EG_EL_ABBREVIATION == "TMA"` → **557 stations**, 259 of them still
open. `SCHEDULE` is a quoted field containing commas — needs a real CSV parser, not `str.split(",")`.
Two of those 557 (`0-203-0-11566`, `0-203-0-11633`) have no CSV file; every CSV file has a meta2
entry. Don't assume the two lists match — intersect them.

**`meta3.csv` — FLAG dictionary** (`EL_ABBREVIATION,FLAG,DESCRIPTION`). Decodes the `FLAG` column
per element, e.g. `D,V,Variable`. For `TMA` the flag is almost always empty.

**`meta4.csv` — QUALITY dictionary** (`FLAG2,DESCRIPTION`):

| Code | Meaning |
|---|---|
| `0` | Good / kvalitní hodnota |
| `1` | Suspect / podezřelá hodnota |
| `2` | Poor / nízká kvalita, zatím nepoužívat |
| `3` | Estimated / odhadnutá hodnota |
| `4` | Missing / chybějící hodnota |
| `5` | Unknown / kvalita neznámá |

⚠️ Row `2` contains **unescaped commas** (`2,Poor/Hodnota s nízkou kvalitou, podezřelá, zatím
nepoužívat,`) — the file is not valid CSV. Read it with `sep=None`/manual split on the first comma,
or just hard-code the six codes above.

**Recommended filter for the record series:** keep `QUALITY in {0, 3, 5}` (good, estimated,
not-yet-QC'd — the last one is unavoidable for the recent tail), drop `1` and `2`. Code `4` needs
no explicit rule: those rows always carry an empty `VALUE` and fall out with any numeric coercion.
Anything that would set a new national record deserves a manual look regardless of its code.

Observed distribution on three full station histories (147 317 rows): `0` 91.9 %, `4` 7.0 %,
`3` 1.1 %, and no `1`, `2` or `5` at all — `5` appears only on the freshest days in the `recent/`
tree, before QC has run.

---

## Element codes in `daily/temperature/`

| Code | `meta2.NAME` | Meaning | Height |
|---|---|---|---|
| `TMA` | Teplota max | **maximum air temperature (our target)** | 2 m |
| `TMI` | Teplota min | minimum air temperature | 2 m |
| `TMInoc` | Teplota min | nocturnal minimum | 2 m |
| `T` | Teplota | mean air temperature | 2 m |
| `TPM` | Teplota příz | ground minimum | 0.05 m |

---

## Suggested pipeline

1. `GET historical_csv/metadata/meta1.csv` → station master list (name, lat/lon, elevation, spans).
2. `GET historical_csv/metadata/meta2.csv` → keep `OBS_TYPE=DLY, EG_EL_ABBREVIATION=TMA`.
3. Scrape the autoindex of `historical_csv/data/daily/temperature/` and take every file matching
   `^dly-.+-TMA\.csv$` — **do not filter on the ID prefix**. 555 files, 365 MB, cache them.
4. Scrape `recent/data/daily/` plus `recent/data/daily/01..12/`, take `^dly-.+-\d{6}\.json$`,
   filter rows to `ELEMENT == "TMA"`. Parse `YYYYMM` from the filename, not the directory.
5. Concatenate; de-duplicate on `(station, date)` preferring the historical (QC'd) value.
6. Drop empty values, filter on `QUALITY`, then `groupby(date)` with `idxmax` so each national
   daily record keeps its station id — join back to `meta1` for the station name.

Every step above can be developed and tested offline against [`fixtures/`](fixtures/): step 1–2
against `fixtures/metadata/`, step 3–4 against `fixtures/index/` plus the sample CSV/JSON files.
Only the bulk download itself needs the network.

**Caveats worth handling explicitly.** The station network grows enormously over time (a handful of
stations in the 1800s vs. ~330 today), so a "national daily maximum" is *not* comparable across the
whole period — early years understate it simply because fewer thermometers were out there. Station
relocations and instrument changes show up as inhomogeneities. For trend analysis, prefer a fixed
subset of long-running stations over the all-station maximum.

---

## Licence

CHMI publishes this as open data under **CC BY 4.0** — free to use, attribution to the Czech
Hydrometeorological Institute required. Confirm on
<https://www.chmi.cz/o-chmu/caste-dotazy-faq/open-data>.

## Links

- Portal root — <https://opendata.chmi.cz/>
- Daily max temperature (CSV) — <https://opendata.chmi.cz/meteorology/climate/historical_csv/data/daily/temperature/>
- Metadata — <https://opendata.chmi.cz/meteorology/climate/historical_csv/metadata/>
- Recent daily — <https://opendata.chmi.cz/meteorology/climate/recent/data/daily/>
- Now (10-min) — <https://opendata.chmi.cz/meteorology/climate/now/data/>
- Documentation PDF — <https://opendata.chmi.cz/meteorology/climate/Klimatologicka_data_popis.pdf>
- CHMI open data FAQ — <https://www.chmi.cz/o-chmu/caste-dotazy-faq/open-data>
