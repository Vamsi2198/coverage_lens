"""Snowflake-backed engine: same duck-type interface as live/engine.py.

The agent still plans ThoughtSpot-style search tokens; this engine translates
them to SQL and executes them on Snowflake through lens/snow.py (SQL API).
Because the interface matches Engine exactly, the whole pipeline — agent
prompt, coverage probes, UI, batch — runs unchanged; only the execution
target moved from SQLite to your warehouse.

Supports a star schema: one fact table plus N declared dimension joins
(declared because joins can't be sniffed — same as the CSV flow). Column
roles (measures vs scope) are sniffed from INFORMATION_SCHEMA for every
table with the same heuristics make_config.py uses for CSVs.

Enable by setting SNOWFLAKE_ACCOUNT (and friends) in the environment.
The fact table comes from SNOWFLAKE_TABLE, else the first table in the
schema. Joins come from (in priority order): the `joins` constructor arg,
`tables.joins` in the LENS_CONFIG file, or the SNOWFLAKE_JOINS env JSON:
  [{"table": "date_dim", "fact_key": "cs_sold_date_sk", "dim_key": "d_date_sk"}]
"""
import json
import os
import re
import sys

from lens import tokens as tk
from lens.snow import SnowflakeREST, SnowError
from live.engine import QueryError
from make_config import looks_like_date_part, looks_like_key

INT_TYPES = {"INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT", "BYTEINT", "NUMBER"}
FLOAT_TYPES = {"FLOAT", "FLOAT64", "DOUBLE", "DOUBLE PRECISION", "REAL", "DECIMAL", "NUMERIC"}
RECORD_LIMIT_DEFAULT = 5000


def _display(field, measure):
    name = field.replace("_", " ").lower()
    return ("total " + name) if measure else name


def _sql_type(sf_type):
    t = (sf_type or "").upper().split("(")[0].strip()
    if t in INT_TYPES:
        return "int"
    if t in FLOAT_TYPES:
        return "float"
    return "text"


