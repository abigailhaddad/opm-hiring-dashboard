"""Publish the pulled tables to Hugging Face as Parquet and CSV, with a dataset card built from the data.

    HF_TOKEN=... myenv/bin/python publish.py [--data data] [--dry-run] [--force]

The dashboard's refresh time comes from USAS Source, whose last column is named after it (for example
"<month>/<day>/<year> <time>"). That column is renamed `dashboard_refreshed_at` so the schema stays the same from
one refresh to the next. Nothing is uploaded if the dataset already holds this refresh, unless --force.
Every count in the card is computed from the files.

Nothing is uploaded either if a table is empty or has lost more than MAX_DROP of the rows the current card lists
for it, unless --allow-shrink (or ALLOW_SHRINK=1).
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import pandas as pd

REPO_ID = "abigailhaddad/opm-hiring-dashboard"
PROJECT_URL = "https://github.com/abigailhaddad/opm-hiring-dashboard"
DASHBOARD_URL = "https://www.opm.gov/policy-data-oversight/federal-hiring-and-selection-outcome-dashboard/"
REFRESH_HEADER = re.compile(r"^\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2}:\d{2} [AP]M$")
MARKER = "Dashboard refreshed: "
MAX_DROP = 0.2
CARD_ROW = re.compile(r"^\| `(\w+)` \| ([\d,]+) \| \d+ \|$", re.M)


def _transient(e: Exception) -> bool:
    """A rate limit, a server error, or a dropped connection: worth another try."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status is not None:
        return status in (408, 429, 500, 502, 503, 504)
    return isinstance(e, (ConnectionError, TimeoutError)) or any(
        c.__name__ in ("TransportError", "ConnectionError", "Timeout") for c in type(e).__mro__)


def hf_retry(fn, *args, tries=4, wait=10, **kwargs):
    """fn(*args, **kwargs), tried up to `tries` times on transient errors (wait, 2*wait, 4*wait seconds apart).
    huggingface_hub retries its file uploads but not the final commit call itself."""
    for attempt in range(tries):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            if attempt == tries - 1 or not _transient(e):
                raise
            print(f"Hugging Face: {e} (try {attempt + 1} of {tries}); retrying", flush=True)
            time.sleep(wait * 2 ** attempt)


def current_card() -> str | None:
    """The dataset card now on Hugging Face, or None if the dataset or its card doesn't exist yet.
    Any other error (auth, outage after retries) stops the run rather than publishing blind."""
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import EntryNotFoundError, RepositoryNotFoundError
    try:
        return Path(hf_retry(hf_hub_download, REPO_ID, "README.md", repo_type="dataset")).read_text()
    except (EntryNotFoundError, RepositoryNotFoundError):
        return None


def shrink_problems(old_card: str | None, tables: dict[str, pd.DataFrame]) -> list[str]:
    """Tables that are empty, missing, or (with 100+ rows) have lost more than MAX_DROP of the rows the current
    card lists."""
    old = {n: int(c.replace(",", "")) for n, c in CARD_ROW.findall(old_card or "")}
    out = [f"{n}: 0 rows" for n, df in tables.items() if len(df) == 0]
    out += [f"{n}: in the current dataset ({was:,} rows) but not in this pull" for n, was in old.items() if n not in tables]
    out += [f"{n}: {len(tables[n]):,} rows, down from {was:,}" for n, was in old.items()  # small lookups may vary
            if n in tables and was >= 100 and 0 < len(tables[n]) < (1 - MAX_DROP) * was]
    return out


def load(data: Path) -> tuple[dict[str, pd.DataFrame], str]:
    tables, refreshed = {}, None
    for f in sorted(p for p in data.glob("*.csv") if not p.name.startswith("_")):
        df = pd.read_csv(f, dtype=str, keep_default_na=False, na_values=[""])
        stamp = [c for c in df.columns if REFRESH_HEADER.match(c)]
        if stamp:
            df = df.rename(columns={stamp[0]: "dashboard_refreshed_at"})
            vals = df["dashboard_refreshed_at"].dropna().unique()
            if len(vals) != 1:
                raise SystemExit(f"{f.name}: expected one refresh time, got {list(vals)[:5]}")
            refreshed = vals[0]
        tables[f.stem] = df
    if not refreshed:
        raise SystemExit("no refresh-time column found in any table (expected one in usas_source.csv)")
    return tables, refreshed


