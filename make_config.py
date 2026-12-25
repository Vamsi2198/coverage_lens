"""Generate a LENS_CONFIG for `server.py --live-agent` from a CSV.

The engine needs every table declared (path, column types, measures). This
sniffs the CSV and writes that config for you, proposing:

  - column types (text | int | float), inferred from sampled values
  - measures: numeric columns that don't look like IDs or date parts
  - scope_columns: text columns (candidates for "did the answer cover
    what I named" checks)
  - optional dimension join (--dim), matched on a shared key
  - a starter "questions" list for the panel's example chips

Review the output before running: the measures guess is a heuristic, and
"anchors" is left empty on purpose -- a control total has to come from
someone you trust, not from the data itself.

  python make_config.py data/sales.csv
  python make_config.py data/sales.csv --dim data/regions.csv --join country:country -o data/config.json
"""
import argparse
import csv
import json
import os
import re
import sys

DATE_PARTS = {"year", "month", "week", "day", "quarter", "date", "yyyy", "mm", "dd",
              "moy", "dom", "doy", "yr", "hh", "minute"}
SAMPLE = 2000


def sniff_types(path):
    """column name -> (type, distinct_count, all_non_empty_unique).
    The numeric decision scans the WHOLE file (sampled inference mistypes
    codes like NAICS '44X72' as ints); distinct/unique use a sample."""
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        rdr = csv.DictReader(f)
        cols = rdr.fieldnames or []
        vals = {c: [] for c in cols}
        all_int = {c: True for c in cols}
        all_num = {c: True for c in cols}
        for i, row in enumerate(rdr):
            for c in cols:
                x = (row.get(c) or "").strip()
                if x == "":
                    continue
                if len(vals[c]) < SAMPLE:
                    vals[c].append(x)
                if all_int[c] or all_num[c]:
                    try:
                        int(x)
                        continue
                    except ValueError:
                        all_int[c] = False
                    try:
                        float(x)
                    except ValueError:
                        all_num[c] = False
    out = {}
    for c in cols:
        v = vals[c]
        non_empty = [x for x in v if x != ""]
        typ = "int" if all_int[c] else "float" if all_num[c] else "text"
        distinct = len(set(non_empty))
        unique_ids = bool(non_empty) and distinct == len(non_empty) and distinct >= 50
        out[c] = (typ, distinct, unique_ids)
    return out


def looks_like_key(name):
    n = name.lower().replace("_", " ").strip()
    return n == "id" or n.endswith(" id") or n.endswith("_id") or n.endswith(" sk")


def looks_like_date_part(name):
    toks = set(re.findall(r"[a-z]+", name.lower()))
    return bool(toks & DATE_PARTS)


def guess_measure(c, info):
    typ, _, unique_ids = info
    # all-distinct INTEGERS smell like IDs/serial numbers; all-distinct floats
    # are normal for money columns and stay measures
    return typ in ("int", "float") and not looks_like_key(c) \
        and not looks_like_date_part(c) and not (unique_ids and typ == "int")


def build(fact_path, dim_path=None, join=None, ds_name=None):
    fact_name = os.path.splitext(os.path.basename(fact_path))[0].replace("-", "_")
    cols = sniff_types(fact_path)
    if not cols:
        sys.exit(f"no columns found in {fact_path}")
    measures = [c for c in sorted(cols) if guess_measure(c, cols[c])]
    if not measures:
        measures = [c for c in sorted(cols) if cols[c][0] in ("int", "float")][:1]
    scope = [c for c in sorted(cols)
             if cols[c][0] == "text" and not looks_like_key(c)]
    tables = {
        "fact": fact_name,
        "tables": {
            fact_name: {
                "csv": fact_path,
                "columns": {c: cols[c][0] for c in cols},
                "measures": measures,
            }
        },
    }
    dims = []
    if dim_path:
        dim_name = os.path.splitext(os.path.basename(dim_path))[0].replace("-", "_")
        dcols = sniff_types(dim_path)
        fk, dk = (join.split(":") + [None, None])[:2] if join else (None, None)
        if not fk:
            shared = [c for c in cols if c in dcols]
            fk = shared[0] if shared else None
            dk = fk
        if not fk:
            sys.exit(f"no shared column between {fact_path} and {dim_path}; pass --join fact_key:dim_key")
        tables["join"] = {"table": dim_name, "fact_key": fk, "dim_key": dk}
        tables["tables"][dim_name] = {
            "csv": dim_path, "columns": {c: dcols[c][0] for c in dcols},
        }
        dims = [c for c in dcols if cols.get(fk) and c != dk and dcols[c][0] == "text"]
    year = "year" if "year" in cols and cols["year"][0] == "int" else None
    all_cols = sorted({c.replace("_", " ").lower()
                       for tb in tables["tables"].values() for c in tb["columns"]})
    date_cols = [c for c in all_cols if any(k in c.split() for k in ("year", "quarter", "month", "week"))]
    questions = []
    if year:
        questions.append(f"What was total {measures[0]} in 2025?")
    if scope:
        questions.append(f"What was {measures[0]} by {scope[0]}?")
    if dims:
        questions.append(f"{measures[0].title()} by {dims[0]}")
    cfg = {
        "data_source_id": ds_name or f"{fact_name}-model",
        "measures": measures,
        "unit_columns": [],
        "anchors": [],
        "treat_as_requested": [],
        "scope_columns": scope,
        "date_columns": date_cols,
        "columns": all_cols,
        "questions": questions,
        "tables": tables,
    }
    return cfg


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv", help="fact table CSV")
    ap.add_argument("--dim", help="dimension table CSV (optional)")
    ap.add_argument("--join", help="join keys fact_key:dim_key (default: first shared column)")
    ap.add_argument("-o", "--out", help="output path (default: <csv>.config.json)")
    ap.add_argument("--name", help="data_source_id (default: <csv>-model)")
    a = ap.parse_args()

    cfg = build(a.csv, a.dim, a.join, a.name)
    out = a.out or os.path.splitext(a.csv)[0] + ".config.json"
    with open(out, "w") as f:
        json.dump(cfg, f, indent=2)
    t = cfg["tables"]
    print(f"wrote {out}")
    print(f"  fact:      {t['fact']} ({len(t['tables'][t['fact']]['columns'])} columns)")
    print(f"  measures:  {cfg['measures']}   <- review: IDs/year-like columns are excluded, sanity-check the rest")
    if "join" in t:
        print(f"  join:      {t['join']}")
    print(f"  scope:     {cfg['scope_columns']}")
    print("  anchors:   []   <- add a control total you trust to get VERIFIED instead of OBSERVED")


if __name__ == "__main__":
    main()
