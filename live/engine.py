"""Real SQL execution of search-token queries. Standard library only (sqlite3).

Loads CSVs described by the optional `tables` section of the Lens config
(LENS_CONFIG) into SQLite and executes the same token grammar the mock
parsed in Python ([revenue] [region] [year] = '2025' ...), so every
Coverage Lens probe runs against a real query engine over real rows.
Without a `tables` section the bundled seeded retail dataset is used.

Config shape (all paths relative to the repo root):

  "tables": {
    "fact": "sales",
    "join": {"table": "regions", "fact_key": "region_id", "dim_key": "region_id"},
    "tables": {
      "sales":  {"csv": "data/sales.csv",
                 "columns": {"region_id": "text", "quarter": "text",
                             "amount": "float", "units": "int"},
                 "measures": ["amount", "units"]},
      "regions": {"csv": "data/regions.csv", "columns": {"region_id": "text", "manager": "text"}}
    }
  }

Column types: text | int | float. The first table (or "fact") is the default
alias `o`; the join table, if any attribute comes from it, is `d`.

Semantics deliberately mirror an enterprise analytics engine:
  - grouping by an attribute drops rows whose key is NULL (inner-join drop)
  - joins preserve duplicate dimension keys (fan-out is measurable, not hidden)
  - measures are additive sums; mixed units are summed, not converted
  - results are cut at record_size, with the available count reported
"""
import csv
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lens import tokens as tk  # noqa: E402
from mock import make_data  # noqa: E402