def count_check(counts: dict) -> str:
    """The card's sentence on pulled vs model row counts, from pull.py's _counts.json."""
    off = {n: c for n, c in counts.items() if c["pulled"] != c["in_model"]}
    lead = (f"Each table's row count was compared with the count the dashboard's own model reports for it "
            f"(a separate query). {len(counts) - len(off)} of {len(counts)} match")
    if not off:
        return lead + "."
    bits = "; ".join(f"`{n}` {c['pulled']:,} pulled vs {c['in_model']:,} in the model" for n, c in off.items())
    return (lead + f". The others: {bits}. The dashboard's query interface returns distinct rows, so rows "
            f"identical in every column come back once; a table short by a few rows has that many duplicates.")


def fiscal_year(dates: pd.Series) -> pd.Series:
    d = pd.to_datetime(dates.str[:10])
    return d.dt.year + (d.dt.month >= 10).astype(int)


OPM_SAYS = """This is OPM's data as its dashboard publishes it; we haven't corrected or re-checked it against other
sources. The dashboard's General Information page describes it this way:

- It covers fiscal years 2020 on, and data may be incomplete for some agencies.
- It excludes records where the agency applied a Direct Hire, Excepted Service, or EO 13932 Exempt tag.
- It covers hiring into the competitive service (delegated examining and merit promotion), which OPM notes is
  a slice of overall agency hiring.
- Selection data covers jobs opened about four months before the end of the data, to allow time for
  selections.
- Announcements come from the USA Staffing and Apply Government Solutions hiring systems.

Read the dashboard's pages and the `data_definitions` table for OPM's definitions."""


def column_notes(u: pd.DataFrame, only_a: int) -> str:
    """Plain facts about the columns, each computed from the data."""
    dh = u["Direct Hire Indicator"].value_counts()
    dh_txt = (f"`false` on all {len(u):,} rows" if list(dh.index) == ["false"]
              else "; ".join(f"`{v}` {n:,}" for v, n in dh.items()))
    status = ", ".join(f"{s} {n:,}" for s, n in u["Announcement Status"].value_counts().items())
    ann_dup = u["Announcement Number"].duplicated(keep=False).sum()
    return f"""- The dashboard's announcement counts match `announcement_fact`, which has {only_a:,} announcements that
  aren't in `usas_source`.
- `Direct Hire Indicator` is {dh_txt}.
- `Announcement Status`: {status}.
- `USAJOBS Control Number` is unique in each table. `Announcement Number` is not: {ann_dup:,} rows in
  `usas_source` share theirs with another row."""


