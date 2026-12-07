"""Real SQL execution of search-token queries. Standard library only (sqlite3).

Loads the seeded retail CSVs into SQLite and executes the same token grammar
the mock parsed in Python ([revenue] [region] [year] = '2025' ...), so every
Coverage Lens probe runs against a real query engine over real rows.

Semantics deliberately mirror an enterprise analytics engine:
  - grouping by an attribute drops rows whose key is NULL (inner-join drop)
  - joining orders -> stores preserves the planted fan-out (S07 appears twice)
  - measures are additive sums; mixed currency is summed, not converted
  - results are cut at record_size, with the available count reported
"""
import csv
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lens import tokens as tk  # noqa: E402
from mock import make_data  # noqa: E402

MEASURES = {"revenue", "units"}
KNOWN = {"order id": "order_id", "year": "year", "month": "month", "region": "region",
         "channel": "channel", "product": "product", "store id": "store_id",
         "currency": "currency", "store manager": "store_manager",
         "revenue": "revenue", "units": "units"}
RECORD_LIMIT_DEFAULT = 5000


class QueryError(Exception):
    pass


def _col(name):
    key = name.lower().replace("_", " ").strip()
    if key not in KNOWN:
        raise QueryError(f"Unknown column [{name}]")
    return KNOWN[key]


def _display(field, measure):
    name = field.replace("_", " ")
    return ("Total " + name.title()) if measure else name.title()


class Engine:
    """One in-memory SQLite database holding the seeded retail dataset."""

    def __init__(self):
        if not os.path.exists(make_data.FACT):
            make_data.build()
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self._load()

    def _load(self):
        cur = self.db.cursor()
        cur.execute("""CREATE TABLE orders (order_id TEXT, year INTEGER, month INTEGER,
                       region TEXT, channel TEXT, product TEXT, store_id TEXT,
                       currency TEXT, revenue REAL, units INTEGER)""")
        with open(make_data.FACT) as f:
            for r in csv.DictReader(f):
                cur.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (r["order_id"], int(r["year"]), int(r["month"]),
                             r["region"] or None, r["channel"], r["product"],
                             r["store_id"], r["currency"], float(r["revenue"]), int(r["units"])))
        cur.execute("CREATE TABLE stores (store_id TEXT, store_manager TEXT)")
        with open(make_data.DIM) as f:
            for r in csv.DictReader(f):
                cur.execute("INSERT INTO stores VALUES (?,?)", (r["store_id"], r["store_manager"]))
        self.db.commit()

    def search(self, query, record_size=RECORD_LIMIT_DEFAULT):
        """Execute a search-token query; return the REST v2 searchdata shape."""
        toks = tk.parse(query)
        cols = [_col(t.column) for t in toks if t.kind == "column"]
        measures = [c for c in cols if c in MEASURES]
        attrs = [c for c in cols if c not in MEASURES]
        filters = [t for t in toks if t.kind == "filter"]
        top = next((int(t.value) for t in toks if t.kind == "top"), None)

        join_stores = "store_manager" in attrs
        sql = "SELECT "
        select = [f"o.{a}" for a in attrs] or []
        if join_stores:
            select = [f"s.store_manager" if a == "store_manager" else f"o.{a}" for a in attrs]
        select += [f"SUM(o.{m})" for m in measures]
        if not select:
            raise QueryError("No columns in query")
        sql += ", ".join(select)
        sql += " FROM orders o"
        if join_stores:
            sql += " JOIN stores s ON s.store_id = o.store_id"

        where, params = [], []
        for f in filters:
            col = _col(f.column)
            where.append(f"LOWER(CAST(o.{col} AS TEXT)) {'=' if f.op == '=' else '!='} LOWER(?)")
            params.append(f.value)
        # inner-join drop: grouped rows with a null key never reach the answer
        for a in attrs:
            src = "s.store_manager" if a == "store_manager" else f"o.{a}"
            where.append(f"{src} IS NOT NULL")
            where.append(f"{src} != ''")
        if where:
            sql += " WHERE " + " AND ".join(where)
        if attrs:
            sql += " GROUP BY " + ", ".join(
                "s.store_manager" if a == "store_manager" else f"o.{a}" for a in attrs)
        if measures:
            sql += f" ORDER BY SUM(o.{measures[0]}) DESC"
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