class SnowflakeEngine:
    """Drop-in replacement for live.engine.Engine backed by Snowflake."""

    def __init__(self, rest=None, table=None, joins=None, sql_mode=None):
        self.rest = rest or SnowflakeREST()
        self.sql_mode = (os.environ.get("SNOWFLAKE_SQL_MODE", "").lower() in ("1", "true", "yes")
                         if sql_mode is None else bool(sql_mode))
        print(f"[engine] loading Snowflake schema for {self.rest.database}.{self.rest.schema}...",
              file=sys.stderr, flush=True)
        try:
            self.table = (table or os.environ.get("SNOWFLAKE_TABLE", "")
                          or self.rest.tables()[0]).upper()
            self.sf_columns = {self.table: self.rest.columns(self.table)}
        except SnowError as e:
            raise QueryError(str(e)) from None
        if not self.sf_columns[self.table]:
            raise QueryError(f"No columns found for {self.rest.database}.{self.rest.schema}.{self.table}")

        # dimension joins: explicit arg > config file > env JSON
        declared = joins if joins is not None else self._declared_joins()
        self.joins = []
        for j in declared:
            t = (j.get("table") or "").upper()
            fk, dk = j.get("fact_key", ""), j.get("dim_key", "")
            if t not in self.sf_columns:
                try:
                    self.sf_columns[t] = self.rest.columns(t)
                except SnowError:
                    continue  # declared but unreachable: skip, don't die
            if not self.sf_columns.get(t):
                continue
            if fk.upper() not in self.sf_columns[self.table] or dk.upper() not in self.sf_columns[t]:
                continue  # keys don't match reality: skip
            self.joins.append({"table": t, "fact_key": fk.upper(),
                               "dim_key": dk.upper(), "alias": f"d{len(self.joins) + 1}"})
        self.join = self.joins[0] if self.joins else {}   # back-compat (single join readers)
        self.dim = self.joins[0]["table"] if self.joins else ""

        self.fact = self.table.lower()
        self.columns = {t.lower(): {c: _sql_type(ty) for c, ty in cols.items()}
                        for t, cols in self.sf_columns.items()}
        self.measures = sorted(c for c, ty in self.sf_columns[self.table].items()
                               if _sql_type(ty) in ("int", "float")
                               and not looks_like_key(c) and not looks_like_date_part(c))
        self.known, self.col_table = {}, {}
        order = [self.table] + [j["table"] for j in self.joins]
        for t in order:
            for col in self.sf_columns.get(t, {}):
                self.known.setdefault(col.replace("_", " ").lower(), (t, col))
                self.col_table.setdefault(col, t)
        self.tables = {"fact": self.fact, "joins": self.joins,
                       "tables": {t.lower(): {"csv": f"snowflake://{t}",
                                              "columns": self.columns[t.lower()],
                                              "measures": self.measures if t == self.table else []}
                                  for t in order}}

        def _junk_scope(c):
            # periods and calendar switches are filters, not categorical scopes —
            # listing their distinct values just burns probes (d_date -> 5000 rows)
            cl = c.lower()
            return ("current" in cl or cl.startswith("is_") or cl.endswith("_flag")
                    or cl.endswith("_indicator")
                    or any(k in cl.split("_") for k in
                           ("date", "year", "quarter", "month", "week", "holiday", "weekend")))

        scope_set = {c.replace("_", " ").lower() for j in self.joins
                     for c, ty in self.sf_columns.get(j["table"], {}).items()
                     if _sql_type(ty) == "text" and not looks_like_key(c) and not _junk_scope(c)}
        pref = ("category", "name", "type", "class", "brand")
        scope = sorted(scope_set, key=lambda s: (next((i for i, k in enumerate(pref) if k in s), 99), s))[:10]
        md = [m.replace("_", " ").lower() for m in self.measures]
        date_cols = sorted({c.replace("_", " ").lower() for cols in self.sf_columns.values()
                            for c in cols
                            if any(k in c.lower().split("_") for k in ("year", "quarter", "month", "week"))})
        self.auto_config = {
            "data_source_id": f"{self.fact}-model",
            "measures": md,
            "unit_columns": [],
            "anchors": [],
            "treat_as_requested": [],
            "scope_columns": scope,
            "date_columns": date_cols,
            "columns": sorted(self.known),
            "questions": self._demo_questions(md, scope),
        }
        self._write_config()
        print(f"[engine] ready: {self.table} ({len(self.measures)} measures, {len(self.joins)} joins)",
              file=sys.stderr, flush=True)

    def _demo_questions(self, md, scope):
        """Engaging starter questions built from REAL scope values, mixing
        question types on purpose: clean scopes and rankings sit beside shapes
        that commonly trip LLMs (share without a ratio, period comparison
        without a delta, a scope value that doesn't exist) — so the chips demo
        what Coverage Lens catches, not just the happy paths."""
        m = self._best_measure(md)
        alt = next((x for x in md if any(k in x for k in ("profit", "quantity", "net paid"))
                    and x != m), None)
        cat = self._sample_value("ITEM", "I_CATEGORY")
        place = self._sample_value("CALL_CENTER", "CC_NAME")
        yc = self.year_column()
        yr = self.year_range() if yc else None
        when = yr[1] if yr and 0 < (yr[1] - yr[0]) <= 60 else None
        qs = []
        if cat:
            qs.append(f"What is total {m} for {cat}?")                       # clean named scope
        qs.append(f"Top 5 i category by {m}")                                # top-N cutoff, disclosed
        if place:
            qs.append(f"What is total {m} in {place}?")                      # real region scope
        qs.append(f"What share of {m} do the top 5 categories represent?")   # LLM often returns totals -> contract fail
        if when:
            qs.append(f"How did sales in {when} compare to {when - 1}?")     # delta question -> often not computed
        if alt:
            qs.append(f"What was {alt} by i category?")                      # grouping on a second measure
        else:
            qs.append(f"What was {m} by {scope[0] if scope else 'i category'}?")
        qs.append("What is total cs sales price for vehicles?")              # fake scope value -> scope missed
        return qs[:7]

    def _sample_value(self, table, col):
        """One real, human-readable distinct value from a dimension column."""
        try:
            _, rows = self.rest.rows(
                f'SELECT DISTINCT "{col}" FROM {self.rest.database}.{self.rest.schema}."{table}" '
                f'WHERE "{col}" IS NOT NULL LIMIT 8')
            for r in rows:
                v = str(r[0]).strip()
                if v and len(v) <= 30 and not v.replace(".", "").replace(",", "").isdigit():
                    return v
        except SnowError:
            pass
        return None

    @staticmethod
    def _best_measure(md):
        for k in ("sales", "revenue", "amount", "price"):
            cands = [x for x in md if k in x]
            if cands:
                return min(cands, key=len)   # shortest match reads best
        return md[0] if md else "amount"

    def _declared_joins(self):
        raw = os.environ.get("SNOWFLAKE_JOINS", "")
        cfg = {}
        path = os.environ.get("LENS_CONFIG", "")
        if path and os.path.exists(path):
            try:
                with open(path) as f:
                    cfg = json.load(f)
            except (OSError, json.JSONDecodeError):
                cfg = {}
        joins = (cfg.get("tables") or {}).get("joins") or []
        if raw.strip():
            try:
                joins = json.loads(raw)
            except json.JSONDecodeError:
                pass
        return joins or []

    def _write_config(self):
        """Mirror the detected schema into LENS_CONFIG, like the CSV flow does —
        inspectable, and editable (anchors, joins) without touching code."""
        cfg_path = os.environ.get("LENS_CONFIG", "")
        if not cfg_path:
            return
        try:
            full = dict(self.auto_config)
            with open(cfg_path) as f:
                prev = json.load(f)
            # user's judgement-call fields survive re-detection
            for k in ("anchors", "unit_columns", "treat_as_requested"):
                if prev.get(k):
                    full[k] = prev[k]
            full["source"] = f"snowflake:{self.rest.database}.{self.rest.schema}.{self.table}"
            full["tables"] = {"fact": self.fact,
                              "joins": [{"table": j["table"], "fact_key": j["fact_key"],
                                         "dim_key": j["dim_key"]} for j in self.joins]}
            with open(cfg_path, "w") as f:
                json.dump(full, f, indent=2)
            print(f"[engine] wrote {cfg_path} from Snowflake metadata "
                  f"({self.rest.schema}.{self.table}, {len(self.joins)} join(s))")
        except (OSError, json.JSONDecodeError) as e:
            print(f"[engine] could not update {cfg_path}: {e}")

    # -- helpers ----------------------------------------------------------
    def year_column(self):
        """A 'year' column anywhere in the schema (dims included, e.g. TPC-DS
        d_year), for the agent's prompt and the year habit."""
        for t in [self.table] + [j["table"] for j in self.joins]:
            for c, ty in self.sf_columns.get(t, {}).items():
                cl = c.lower()
                if (cl == "year" or cl.endswith("_year")) and _sql_type(ty) in ("int", "float"):
                    return c
        return None

    def year_range(self):
        yc = self.year_column()
        if not yc:
            return None
        t = self.col_table.get(yc, self.table)
        try:
            if t == self.table:
                q = (f'SELECT MIN("{yc}"), MAX("{yc}") FROM '
                     f'(SELECT "{yc}" FROM {self.rest.database}.{self.rest.schema}."{self.table}" LIMIT 100000)')
            else:
                j = next(j for j in self.joins if j["table"] == t)
                q = (f'SELECT MIN("{yc}"), MAX("{yc}") FROM ('
                     f'SELECT d."{yc}" FROM {self.rest.database}.{self.rest.schema}."{self.table}" o '
                     f'JOIN {self.rest.database}.{self.rest.schema}."{t}" d '
                     f'ON d."{j["dim_key"]}" = o."{j["fact_key"]}" LIMIT 100000)')
            _, rows = self.rest.rows(q)
        except (SnowError, StopIteration):
            return None
        return tuple(rows[0]) if rows else None

    def _col(self, name):
        key = name.lower().replace("_", " ").strip()
        if key not in self.known:
            raise QueryError(f"Unknown column [{name}]")
        return self.known[key][1]

    def _src(self, table, col):
        for j in self.joins:
            if j["table"] == table:
                return f'{j["alias"]}."{col}"'
        return f'o."{col}"'

    # -- query ------------------------------------------------------------
    def _build_sql(self, query, record_size):
        """Translate search tokens to Snowflake SQL (same grammar the SQLite
        engine implements, so behavior matches the demo)."""
        toks = tk.parse(query)
        for t in toks:
            if t.column and t.column.lower().replace("_", " ").strip() not in self.known:
                raise QueryError(f"Unknown column [{t.column}]")
        cols = [(self.col_table[self._col(t.column)], self._col(t.column))
                for t in toks if t.kind == "column"]
        measures = [c for (t, c) in cols if t == self.table and c in self.measures]
        attrs = [(t, c) for (t, c) in cols if not (t == self.table and c in self.measures)]
        filters = [t for t in toks if t.kind == "filter"]
        top = next((int(t.value) for t in toks if t.kind == "top"), None)

        needed = {t for (t, _) in attrs if t != self.table}
        needed |= {self.col_table.get(self._col(f.column), self.table)
                   for f in filters if self._col(f.column) in self.col_table}
        needed &= {j["table"] for j in self.joins}

        # cheap path: a dimension-only listing (no measures) can skip the fact
        # table entirely — scope probes on a 10TB fact would otherwise scan it
        if not measures and attrs and all(t != self.table for (t, _) in attrs) \
                and len({t for (t, _) in attrs}) == 1:
            t = attrs[0][0]
            alias = next((j["alias"] for j in self.joins if j["table"] == t), "d1")
            sql = f'SELECT DISTINCT {", ".join(f"{alias}.\"{c}\"" for (_, c) in attrs)}' \
                  f' FROM {self.rest.database}.{self.rest.schema}."{t}" {alias}'
            where = [f'{alias}."{c}" IS NOT NULL' for (_, c) in attrs
                     if _sql_type(self.sf_columns.get(t, {}).get(c, "")) == "text"]
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += f" LIMIT {top or record_size}"
            return sql, [], attrs, measures

        join_clause = "".join(
            f' JOIN {self.rest.database}.{self.rest.schema}."{j["table"]}" {j["alias"]}'
            f' ON {j["alias"]}."{j["dim_key"]}" = o."{j["fact_key"]}"'
            for j in self.joins if j["table"] in needed)

        sql = "SELECT "
        select = [self._src(t, c) for (t, c) in attrs] + [f'SUM(o."{m}")' for m in measures]
        if not select:
            raise QueryError("No columns in query")
        sql += ", ".join(select)
        sql += f' FROM {self.rest.database}.{self.rest.schema}."{self.table}" o' + join_clause

        ops = {"=": "=", "!=": "!=", ">": ">", "<": "<", ">=": ">=", "<=": "<="}
        where, params = [], []
        for f in filters:
            col = self._col(f.column)
            t = self.col_table.get(col, self.table)
            src = self._src(t, col)
            op = ops.get(f.op, "=")
            v = str(f.value).strip()
            if v.startswith("{") and v.endswith("}"):
                items = [x.strip().strip("'\"") for x in v[1:-1].split(",") if x.strip()]
                if _sql_type(self.sf_columns.get(t, {}).get(col, "")) in ("int", "float") \
                        and all(re.fullmatch(r"-?\d+(\.\d+)?", x) for x in items):
                    where.append(f"{src} IN ({', '.join(items)})")
                else:
                    lit = ", ".join("'" + x.replace("'", "''") + "'" for x in items)
                    where.append(f"LOWER(CAST({src} AS TEXT)) IN ({lit})")
                continue
            if _sql_type(self.sf_columns.get(t, {}).get(col, "")) in ("int", "float") \
                    and re.fullmatch(r"-?\d+(\.\d+)?", v):
                # numeric column + numeric value: compare as numbers, not text
                # ("85" > "100" lexically — the text cast invents fake gaps)
                where.append(f"{src} {op} {f.value}")
            else:
                where.append(f"LOWER(CAST({src} AS TEXT)) {op} LOWER(?)")
                params.append(f.value)
        for (t, a) in attrs:
            s = self._src(t, a)
            where.append(f"{s} IS NOT NULL")
            # Snowflake rejects ''-comparison on numeric columns (error 100038)
            if _sql_type(self.sf_columns.get(t, {}).get(a, "")) == "text":
                where.append(f"{s} != ''")
        if where:
            sql += " WHERE " + " AND ".join(where)
        if attrs:
            sql += " GROUP BY " + ", ".join(self._src(t, a) for (t, a) in attrs)
        if measures:
            sql += f' ORDER BY SUM(o."{measures[0]}") DESC'
        sql += f" LIMIT {top or record_size}"
        return sql, params, attrs, measures

    def search(self, query, record_size=RECORD_LIMIT_DEFAULT):
        """Execute a search-token or raw SELECT query; return the REST v2 searchdata shape."""
        if isinstance(query, str) and query.lstrip().upper().startswith("SELECT"):
            return self._search_sql(query, record_size)
        try:
            sql, params, attrs, measures = self._build_sql(query, record_size)
            _, rows = self.rest.rows(sql) if not params else self._run_params(sql, params)
        except SnowError as e:
            raise QueryError(str(e)) from None

        if measures:
            mi = len(attrs)
            for r in rows:
                for i in range(mi, len(r)):
                    if isinstance(r[i], float):
                        r[i] = round(r[i], 2)
        cols = [_display(c, False) for (_, c) in attrs] + [_display(m, True) for m in measures]
        truncated = len(rows) >= record_size
        return {"contents": [{"column_names": cols, "data_rows": rows[:record_size],
                              "returned_data_row_count": len(rows[:record_size]),
                              "available_data_row_count": len(rows),
                              "record_size": record_size,
                              "truncated": truncated}]}

    def _search_sql(self, sql, record_size):
        try:
            sf_cols, rows = self.rest.rows(sql)
        except SnowError as e:
            raise QueryError(str(e)) from None
        for r in rows:
            for i, v in enumerate(r):
                if isinstance(v, float):
                    r[i] = round(v, 2)
        cols = [c.lower().replace("_", " ") for c in sf_cols]
        return {"contents": [{"column_names": cols, "data_rows": rows[:record_size],
                              "returned_data_row_count": len(rows[:record_size]),
                              "available_data_row_count": len(rows),
                              "record_size": record_size,
                              "truncated": len(rows) >= record_size}]}

    def _run_params(self, sql, params):
        """Inline-quote bind values (single-quote escaped) before sending."""
        inlined = sql
        for v in params:
            quoted = str(v).replace("'", "''")
            inlined = inlined.replace("LOWER(?)", f"LOWER('{quoted}')", 1)
        return self.rest.rows(inlined)