def card(tables: dict[str, pd.DataFrame], refreshed: str, counts: dict) -> str:
    u, a = tables["usas_source"], tables["announcement_fact"]
    only_a = (~a["USAJOBS Control Number"].isin(u["USAJOBS Control Number"])).sum()
    years = fiscal_year(u["Announcement Open Date"]).value_counts().sort_index()
    first, last = u["Announcement Open Date"].min()[:10], u["Announcement Open Date"].max()[:10]
    rows = "\n".join(f"| `{n}` | {len(df):,} | {len(df.columns)} |" for n, df in tables.items())
    configs = "\n".join(f"- config_name: {n}\n  data_files: data/{n}.parquet" + ("\n  default: true" if n == "usas_source" else "")
                        for n in tables)
    return f"""---
license: other
license_name: us-government-public-data
pretty_name: OPM Federal Hiring Assessment and Selection Outcome Dashboard, all tables
language: [en]
tags: [government, federal-hiring, opm, usajobs]
configs:
{configs}
---

# OPM federal hiring dashboard: the tables behind it

Every table behind OPM's [Federal Hiring Assessment and Selection Outcome Dashboard]({DASHBOARD_URL}),
pulled from the dashboard's public Power BI embed. OPM publishes the dashboard but no download; this is the
same data, row by row. Code: {PROJECT_URL}.

{MARKER}**{refreshed}** (the time the dashboard's data was last refreshed, from the dashboard itself).
Checked for updates every week; a new pull is published only when this changes.

## Tables

| Table | Rows | Columns |
|---|---|---|
{rows}

`usas_source` is the main one: one row per USA Staffing job announcement ({len(u):,}, opened
{first} to {last}, fiscal years {years.index.min()}–{years.index.max()}), with agency, job title, pay plan,
series, grade, open and close dates, applications, selections and assessment method. Numbers in it are stored
as text, as the dashboard has them.

Announcements opened per fiscal year in `usas_source`: """ + ", ".join(f"FY{y} {n:,}" for y, n in years.items()) + f""".

## What the data is

{OPM_SAYS}

## Notes on the columns

{column_notes(u, only_a)}

## Checks

- {count_check(counts)}
- `USAJOBS Control Number`: {u["USAJOBS Control Number"].nunique():,} distinct of {len(u):,} rows in `usas_source`,
  {a["USAJOBS Control Number"].nunique():,} of {len(a):,} in `announcement_fact`.
- Every `usas_source` announcement is in `announcement_fact`.
- Numbers on three dashboard pages were reproduced from these tables; see `checks/` in the code repository
  and `check_dashboard.py`.

## Notes

- The data is what OPM publishes; see the dashboard and its `data_definitions` table for definitions.
  Questions about the data go to OPM (HX@opm.gov).
- Datetime columns are ISO timestamps as the dashboard stores them.
- The refresh-time column (`dashboard_refreshed_at`) is named after the refresh time in the dashboard
  itself; it is renamed here so the schema doesn't change between refreshes.
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, default=Path("data"))
    ap.add_argument("--out", type=Path, default=Path("publish"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--allow-shrink", action="store_true", help="publish even if a table is empty or much smaller")
    a = ap.parse_args()
    tables, refreshed = load(a.data)
    if not a.dry_run:
        old = current_card()
        if not a.force and old and f"{MARKER}**{refreshed}**" in old:
            print(f"dataset already holds the refresh of {refreshed}; nothing uploaded")
            return 0
        problems = shrink_problems(old, tables)
        if problems and not (a.allow_shrink or os.environ.get("ALLOW_SHRINK") == "1"):
            raise SystemExit("Not publishing; these tables shrank (rerun with --allow-shrink or ALLOW_SHRINK=1 "
                             "if the dashboard really lost them):\n  " + "\n  ".join(problems))
    (a.out / "data").mkdir(parents=True, exist_ok=True)
    for n, df in tables.items():
        df.to_parquet(a.out / "data" / f"{n}.parquet", index=False)
        df.to_csv(a.out / "data" / f"{n}.csv", index=False)
    counts_file = a.data / "_counts.json"
    if not counts_file.exists():
        raise SystemExit(f"{counts_file} is missing: run pull.py, which writes it")
    (a.out / "README.md").write_text(card(tables, refreshed, json.loads(counts_file.read_text())))
    print({n: len(df) for n, df in tables.items()}, "refreshed", refreshed)
    if a.dry_run:
        print(f"dry run: wrote {a.out}, uploaded nothing")
        return 0
    from huggingface_hub import HfApi
    api = HfApi()
    hf_retry(api.create_repo, REPO_ID, repo_type="dataset", exist_ok=True)
    info = hf_retry(api.upload_folder, repo_id=REPO_ID, repo_type="dataset", folder_path=str(a.out),
                    commit_message=f"Dashboard refresh of {refreshed}")
    print(info)
    return 0


if __name__ == "__main__":
    sys.exit(main())