RECORD_LIMIT_DEFAULT = 5000
SQL_TYPES = {"text": "TEXT", "int": "INTEGER", "float": "REAL"}

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Bundled demo dataset, planted flaws and all (used when the config
# has no "tables" section). Paths are relative to ROOT.
DEFAULT_TABLES = {
    "fact": "orders",
    "join": {"table": "stores", "fact_key": "store_id", "dim_key": "store_id"},
    "tables": {
        "orders": {
            "csv": "mock/data/orders.csv",
            "columns": {"order_id": "text", "year": "int", "month": "int", "region": "text",
                        "channel": "text", "product": "text", "store_id": "text",
                        "currency": "text", "revenue": "float", "units": "int"},
            "measures": ["revenue", "units"],
        },
        "stores": {
            "csv": "mock/data/stores.csv",
            "columns": {"store_id": "text", "store_manager": "text"},
        },
    },
}


def load_tables_config():
    path = os.environ.get("LENS_CONFIG", "")
    if path and os.path.exists(path):
        with open(path) as f:
            cfg = json.load(f).get("tables")
            if cfg and cfg.get("tables"):
                return cfg
    return DEFAULT_TABLES


def _resolve(p):
    return p if os.path.isabs(p) else os.path.join(ROOT, p)


def _first_missing_csv(tables):
    for tb in tables.get("tables", {}).values():
        p = tb.get("csv") or ""
        if p and not os.path.exists(_resolve(p)):
            return p
    return None


def _auto_tables(dirs=None):
    """Drop-and-ask mode: no usable 'tables' config, so look for CSVs and
    build the schema. Largest CSV = fact table; first shared column with
    another CSV = the join. Returns (tables_config, accounting_config) or None.

    dirs: folders to scan, in priority order. Default: LENS_DATA, else ./data."""
    import make_config as mc
    if dirs is None:
        dirs = [os.environ["LENS_DATA"]] if os.environ.get("LENS_DATA") \
            else [os.path.join(ROOT, "data")]
    for d in dirs:
        if not os.path.isdir(d):
            continue
        csvs = sorted(os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(".csv"))
        if not csvs:
            continue
        counts = {}
        for p in csvs:
            with open(p, encoding="utf-8", errors="replace") as f:
                counts[p] = max(0, sum(1 for _ in f) - 1)
        fact = max(csvs, key=lambda p: counts[p])
        dim, join = None, None
        if len(csvs) > 1:
            finfo = mc.sniff_types(fact)
            for p in csvs:
                if p == fact:
                    continue
                shared = [c for c in finfo if c in mc.sniff_types(p)]
                if shared:
                    dim, join = p, f"{shared[0]}:{shared[0]}"
                    break
        rel = lambda p: os.path.relpath(p, ROOT).replace(os.sep, "/")
        full = mc.build(rel(fact), rel(dim) if dim else None, join)
        tables_cfg = full.pop("tables")
        j = tables_cfg.get("join")
        print(f"[engine] auto-loaded dataset from {d}: fact={tables_cfg['fact']} "
              f"measures={full['measures']}" + (f" join={j['table']}.{j['dim_key']}" if j else ""))
        return tables_cfg, full
    return None


class QueryError(Exception):
    pass


def _coerce(v, typ):
    """Config types are inferred; a stray value ('44X72' in an int column)
    loads as text rather than crashing the whole startup."""
    if v is None or v == "":
        return None
    if typ == "int":
        try:
            return int(v)
        except ValueError:
            try:
                return float(v)
            except ValueError:
                return v
    if typ == "float":
        try:
            return float(v)
        except ValueError:
            return v
    return v


def _display(field, measure):
    name = field.replace("_", " ")
    return ("Total " + name.title()) if measure else name.title()


class Engine:
    """One in-memory SQLite database holding the configured CSV dataset."""

    def __init__(self, tables=None):
        self.auto_config = None
        if tables is None:
            tables = load_tables_config()
            if tables is DEFAULT_TABLES:
                auto = _auto_tables()
                if auto:
                    tables, self.auto_config = auto
            else:
                missing = _first_missing_csv(tables)
                if missing:
                    # the dataset was swapped under the config: rescan the
                    # folder the old CSV lived in and rebuild + rewrite the config
                    d = os.path.dirname(_resolve(missing)) or ROOT
                    print(f"[engine] configured CSV not found: {missing} — "
                          f"rescanning {d} and rebuilding the config")
                    auto = _auto_tables([d])
                    if auto:
                        tables, self.auto_config = auto
                        cfg_path = os.environ.get("LENS_CONFIG", "")
                        if cfg_path:
                            full = dict(self.auto_config)
                            full["tables"] = tables
                            with open(cfg_path, "w") as f:
                                json.dump(full, f, indent=2)
                            print(f"[engine] rewrote {cfg_path} for the detected dataset")
        self.tables = tables
        self.fact = self.tables.get("fact") or next(iter(self.tables["tables"]))
        self.join = self.tables.get("join") or {}
        self.joins = [self.join] if self.join else []
        self.dim = self.join.get("table", "")
        self.columns = {name: tb["columns"] for name, tb in self.tables["tables"].items()}
        self.measures = [m for tb in self.tables["tables"].values() for m in tb.get("measures", [])]

        # Display name ("store manager") -> (table, column), and raw column
        # name -> table. Fact wins ties so grouping by a shared key
        # (store id) stays on the fact side.
        self.known, self.col_table = {}, {}
        order = [self.fact] + [n for n in self.columns if n != self.fact]
        for tb_name in order:
            for col in self.columns[tb_name]:
                self.known.setdefault(col.replace("_", " ").lower(), (tb_name, col))
                self.col_table.setdefault(col, tb_name)

        for tb in self.tables["tables"].values():
            p = self._csv_path(tb["csv"])
            if not os.path.exists(p) and os.path.abspath(p) == os.path.abspath(make_data.FACT):
                make_data.build()  # demo dataset regenerates on demand
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self._load()

    # -- setup -------------------------------------------------------------
    @staticmethod
    def _csv_path(p):
        return p if os.path.isabs(p) else os.path.join(ROOT, p)

    def _load(self):
        cur = self.db.cursor()
        for name, tb in self.tables["tables"].items():
            cols = tb["columns"]
            ddl = ", ".join(f'"{c}" {SQL_TYPES[t]}' for c, t in cols.items())
            cur.execute(f'CREATE TABLE "{name}" ({ddl})')
            path = self._csv_path(tb["csv"])
            if not os.path.exists(path):
                raise QueryError(f"CSV for table [{name}] not found: {path} "
                                 f"(check tables.{name}.csv in {os.environ.get('LENS_CONFIG', 'LENS_CONFIG')})")
            marks = ",".join("?" * len(cols))
            with open(path, newline="") as f:
                rows = ([_coerce(r.get(c), t) for c, t in cols.items()]
                        for r in csv.DictReader(f))
                with self.db:  # one transaction, batched: millions of rows load in seconds
                    cur.executemany(f'INSERT INTO "{name}" VALUES ({marks})', rows)
            # probes filter and group on any column; pay the index cost once at load
            for c in cols:
                cur.execute(f'CREATE INDEX "ix_{name}_{c}" ON "{name}"("{c}")')
        self.db.commit()

    # -- query -------------------------------------------------------------
    def _col(self, name):
        key = name.lower().replace("_", " ").strip()
        if key not in self.known:
            raise QueryError(f"Unknown column [{name}]")
        return self.known[key][1]

    def _src(self, attr, joined):
        if joined and self.col_table.get(attr) == self.dim:
            return f'd."{attr}"'
        return f'o."{attr}"'

    def year_range(self):
        if "year" not in self.columns.get(self.fact, {}):
            return None
        return self.db.execute(f'SELECT MIN(year), MAX(year) FROM "{self.fact}"').fetchone()

    def search(self, query, record_size=RECORD_LIMIT_DEFAULT):
        """Execute a search-token query; return the REST v2 searchdata shape."""
        toks = tk.parse(query)
        for t in toks:
            if t.column and t.column.lower().replace("_", " ").strip() not in self.known:
                raise QueryError(f"Unknown column [{t.column}]")
        cols = [self._col(t.column) for t in toks if t.kind == "column"]
        measures = [c for c in cols if c in self.measures]
        attrs = [c for c in cols if c not in self.measures]
        filters = [t for t in toks if t.kind == "filter"]
        top = next((int(t.value) for t in toks if t.kind == "top"), None)

        joined = any(self.col_table.get(a) == self.dim for a in attrs)
        src = lambda a: self._src(a, joined)  # noqa: E731

        sql = "SELECT "
        select = [src(a) for a in attrs]
        select += [f'SUM(o."{m}")' for m in measures]
        if not select:
            raise QueryError("No columns in query")
        sql += ", ".join(select)
        sql += f' FROM "{self.fact}" o'
        if joined:
            sql += (f' JOIN "{self.dim}" d ON d."{self.join["dim_key"]}" '
                    f'= o."{self.join["fact_key"]}"')

        where, params = [], []
        ops = {"=": "=", "!=": "!=", ">": ">", "<": "<", ">=": ">=", "<=": "<="}
        for f in filters:
            col = self._col(f.column)
            op = ops.get(f.op, "=")   # never silently reinterpret; unknown ops fall back to equality
            where.append(f"LOWER(CAST(o.{col} AS TEXT)) {op} LOWER(?)")
            params.append(f.value)
        # inner-join drop: grouped rows with a null key never reach the answer
        for a in attrs:
            s = src(a)
            where.append(f"{s} IS NOT NULL")
            where.append(f"{s} != ''")
        if where:
            sql += " WHERE " + " AND ".join(where)
        if attrs:
            sql += " GROUP BY " + ", ".join(src(a) for a in attrs)
        if measures:
            sql += f' ORDER BY SUM(o."{measures[0]}") DESC'
        if top:
            sql += f" LIMIT {top}"

        cur = self.db.cursor()
        rows = [list(r) for r in cur.execute(sql, params).fetchall()]
        if measures:
            mi = len(attrs)
            for r in rows:
                for i in range(mi, len(r)):
                    r[i] = round(r[i], 2) if r[i] is not None else 0.0
        available = len(rows)
        rows = rows[:record_size]
        columns = [_display(a, False) for a in attrs] + [_display(m, True) for m in measures]
        return {"contents": [{"column_names": columns, "data_rows": rows,
                              "returned_data_row_count": len(rows),
                              "available_data_row_count": available,
                              "record_size": record_size}]}
