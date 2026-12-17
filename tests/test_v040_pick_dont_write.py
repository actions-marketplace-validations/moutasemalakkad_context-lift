# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""v0.4.0 ('Pick, don't write') regression suite.

Covers:
1. Three Day-6 hygiene fixes (confirm_holdout_read non-TTY message, dbt-only
   lint local DB auto-detection + skipped live-check note, round CSV replay /
   xray-fork trap-set disclosure / structured --json verdict).
2. gate.py TEXT_NUMERIC_SORT (17th defect class) on GeoNuclearData,
   StudentMathScore, BIRD, exclusions, and DuckDB.
3. contextlift xray (4+1 detectors, top-level comma FK parsing, FAN-OUT >1.05x
   inflation + folding, 0-fork message, --golds audit, Steward round-trip,
   secret redaction, CLI verb grouping).
4. Blinded changed-answer adjudication (review --diff, --floor, --verdict,
   'neither', needs_gold.csv, golds_exhaust.csv, undecided & double-approval
   refusals, and exact BIRD r0->r2, r0->r1, r1->r2 verification).
"""
from __future__ import annotations

import csv
import io
import json
import pathlib
import sqlite3

import pytest

from context_lift import cli
from context_lift.backends_db import make_executor
from context_lift.compare import compare
from context_lift.confirm import confirm_holdout_read
from context_lift.gate import TEXT_NUMERIC_SORT, gate_one
from context_lift.review import COLUMN_ORDER
from context_lift.xray import (
    KIND_CASE_DEAD_ENUM,
    KIND_CROSS_LAYER_CONFLICT,
    KIND_FAN_OUT_JOIN,
    KIND_NUMBER_STORED_AS_TEXT,
    KIND_ORPHAN_JOIN,
    ZERO_FORKS_MESSAGE,
    parse_foreign_keys_from_ddl,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. Three Day-6 hygiene fixes
# ---------------------------------------------------------------------------


def test_day6_confirm_holdout_no_terminal_does_not_suggest_force(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    decision = confirm_holdout_read("prod_ws", 1, ask=lambda _p: "")

    assert not decision.allowed
    assert "no controlling terminal" in decision.reason
    assert "--force" not in decision.reason
    assert "spend them in writing" not in decision.reason
    assert "interactively at a terminal" in decision.reason


def test_day6_lint_dbt_auto_detects_local_db_while_spec_stays_offline(tmp_path, capsys):
    # Case A: --dbt DIR with a local SQLite DB inside DIR auto-detects and catches bad enum.
    dbt_dir = tmp_path / "dbt_proj"
    dbt_dir.mkdir()
    db_file = dbt_dir / "warehouse.sqlite"
    con = sqlite3.connect(db_file)
    con.execute("CREATE TABLE orders (id INT, status TEXT)")
    con.executemany("INSERT INTO orders VALUES (?, ?)", [(1, "active"), (2, "churned")])
    con.commit()
    con.close()

    (dbt_dir / "schema.yml").write_text(
        "version: 2\n"
        "models:\n"
        "  - name: orders\n"
        "    columns:\n"
        "      - name: status\n"
        "        tests:\n"
        "          - accepted_values:\n"
        "              values: ['ACTIVE', 'CHURNED']\n",
        encoding="utf-8",
    )

    rc = cli.main(["lint", "--dbt", str(dbt_dir), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["passed"] is False
    assert any(f["check"] == "invalid enum literal" for f in payload["findings"])
    assert not any("no database (--db)" in s for s in payload["skipped"])

    # Case B: --dbt DIR with NO local DB reports skipped live-value check.
    dbt_empty = tmp_path / "dbt_nodb"
    dbt_empty.mkdir()
    (dbt_empty / "schema.yml").write_text(
        "version: 2\n"
        "models:\n"
        "  - name: orders\n"
        "    columns:\n"
        "      - name: status\n"
        "        description: order status\n",
        encoding="utf-8",
    )
    rc_empty = cli.main(["lint", "--dbt", str(dbt_empty), "--json"])
    payload_empty = json.loads(capsys.readouterr().out)
    assert rc_empty == 0
    assert any("invalid enum literal: no database (--db)" in s for s in payload_empty["skipped"])

    # Case C: --spec passed without --db does NOT auto-detect DB and reports skipped note.
    spec_dir = dbt_dir / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"table": "orders", "columns": [{"name": "status", "type": "TEXT"}]}),
        encoding="utf-8",
    )
    (spec_dir / "rules" / "00-orders.md").write_text(
        "- \"Active\" -> orders.status = 'ACTIVE'\n",
        encoding="utf-8",
    )
    rc_spec = cli.main(["lint", "--spec", str(spec_dir), "--dbt", str(dbt_dir), "--json"])
    payload_spec = json.loads(capsys.readouterr().out)
    assert rc_spec == 0
    assert any("invalid enum literal: no database (--db)" in s for s in payload_spec["skipped"])


def test_day6_round_replayed_csv_trap_set_disclosure_and_structured_json(tmp_path, capsys):
    db_file = tmp_path / "shop.sqlite"
    con = sqlite3.connect(db_file)
    con.execute("CREATE TABLE items (id INT, val TEXT)")
    con.executemany("INSERT INTO items VALUES (?, ?)", [(1, "998"), (2, "1660")])
    con.commit()
    con.close()

    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "schema" / "items.json").write_text(
        json.dumps({"table": "items", "columns": [{"name": "id", "type": "INT"}, {"name": "val", "type": "TEXT"}]}),
        encoding="utf-8",
    )
    (spec_dir / "rules" / "00-items.md").write_text(
        "- \"Max Val\" -> CAST(items.val AS REAL) when computing maximum\n",
        encoding="utf-8",
    )

    # 40 golds with source=xray-fork -> 12 held out (>= 12 needed at --target-lift 50), all fixed -> REAL GAIN.
    golds_path = tmp_path / "golds.csv"
    ctrl_path = tmp_path / "ctrl.csv"
    treat_path = tmp_path / "treat.csv"
    with (
        golds_path.open("w", newline="", encoding="utf-8") as gf,
        ctrl_path.open("w", newline="", encoding="utf-8") as cf,
        treat_path.open("w", newline="", encoding="utf-8") as tf,
    ):
        gw = csv.writer(gf)
        cw = csv.writer(cf)
        tw = csv.writer(tf)
        gw.writerow(["id", "question", "gold_sql", "source"])
        cw.writerow(["id", "question", "gold_sql", "pred_sql"])
        tw.writerow(["id", "question", "gold_sql", "pred_sql"])
        for i in range(1, 41):
            qid = f"q{i:02d}"
            q = f"What is max val plus {i}?"
            gsql = f"SELECT MAX(CAST(val AS REAL)) + {i} FROM items"
            gw.writerow([qid, q, gsql, "xray-fork:reviewed"])
            cw.writerow([qid, q, gsql, "SELECT MAX(val) FROM items"])
            tw.writerow([qid, q, gsql, f"SELECT MAX(CAST(items.val AS REAL)) + {i} AS res FROM items"])

    rc = cli.main([
        "round",
        "--db", str(db_file),
        "--spec", str(spec_dir),
        "--golds", str(golds_path),
        "--predictions-control", str(ctrl_path),
        "--predictions-treatment", str(treat_path),
        "--target-lift", "50",
        "--json",
    ])
    out_raw = capsys.readouterr().out
    assert rc == 0, out_raw
    payload = json.loads(out_raw)
    assert "verdict" in payload
    assert payload["verdict"]["word"] == "REAL GAIN"
    assert payload["verdict"]["replayed_csv"] is True
    assert payload["verdict"]["trap_set_golds"] == 40
    assert "(replayed CSV predictions, no model run)" in payload["output"]
    assert "trap-set lift, not workload lift" in payload["output"]


# ---------------------------------------------------------------------------
# 2. gate.py TEXT_NUMERIC_SORT (17th defect class)
# ---------------------------------------------------------------------------


def test_gate_text_numeric_sort_real_fixtures():
    # GeoNuclearData: rows 15, 23, 24 flagged with '998' vs '1660'.
    geo_db = REPO_ROOT / "examples" / "kaggledbqa" / "GeoNuclearData.sqlite"
    geo_json = REPO_ROOT / "examples" / "kaggledbqa" / "GeoNuclearData.json"
    ex_geo = make_executor(str(geo_db), timeout_seconds=30)
    geo_rows = json.loads(geo_json.read_text(encoding="utf-8"))
    geo_hits = {}
    for idx, row in enumerate(geo_rows):
        finding = gate_one(f"geo_{idx}", row["query"], ex_geo, question=row["question"])
        if TEXT_NUMERIC_SORT in finding.defects:
            geo_hits[idx] = finding.detail
    assert sorted(geo_hits) == [15, 23, 24]
    for idx, detail in geo_hits.items():
        assert "'998'" in detail and "'1660'" in detail, f"row {idx}: {detail}"

    # StudentMathScore (28 golds): 0 false positives.
    sms_db = REPO_ROOT / "examples" / "kaggledbqa" / "StudentMathScore.sqlite"
    sms_json = REPO_ROOT / "examples" / "kaggledbqa" / "StudentMathScore.json"
    ex_sms = make_executor(str(sms_db), timeout_seconds=30)
    sms_rows = json.loads(sms_json.read_text(encoding="utf-8"))
    assert len(sms_rows) == 28
    sms_hits = [
        idx for idx, row in enumerate(sms_rows)
        if TEXT_NUMERIC_SORT in gate_one(f"sms_{idx}", row["query"], ex_sms, question=row["question"]).defects
    ]
    assert sms_hits == []

    # BIRD (39 golds): 0 false positives.
    bird_dir = REPO_ROOT / "examples" / "bird" / "db"
    bird_execs = {p.stem: make_executor(str(p), timeout_seconds=30) for p in bird_dir.glob("*.sqlite")}
    bird_csv = REPO_ROOT / "examples" / "bird" / "predictions_round0_no_context.csv"
    bird_rows = list(csv.DictReader(bird_csv.open(encoding="utf-8")))
    assert len(bird_rows) == 39
    bird_hits = [
        row["id"] for row in bird_rows
        if TEXT_NUMERIC_SORT in gate_one(row["id"], row["gold_sql"], bird_execs[row["db_id"]], question=row["question"]).defects
    ]
    assert bird_hits == []


def test_gate_text_numeric_sort_exclusions_and_duckdb(tmp_path):
    db_file = tmp_path / "edge.sqlite"
    con = sqlite3.connect(db_file)
    con.execute("CREATE TABLE t (cap TEXT, dt TEXT, code TEXT, grp TEXT)")
    con.executemany(
        "INSERT INTO t VALUES (?, ?, ?, ?)",
        [
            ("998", "2024-01-09", "00123", "a"),
            ("1660", "2024-11-02", "00045", "a"),
            ("10", "2023-05-15", "00999", "b"),
            ("3", "2022-03-01", "00001", "b"),
        ],
    )
    con.commit()
    con.close()

    ex = make_executor(str(db_file), timeout_seconds=30)
    assert TEXT_NUMERIC_SORT in gate_one("bad_max", "SELECT MAX(cap) FROM t", ex).defects
    assert TEXT_NUMERIC_SORT in gate_one("bad_min", "SELECT MIN(t.cap) FROM t", ex).defects
    assert TEXT_NUMERIC_SORT in gate_one("bad_ord", "SELECT grp FROM t ORDER BY cap DESC LIMIT 1", ex).defects
    # Exclusions: CAST, arithmetic, aggregate, ISO dates, zero-padded codes.
    assert TEXT_NUMERIC_SORT not in gate_one("ok_cast", "SELECT MAX(CAST(cap AS REAL)) FROM t", ex).defects
    assert TEXT_NUMERIC_SORT not in gate_one("ok_arith", "SELECT grp FROM t ORDER BY cap + 0 DESC LIMIT 1", ex).defects
    assert TEXT_NUMERIC_SORT not in gate_one("ok_agg", "SELECT grp FROM t GROUP BY grp ORDER BY COUNT(cap) DESC LIMIT 1", ex).defects
    assert TEXT_NUMERIC_SORT not in gate_one("ok_date", "SELECT MAX(dt) FROM t", ex).defects
    assert TEXT_NUMERIC_SORT not in gate_one("ok_code", "SELECT MAX(code) FROM t", ex).defects

    duckdb = pytest.importorskip("duckdb")
    ddb_path = tmp_path / "plants.duckdb"
    dcon = duckdb.connect(str(ddb_path))
    dcon.execute("CREATE TABLE plants (name VARCHAR, capacity VARCHAR, code VARCHAR)")
    dcon.executemany(
        "INSERT INTO plants VALUES (?, ?, ?)",
        [("p1", "998", "00123"), ("p2", "1660", "00045"), ("p3", "10", "00999")],
    )
    dcon.close()
    dex = make_executor(f"duckdb://{ddb_path}", timeout_seconds=30)
    f_bad = gate_one("d1", "SELECT MAX(capacity) FROM plants", dex)
    assert TEXT_NUMERIC_SORT in f_bad.defects
    assert "'998'" in f_bad.detail and "'1660'" in f_bad.detail
    assert TEXT_NUMERIC_SORT not in gate_one("d2", "SELECT MAX(CAST(capacity AS DOUBLE)) FROM plants", dex).defects
    assert TEXT_NUMERIC_SORT not in gate_one("d3", "SELECT MAX(code) FROM plants", dex).defects


# ---------------------------------------------------------------------------
# 3. contextlift xray
# ---------------------------------------------------------------------------


def test_xray_fk_parser_splits_top_level_commas_and_never_crosses_commas():
    ddl = """
    CREATE TABLE orders (
        id INTEGER PRIMARY KEY,
        status TEXT CHECK (status IN ('open', 'closed')),
        customer_id INTEGER NOT NULL REFERENCES customers(id),
        region_id INTEGER,
        CONSTRAINT fk_reg FOREIGN KEY (region_id) REFERENCES regions(reg_id)
    );
    """
    fks = parse_foreign_keys_from_ddl(ddl)
    edges = {(fk.child_table, fk.child_col, fk.parent_table, fk.parent_col) for fk in fks}
    assert edges == {
        ("orders", "customer_id", "customers", "id"),
        ("orders", "region_id", "regions", "reg_id"),
    }
    # Ensure column 1 ('id') or column 2 ('status') NEVER crossed commas to grab customers(id).
    assert all(fk.child_col not in ("id", "status") for fk in fks)


def test_xray_all_detectors_folding_shrinkage_exclusion_and_cross_layer(tmp_path, capsys):
    db_file = tmp_path / "multi.sqlite"
    con = sqlite3.connect(db_file)
    con.executescript(
        """
        CREATE TABLE accounts (
            id INTEGER PRIMARY KEY,
            mrr REAL,
            tax REAL,
            status TEXT,
            score TEXT
        );
        INSERT INTO accounts VALUES
            (1, 100.0, 10.0, 'Active', '998'),
            (2, 200.0, 20.0, 'active', '1660'),
            (3, 500.0, 50.0, 'Closed', '10');

        -- 1:N fan-out that inflates BOTH mrr and tax on accounts (> 1.05x) -> folded into 1 fork.
        CREATE TABLE events (
            id INTEGER PRIMARY KEY,
            account_id INTEGER REFERENCES accounts(id),
            kind TEXT
        );
        INSERT INTO events VALUES
            (1, 1, 'click'), (2, 1, 'view'), (3, 1, 'buy'),
            (4, 2, 'click'), (5, 2, 'buy'),
            (6, 3, 'click'), (7, 3, 'buy'),
            (8, 999, 'orphan');

        -- Inner-join shrinkage only (matches 1 of 3 accounts, 1 row each -> 100 < 800) -> NOT a fan-out fork.
        CREATE TABLE vip (
            id INTEGER PRIMARY KEY,
            account_id INTEGER REFERENCES accounts(id)
        );
        INSERT INTO vip VALUES (1, 1);
        """
    )
    con.commit()
    con.close()

    # Two conflicting semantic layers -> CROSS-LAYER CONFLICT.
    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "schema" / "accounts.json").write_text(
        json.dumps({
            "table": "accounts",
            "columns": [
                {"name": "id", "type": "INTEGER"},
                {"name": "mrr", "type": "REAL"},
                {"name": "status", "type": "TEXT"},
            ],
        }),
        encoding="utf-8",
    )
    (spec_dir / "rules" / "00-finance.md").write_text(
        "- \"Active ARR\" -> SUM(accounts.mrr) * 12 WHERE accounts.status = 'Active'\n",
        encoding="utf-8",
    )
    dbt_dir = tmp_path / "dbt"
    dbt_dir.mkdir()
    (dbt_dir / "semantic_models.yml").write_text(
        "semantic_models:\n"
        "  - name: accounts\n"
        "    model: ref('accounts')\n"
        "    measures:\n"
        "      - name: mrr\n"
        "        agg: sum\n"
        "        expr: mrr\n"
        "metrics:\n"
        "  - name: active_arr\n"
        "    label: Active ARR\n"
        "    type: simple\n"
        "    type_params:\n"
        "      measure: mrr\n",
        encoding="utf-8",
    )

    rc = cli.main([
        "xray",
        "--db", str(db_file),
        "--spec", str(spec_dir),
        "--dbt", str(dbt_dir),
        "--no-write",
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    kinds = {f["kind"] for f in payload["forks"]}
    assert KIND_NUMBER_STORED_AS_TEXT in kinds
    assert KIND_FAN_OUT_JOIN in kinds
    assert KIND_ORPHAN_JOIN in kinds
    assert KIND_CASE_DEAD_ENUM in kinds
    assert KIND_CROSS_LAYER_CONFLICT in kinds

    # Multi-measure fan-out on (accounts, events) is folded into ONE fork mentioning both measures,
    # while vip (inner-join shrinkage) is NOT flagged as FAN-OUT JOIN.
    fan_forks = [f for f in payload["forks"] if f["kind"] == KIND_FAN_OUT_JOIN]
    assert len(fan_forks) == 1
    assert fan_forks[0]["table"] == "accounts -> events"
    assert "also inflates" in fan_forks[0]["summary"]


def test_xray_zero_forks_message_and_no_null_disguise_false_positive(tmp_path, capsys):
    # Includes toxicology-like element = 'na' (sodium) to prove no NULL-in-disguise detector exists.
    db_file = tmp_path / "clean.sqlite"
    con = sqlite3.connect(db_file)
    con.execute("CREATE TABLE atom (atom_id INTEGER PRIMARY KEY, element TEXT, mass REAL)")
    con.executemany(
        "INSERT INTO atom VALUES (?, ?, ?)",
        [(1, "na", 22.99), (2, "cl", 35.45), (3, "c", 12.01)],
    )
    con.commit()
    con.close()

    rc = cli.main(["xray", "--db", str(db_file), "--no-write"])
    out = capsys.readouterr().out
    assert rc == 0
    assert ZERO_FORKS_MESSAGE in out


def test_xray_geonucleardata_golds_audit_and_steward_roundtrip(tmp_path, capsys):
    geo_db = REPO_ROOT / "examples" / "kaggledbqa" / "GeoNuclearData.sqlite"
    geo_json = REPO_ROOT / "examples" / "kaggledbqa" / "GeoNuclearData.json"
    forks_csv = tmp_path / "xray" / "forks.csv"

    rc = cli.main([
        "xray",
        "--db", str(geo_db),
        "--golds", str(geo_json),
        "--out", str(forks_csv),
    ])
    out = capsys.readouterr().out
    assert rc == 0
    assert "998" in out and "1,660" in out
    assert "q15" in out and "q23" in out and "q24" in out
    assert forks_csv.is_file()

    with forks_csv.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        assert list(reader.fieldnames or []) == list(COLUMN_ORDER)
        rows = list(reader)
    assert len(rows) >= 1
    assert rows[0]["column" if "column" in rows[0] else "gate_detail"].startswith(KIND_NUMBER_STORED_AS_TEXT)
    assert all(r["source"] == "xray-fork" for r in rows)
    assert all(r["gate_status"] == "" for r in rows)

    # Full unmodified Steward -> import -> finish -> gate round-trip.
    assert cli.main(["review", "--sheet", str(forks_csv), "--html", "--db", str(geo_db)]) == 0
    assert forks_csv.with_name("steward_review.html").is_file()
    decisions_path = tmp_path / "decisions.json"
    decisions_path.write_text(
        json.dumps({
            "schema_version": "1",
            "human_verified_by": "steward@example.com",
            "decisions": [
                {"id": r["id"], "decision": "approve", "business_note": "", "sql_sha256": r["sql_sha256"]}
                for r in rows
            ],
        }),
        encoding="utf-8",
    )
    assert cli.main(["review", "--sheet", str(forks_csv), "--import-decisions", str(decisions_path)]) == 0
    golds_out = tmp_path / "golds.csv"
    assert cli.main(["review", "--sheet", str(forks_csv), "--out", str(golds_out)]) == 0
    with golds_out.open(newline="", encoding="utf-8") as gh:
        finished = list(csv.DictReader(gh))
    assert all(r["source"].startswith("xray-fork") for r in finished)
    capsys.readouterr()

    rc_gate = cli.main(["gate", "--db", str(geo_db), "--golds", str(golds_out)])
    gate_out = capsys.readouterr().out
    assert rc_gate == 0, gate_out


def test_xray_redacts_uri_secrets_and_cli_verb_registration(capsys):
    secret = "SuperSecretPass99"
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["xray", "--db", f"postgresql://user:{secret}@127.0.0.1:1/db", "--no-write"])
    assert secret not in str(excinfo.value)
    assert "[REDACTED]" in str(excinfo.value)
    capsys.readouterr()

    rc = cli.main(["xray", "--db", f"postgresql://user:{secret}@127.0.0.1:1/db", "--no-write", "--json"])
    captured = capsys.readouterr()
    assert rc == 2
    assert secret not in captured.out
    assert secret not in captured.err
    assert "[REDACTED]" in captured.out

    assert len(cli.CORE_VERBS) == 8
    assert "xray" in cli.VERB_GROUPS["build a question set"]
    assert "xray" in cli.HELP_EPILOG
    choices = cli._build_parser(show_all=True)._subparsers._group_actions[0].choices
    assert len(choices) == 62


# ---------------------------------------------------------------------------
# 4. Blinded changed-answer adjudication (review --diff, --floor, --verdict)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ctrl_name,treat_name,exp_changed,exp_lift,exp_p,exp_verdict,exp_safety",
    [
        ("predictions_round0_no_context.csv", "predictions_round2_all_rules.csv", 27, 23.1, 0.0352, "REAL GAIN", "MIXED"),
        ("predictions_round0_no_context.csv", "predictions_round1_top_bucket.csv", 23, 30.8, 0.0005, "REAL GAIN", "SAFE"),
        ("predictions_round1_top_bucket.csv", "predictions_round2_all_rules.csv", 4, -7.7, 0.2500, "UNDERPOWERED", "REGRESSION"),
    ],
)
def test_diff_review_bird_exact_numbers_and_blinding(
    tmp_path,
    capsys,
    ctrl_name,
    treat_name,
    exp_changed,
    exp_lift,
    exp_p,
    exp_verdict,
    exp_safety,
):
    bird_root = REPO_ROOT / "examples" / "bird"
    db_dir = bird_root / "db"
    ctrl_csv = bird_root / ctrl_name
    treat_csv = bird_root / treat_name
    out_dir = tmp_path / "diff_out"

    rc = cli.main([
        "review",
        "--diff", str(ctrl_csv), str(treat_csv),
        "--db", str(db_dir),
        "--out", str(out_dir),
        "--html",
        "--json",
    ])
    assert rc == 0
    prep = json.loads(capsys.readouterr().out)
    assert prep["n_total"] == 39
    assert prep["n_changed"] == exp_changed
    assert prep["n_unchanged"] == 39 - exp_changed

    diff_csv = out_dir / "diff.csv"
    html_file = out_dir / "steward_review.html"
    key_file = out_dir / ".diff_key.json"
    assert diff_csv.is_file() and html_file.is_file() and key_file.is_file()

    # Zero blinding leakage of arm labels in CSV or HTML.
    csv_low = diff_csv.read_text(encoding="utf-8").lower()
    html_low = html_file.read_text(encoding="utf-8").lower()
    assert "control" not in csv_low and "treatment" not in csv_low
    assert "control" not in html_low and "treatment" not in html_low

    # Oracle adjudication simulating a blind steward picking whichever option matches truth.
    execs = {p.stem: make_executor(str(p), timeout_seconds=30) for p in db_dir.glob("*.sqlite")}
    golds_by_id = {
        r["id"]: r
        for r in csv.DictReader((bird_root / "predictions_round0_no_context.csv").open(encoding="utf-8"))
    }
    diff_rows = list(csv.DictReader(diff_csv.open(encoding="utf-8")))
    decisions = []
    for row in diff_rows:
        qid, _slot = row["id"].rsplit("__", 1)
        g = golds_by_id[qid]
        ex = execs[g["db_id"]]
        gr = ex.execute(g["gold_sql"])
        pr = ex.execute(row["gold_sql"]) if row["gold_sql"].strip() else None
        ok = bool(pr and pr.ok and compare(gr, pr, g["gold_sql"]) in ("MATCH", "EMPTY_BOTH"))
        decisions.append({
            "id": row["id"],
            "decision": "approve" if ok else "neither",
            "business_note": "",
            "sql_sha256": row["sql_sha256"],
        })
    dec_path = out_dir / "decisions.json"
    dec_path.write_text(
        json.dumps({"schema_version": "1", "human_verified_by": "steward", "decisions": decisions}),
        encoding="utf-8",
    )

    # Combined --import-decisions + --verdict + --json must suppress import prose cleanly.
    rc2 = cli.main([
        "review",
        "--sheet", str(diff_csv),
        "--import-decisions", str(dec_path),
        "--verdict",
        "--json",
    ])
    assert rc2 == 0
    vres = json.loads(capsys.readouterr().out)
    assert vres["method"] == "ADJUDICATED"
    assert vres["absolute_accuracy_estimated"] is False
    assert vres["verdict"] == exp_verdict
    assert vres["safety"] == exp_safety
    assert round(vres["lift_points"], 1) == exp_lift
    assert round(vres["p_value"], 4) == exp_p
    assert (out_dir / "golds_exhaust.csv").is_file()
    assert (out_dir / "needs_gold.csv").is_file()


def test_diff_review_single_db_floor_neither_and_refusals(tmp_path, capsys):
    db_file = tmp_path / "mini.sqlite"
    con = sqlite3.connect(db_file)
    con.execute("CREATE TABLE sales (id INT, amt INT)")
    con.executemany("INSERT INTO sales VALUES (?, ?)", [(1, 10), (2, 20)])
    con.commit()
    con.close()

    ctrl = tmp_path / "ctrl.csv"
    ctrl_rerun = tmp_path / "ctrl_rerun.csv"
    treat = tmp_path / "treat.csv"
    for path, preds in (
        (ctrl, [("q1", "SELECT 1"), ("q2", "SELECT 10"), ("q3", "SELECT 30")]),
        (ctrl_rerun, [("q1", "SELECT 2"), ("q2", "SELECT 10"), ("q3", "SELECT 30")]),
        (treat, [("q1", "SELECT 30"), ("q2", "SELECT 99"), ("q3", "SELECT 30")]),
    ):
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["id", "question", "pred_sql"])
            for qid, sql in preds:
                w.writerow([qid, f"Question {qid}?", sql])

    out_dir = tmp_path / "diff"
    rc = cli.main([
        "review",
        "--diff", str(ctrl), str(treat),
        "--floor", str(ctrl_rerun),
        "--db", str(db_file),
        "--out", str(out_dir),
        "--json",
    ])
    assert rc == 0
    prep = json.loads(capsys.readouterr().out)
    assert prep["n_total"] == 3
    assert prep["n_changed"] == 2
    assert prep["n_unchanged"] == 1
    assert prep["floor_changed"] == 1

    diff_csv = out_dir / "diff.csv"

    # 1. Undecided sheet refuses with exit 2.
    rc_undec = cli.main(["review", "--sheet", str(diff_csv), "--verdict"])
    capsys.readouterr()
    assert rc_undec == 2

    # 2. Contradictory double-approved pair refuses with exit 2.
    rows = list(csv.DictReader(diff_csv.open(encoding="utf-8")))
    bad_dec = out_dir / "bad_double.json"
    bad_dec.write_text(
        json.dumps({
            "schema_version": "1",
            "human_verified_by": "steward",
            "decisions": [
                {"id": r["id"], "decision": "approve", "business_note": "", "sql_sha256": r["sql_sha256"]}
                for r in rows
            ],
        }),
        encoding="utf-8",
    )
    rc_double = cli.main([
        "review", "--sheet", str(diff_csv),
        "--import-decisions", str(bad_dec),
        "--verdict",
    ])
    capsys.readouterr()
    assert rc_double == 2

    # 3. Valid adjudication: approve q1's 'SELECT 30' (treatment), mark q2 'neither' on both.
    good_decs = []
    for r in rows:
        if r["id"].startswith("q1__") and r["gold_sql"].strip() == "SELECT 30":
            dec = "approve"
        else:
            dec = "neither"
        good_decs.append({"id": r["id"], "decision": dec, "business_note": "", "sql_sha256": r["sql_sha256"]})
    good_dec_path = out_dir / "good.json"
    good_dec_path.write_text(
        json.dumps({"schema_version": "1", "human_verified_by": "steward", "decisions": good_decs}),
        encoding="utf-8",
    )
    # Import separately, then run standalone --verdict.
    assert cli.main(["review", "--sheet", str(diff_csv), "--import-decisions", str(good_dec_path)]) == 0
    capsys.readouterr()

    rc_v = cli.main(["review", "--sheet", str(diff_csv), "--verdict"])
    v_out = capsys.readouterr().out
    assert rc_v == 0
    assert "[ADJUDICATED]" in v_out
    assert "absolute accuracy not estimated" in v_out

    exhaust = list(csv.DictReader((out_dir / "golds_exhaust.csv").open(encoding="utf-8")))
    needs = list(csv.DictReader((out_dir / "needs_gold.csv").open(encoding="utf-8")))
    assert [r["id"] for r in exhaust] == ["q1"]
    assert exhaust[0]["gold_sql"] == "SELECT 30"
    assert [r["id"] for r in needs] == ["q2"]
