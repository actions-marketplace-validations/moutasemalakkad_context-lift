# pytest-sql-eval

Execution-accurate `pytest` plugin for testing SQL-generating AI agents, powered by [contextlift](https://github.com/moutasemalakkad/context-lift).

Testing a SQL agent with `assert rows == expected` fails on valid SQL (reordered or renamed columns, float jitter, tied rows under `ORDER BY`) and passes on broken SQL, while a plain red/green count cannot tell a real prompt improvement from 30-question noise or hide a regression on a previously passing query.

`pytest-sql-eval` exposes `contextlift`'s result-set comparator, read-only SQL lexer, 17-class gold-SQL auditor, and exact paired McNemar statistics directly inside `pytest`.

## Install

```sh
pip install pytest-sql-eval                 # core (SQLite or bring-your-own DB-API connection)
pip install "pytest-sql-eval[duckdb]"       # adds local DuckDB support for --sql-db warehouse.duckdb
```

Dependencies: `pytest` and `contextlift` (pure Python stdlib core). No cloud warehouse drivers are bundled; bring your own connection from `conftest.py` or point `--sql-db` at a local SQLite or DuckDB file.

## Quickstart

### 1. Test a SQL agent with `sql_eval.assert_match`

```python
# tests/test_sql_agent.py
import pytest

def test_active_arr_by_region(sql_eval):
    sql_eval.assert_match(
        my_agent("What is Active ARR by region?"),
        gold_sql=(
            "SELECT region, SUM(mrr_usd) * 12 "
            "FROM subscriptions WHERE status = 'active' GROUP BY 1"
        ),
    )

@pytest.mark.sql_golds("golds.csv")  # one test per row (id, question, gold_sql)
def test_gold(sql_eval, gold):
    sql_eval.assert_match(my_agent(gold.question), gold_sql=gold.sql, question=gold.question)
```

### 2. Bring your own warehouse connection (Snowflake, Postgres, Databricks, DuckDB, SQLite)

Override `sql_eval_connection` in `conftest.py` to reuse your existing driver, auth, and read-only role:

```python
# conftest.py
import pytest

@pytest.fixture(scope="session")
def sql_eval_connection():
    return snowflake.connector.connect(...)  # any DB-API 2.0 connection
```

Or skip `conftest.py` for local files and pass `--sql-db warehouse.duckdb` (or `--sql-db app.sqlite`).

> **Read-only safety note:** `pytest-sql-eval` runs `contextlift`'s dialect-aware SQL lexer (`read_only_violation`) before executing any statement and refuses writes, DDL, and stacked queries. On a bring-your-own DB-API connection, read-only enforcement is lexer-based; always connect with a read-only database role.

### 3. Gate prompt and context changes with paired regression stats

Save a baseline before your edit, then compare after:

```sh
pytest --sql-db warehouse.duckdb --sql-save-baseline .sql-base.json
pytest --sql-db warehouse.duckdb --sql-compare .sql-base.json --sql-max-regressions 0 --sql-audit-golds
```

Note: run baseline save and paired comparison in a single pytest process (do not combine `--sql-save-baseline` or `--sql-compare` with `pytest-xdist` `-n auto`, which splits per-test verdicts across worker processes).

```text
======================= sql-eval: paired against .sql-base.json =======================
  regressions : 1    test_top_accounts          was MATCH, now MISMATCH (ran, but returned different rows)
  fixed       : 8    test_active_arr_by_region, test_churn_q3, ... 6 more
  unchanged   : 21   15 right both times, 6 wrong both times
  baseline 16/30 (53.3%)   current 23/30 (76.7%)   lift +23.3 pts [+0.5, +45.6]   McNemar p = 0.0391
  ruling      : REAL GAIN   safety: MIXED (8 fixed, 1 broke, of 30)
  resolution  : at 30 questions only lifts above about 29 points are reliably detectable. Read the regression first.
  answer key  : 2 gold(s) flagged before scoring   LIMIT_NO_ORDER test_top_5   ZERO_ROWS test_legacy_plan
  policy      : FAIL (1 regression(s) > --sql-max-regressions 0)
```

## What `sql_eval.assert_match` handles

- Reordered and renamed columns (`SELECT b, a` matches `SELECT a, b`)
- Approximate float tolerance (`rel_tol=1e-5`, `abs_tol=1e-12`) while keeping exact `INT64` integers above `2^53` distinct
- Tied rows under `ORDER BY` and outermost-only order checking
- Duplicate positional columns (`SELECT a, a`) preserved cleanly
- Optional `extra_columns="tolerate"` when agent projections include extra context columns
- Read-only refusal on `DROP`, `DELETE`, `INSERT`, `UPDATE`, and stacked statements before execution
- Row-cap protection (`DEFAULT_ROW_CAP`) so accidental Cartesian joins fail as `PRED_ROW_CAP_EXCEEDED` instead of exhausting memory

## CLI Options

| Option | Purpose |
|:--|:--|
| `--sql-db DB` | Local SQLite/DuckDB path or URI (ignored if `sql_eval_connection` is defined). |
| `--sql-save-baseline FILE` | Write per-test verdicts to JSON for future paired comparisons. |
| `--sql-compare FILE` | Compare against a saved baseline and print regressions, Tango CI, and McNemar p-value. |
| `--sql-max-regressions N` | Fail the pytest session if paired regressions against `--sql-compare` exceed `N`. |
| `--sql-audit-golds` | Audit every `gold_sql` with `contextlift`'s 17-class gate (`LIMIT_NO_ORDER`, `ZERO_ROWS`, `TEXT_NUMERIC_SORT`, etc.). |

Need to build `golds.csv` without writing SQL on a blank page? Run `uvx contextlift xray --db your.sqlite` to find live two-answer traps and pick answers in an offline HTML pack.

## License

Apache-2.0.
