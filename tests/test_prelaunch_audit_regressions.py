# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Permanent regression tests for the v0.4.0 pre-launch verification, red-team,
Monte Carlo calibration, and end-to-end dogfooding audit."""
from __future__ import annotations

import csv
import importlib.util
import io
import json
import pathlib
import random
import re
import sqlite3
import tempfile

import pytest

from context_lift import (
    attest,
    bundle,
    ci_formats,
    compiler,
    config,
    csv_safe,
    demo,
    executor,
    gate,
    harness,
    metrics,
    packaged_tools,
    power,
    secret_scan,
    steward_review,
)
from context_lift.cli import main
from context_lift.export import read_spec
from context_lift.mcp_server import CertifiedContextMCPServer
from context_lift.runners import openai_compat

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _write_csv(path: pathlib.Path, header: list[str], rows: list[tuple]) -> pathlib.Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def _make_sqlite(path: pathlib.Path) -> pathlib.Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE orders (id INT, status TEXT, amount REAL)")
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?)",
        [(1, "active", 100.0), (2, "active", 200.0), (3, "past_due", 50.0)],
    )
    con.commit()
    con.close()
    return path


def _make_spec(spec_dir: pathlib.Path) -> pathlib.Path:
    (spec_dir / "rules").mkdir(parents=True, exist_ok=True)
    (spec_dir / "schema").mkdir(parents=True, exist_ok=True)
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({
            "description": "Orders table",
            "columns": {
                "id": {"description": "Order ID", "data_type": "INT64"},
                "status": {"description": "", "data_type": "STRING"},
                "amount": {"description": "Order amount", "data_type": "FLOAT64"},
            },
        }),
        encoding="utf-8",
    )
    (spec_dir / "rules" / "00-core.md").write_text(
        "- \"Active revenue\" -> On `orders` (`status = 'active'`): `SUM(amount)`.\n",
        encoding="utf-8",
    )
    return spec_dir


# ---------------------------------------------------------------------------
# 1. SQL Read-Only Guard & Executor Security (RT-01..RT-04, RT-15)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql,dialect",
    [
        # RT-01: bare CR and Unicode line breaks terminating line comments
        ("-- comment\rDROP TABLE orders", "duckdb"),
        ("-- comment\rDELETE FROM orders", "sqlite"),
        ("# comment\rDROP TABLE orders", "bigquery"),
        ("// comment\rDROP TABLE orders", "snowflake"),
        ("-- comment\u0085DROP TABLE orders", "postgres"),
        ("-- comment\u2028DROP TABLE orders", "postgres"),
        ("-- comment\u2029DROP TABLE orders", "postgres"),
        # RT-02: NUL, zero-width space, control chars outside strings
        ("SELECT pg_read_file\u200b('/etc/passwd')", "postgres"),
        ("SELECT\x00 1; DROP TABLE orders", "sqlite"),
        ("SELECT 1\x01 FROM orders", "duckdb"),
        # RT-03: DuckDB, Snowflake, Databricks, Postgres, SQLite dangerous functions/scans
        ("SELECT * FROM json_execute_serialized_sql('DROP TABLE orders')", "duckdb"),
        ("SELECT * FROM from_substrait(x'00')", "duckdb"),
        ("SELECT * FROM parquet_full_metadata('/etc/passwd')", "duckdb"),
        ("SELECT * FROM postgres_execute('db', 'DROP TABLE x')", "duckdb"),
        ("SELECT * FROM sqlite_scanner('/etc/passwd')", "duckdb"),
        ("SELECT setseed(0.5)", "duckdb"),
        ('SELECT * FROM "/etc/passwd"', "duckdb"),
        ("SELECT * FROM DIRECTORY(@my_stage)", "snowflake"),
        ("SELECT * FROM IDENTIFIER('orders')", "snowflake"),
        ("SELECT * FROM TABLE(@my_stage/file.csv)", "snowflake"),
        ("SELECT BUILD_SCOPED_FILE_URL(@my_stage, 'a.csv')", "snowflake"),
        ("SELECT AI_COMPLETE('model', 'prompt')", "snowflake"),
        ("SELECT * FROM IDENTIFIER('orders')", "databricks"),
        ("SELECT * FROM libsvm.`/etc/passwd`", "databricks"),
        ("SELECT * FROM hudi.`/tmp/t`", "databricks"),
        ("SELECT * FROM iceberg.`/tmp/t`", "databricks"),
        ("SELECT * FROM jdbc.`/tmp/t`", "databricks"),
        ("SELECT ai_forecast('t', 'd', 'y')", "databricks"),
        ("SELECT * FROM cloud_files('/tmp/a', 'json')", "databricks"),
        ("SELECT * FROM pg_user_mapping", "postgres"),
        ("SELECT * FROM pg_subscription", "postgres"),
        ("SELECT * FROM pg_stat_wal_receiver", "postgres"),
        ("SELECT pg_log_backend_memory_contexts(1)", "postgres"),
        ("SELECT pg_export_snapshot()", "postgres"),
        ("SELECT pg_sleep(10)", "postgres"),
        ("SELECT fts3_tokenizer('simple')", "sqlite"),
        ("SELECT edit('x', 'vim')", "sqlite"),
        # RT-04: parenthesized FROM, SELECT INTO, dialect-agnostic triple quotes
        ("SELECT * FROM (orders, pg_authid)", "postgres"),
        ("SELECT * INTO new_tbl FROM orders", "postgres"),
        ("SELECT '''a'; DROP TABLE orders -- '''", None),
        ("WITH c AS (SELECT * FROM pg_authid) SELECT * FROM c", "postgres"),
    ],
)
def test_read_only_violation_blocks_redteam_sql_payloads(sql: str, dialect: str | None):
    reason = executor.read_only_violation(sql, dialect=dialect)
    assert reason is not None, f"expected violation for {dialect!r}: {sql!r}"


def test_read_only_allows_benign_unpivot_into_name_and_bigquery_triple_quotes():
    assert executor.read_only_violation(
        "SELECT * FROM sales UNPIVOT (val FOR col IN (q1, q2))",
        dialect="snowflake",
    ) is None
    assert executor.read_only_violation(
        "SELECT '''hello 'world' ok''' AS s",
        dialect="bigquery",
    ) is None


@pytest.mark.skipif(importlib.util.find_spec("duckdb") is None, reason="duckdb not installed")
def test_duckdb_executor_blocks_cr_comment_drop_live(tmp_path):
    import duckdb
    from context_lift.executor import DuckDBExecutor

    db = tmp_path / "live.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE items (id INT)")
    con.execute("INSERT INTO items VALUES (1)")
    con.close()

    ex = DuckDBExecutor(str(db))
    res = ex.execute("-- comment\rDROP TABLE items")
    assert not res.ok
    assert res.error


def test_postgres_executor_uses_set_transaction_read_only(monkeypatch):
    executed: list[str] = []

    class _FakeCur:
        def execute(self, sql: str, *args, **kwargs):
            executed.append(sql)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def close(self):
            pass

    class _FakeConn:
        autocommit = True

        def rollback(self):
            pass

        def cursor(self):
            return _FakeCur()

    monkeypatch.setattr(executor, "_load_psycopg", lambda: object())
    ex = executor.PostgresExecutor("postgresql://u@localhost:5432/db")
    assert ex._begin_read_only_tx(_FakeConn()) is True
    assert any("SET TRANSACTION READ ONLY" in q for q in executed)
    assert all("BEGIN TRANSACTION" not in q for q in executed)


# ---------------------------------------------------------------------------
# 2. Security Boundaries: Attest, MCP, Config, SSRF, Bundle, CSV, Secrets, Steward
# ---------------------------------------------------------------------------


def test_attestation_hardening_policy_keyring_strict_json_and_certification(tmp_path, monkeypatch):
    # P0-3: max_gate_defects accepted & enforced
    assert "max_gate_defects" in attest.VALID_POLICY_KEYS
    assert attest.validate_policy_config({"max_gate_defects": 0}) == {"max_gate_defects": 0}
    pol_fail = attest.evaluate_policy(
        {"verdict": "REAL GAIN", "lift_points": 20.0, "broke": 0, "gate_defects": 2},
        {"max_gate_defects": 0},
    )
    assert pol_fail["passed"] is False

    # RT-06: invalid key_id rejected
    with pytest.raises(ValueError):
        attest.build_attestation(
            verdict="REAL GAIN", safety="SAFE", control_arm_id="a", treatment_arm_id="b",
            holdout_n=10, sign_key="secret", key_id="bad|id",
        )

    # RT-06: certification_status fails closed on missing/zero holdout or holdout_reads != 1
    doc = attest.build_attestation(
        verdict="REAL GAIN", safety="SAFE", control_arm_id="a", treatment_arm_id="b",
        holdout_n=20, holdout_reads=1, leak_clean=True, lint_clean=True, gate_defects=0,
        sign_key="secret", key_id="k1",
    )
    assert attest.certification_status(doc, arm_matches=True, integrity_ok=True)[0] is True

    bad_reads = json.loads(json.dumps(doc))
    bad_reads["metrics"]["holdout_reads"] = 2
    assert attest.certification_status(bad_reads, arm_matches=True, integrity_ok=True)[0] is False

    missing_leak = json.loads(json.dumps(doc))
    del missing_leak["metrics"]["leak_clean"]
    assert attest.certification_status(missing_leak, arm_matches=True, integrity_ok=True)[0] is False

    # RT-06: null spec_sha256 fails closed when spec exists
    spec = read_spec(_make_spec(tmp_path / "spec"))
    null_hash = json.loads(json.dumps(doc))
    null_hash["hashes"]["spec_sha256"] = None
    assert attest.attestation_spec_match(spec, "b", null_hash)[0] is False

    # RT-06: revoked key_id does NOT fall back to CONTEXTLIFT_SIGN_KEY when CONTEXTLIFT_VERIFY_KEYS is set
    monkeypatch.setenv("CONTEXTLIFT_SIGN_KEY", "secret")
    monkeypatch.setenv("CONTEXTLIFT_VERIFY_KEYS", json.dumps({"k2": "other"}))
    ok_revoked, errs_revoked = attest.verify_attestation(
        doc, require_signature=True,
    )
    assert ok_revoked is False
    assert errs_revoked
    monkeypatch.delenv("CONTEXTLIFT_SIGN_KEY", raising=False)

    # RT-06: malformed CONTEXTLIFT_VERIFY_KEYS env string fails closed
    monkeypatch.setenv("CONTEXTLIFT_VERIFY_KEYS", "{not-valid-json")
    ok_malformed, errs_malformed = attest.verify_attestation(
        doc, require_signature=True,
    )
    assert ok_malformed is False
    assert errs_malformed
    monkeypatch.delenv("CONTEXTLIFT_VERIFY_KEYS", raising=False)

    # RT-06: invalid max_age_seconds returns failure tuple instead of raising
    ok_age, errs_age = attest.verify_attestation(
        doc, sign_key="secret", require_signature=True, max_age_seconds=-5,
    )
    assert ok_age is False
    assert errs_age

    # RT-06: strict JSON loader rejects NaN and duplicate keys
    nan_path = tmp_path / "nan.json"
    nan_path.write_text('{"schema_version": 1, "metrics": {"lift_points": NaN}}', encoding="utf-8")
    ok_nan, errs_nan = attest.verify_attestation(nan_path)
    assert ok_nan is False and errs_nan
    dup_path = tmp_path / "dup.json"
    dup_path.write_text('{"a": 1, "a": 2}', encoding="utf-8")
    ok_dup, errs_dup = attest.verify_attestation(dup_path)
    assert ok_dup is False and errs_dup

    # RT-06: naive timestamp rejected when max_age_seconds is set
    naive_doc = json.loads(json.dumps(doc))
    naive_doc["timestamp"] = "2026-12-26T12:00:00"
    ok_naive, _ = attest.verify_attestation(
        naive_doc, sign_key="secret", max_age_seconds=3600,
    )
    assert ok_naive is False


def test_mcp_server_hardening_unicode_undescribed_columns_and_framing(tmp_path):
    spec_dir = _make_spec(tmp_path / "spec")
    (spec_dir / "rules" / "01-unicode.md").write_text(
        "- \"売上高\" -> On `orders` (`status = 'active'`): `SUM(amount)`.\n",
        encoding="utf-8",
    )
    spec = read_spec(spec_dir)
    srv = CertifiedContextMCPServer(spec)

    # RT-05: extreme limit raises clean ValueError (not OverflowError)
    with pytest.raises(ValueError):
        srv.call_tool("search_schema", {"query": "orders", "limit": 1e999})

    # RT-05: non-string query rejected cleanly
    with pytest.raises(ValueError):
        srv.call_tool("search_schema", {"query": ["orders"]})

    # P1-3: undescribed column `status` from schema/*.json appears in search_schema
    res_col = srv.call_tool("search_schema", {"query": "status"})
    col_names = [
        (c["name"] if isinstance(c, dict) else c)
        for m in res_col["matches"]
        for c in (m.get("columns", {}).keys() if isinstance(m.get("columns"), dict) else m.get("columns", []))
    ]
    assert "status" in col_names

    # P1-3: Unicode metric lookup succeeds
    res_uni = srv.call_tool("get_metric", {"name": "売上高"})
    assert res_uni["matches"], "expected Japanese metric match"

    # RT-05: NaN rejected and malformed Content-Length (underscores / signed / leading zeros) rejected
    for bad_stream in (
        b'Content-Length: 3_9\r\n\r\n{"jsonrpc":"2.0","id":1,"method":"ping"}',
        b'Content-Length: +40\r\n\r\n{"jsonrpc":"2.0","id":1,"method":"ping"}',
        b'Content-Length: 0040\r\n\r\n{"jsonrpc":"2.0","id":1,"method":"ping"}',
        b'Content-Length: 40\r\n',  # EOF before header terminator
    ):
        out_buf = io.BytesIO()
        srv.serve_stdio(io.BytesIO(bad_stream), out_buf)
        # Must terminate cleanly without executing ping
        assert b'"result": {}' not in out_buf.getvalue()

    nan_req = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"search_schema","arguments":{"limit":NaN}}}\n'
    out_nan = io.BytesIO()
    srv.serve_stdio(io.BytesIO(nan_req), out_nan)
    parsed = json.loads(out_nan.getvalue().decode("utf-8"))
    assert "error" in parsed


def test_config_hardening_bounds_max_bytes_recursion_and_runner_case(tmp_path):
    # RT-09: untrusted max_bytes > 1GB refused
    ns = config.argparse.Namespace(max_bytes=None, timeout=None, reps=None)
    with pytest.raises(SystemExit):
        config.apply_config_defaults(ns, {"max_bytes": "100TB"}, explicit_keys=set())

    # RT-09: invalid bounds rejected when loading contextlift.yaml
    for idx, bad_yaml_txt in enumerate((
        "timeout: 0\n",
        "timeout: .inf\n",
        "reps: 0\n",
        "row_cap: -1\n",
        "holdout_share: 1.0\n",
        "target_lift: 0\n",
    )):
        d = tmp_path / f"bad_{idx}"
        d.mkdir()
        (d / "contextlift.yaml").write_text(bad_yaml_txt, encoding="utf-8")
        with pytest.raises(ValueError):
            config.load_project_config(search_dirs=[d])

    # RT-09: deeply nested YAML triggers clean ValueError, not uncaught RecursionError
    bad_yaml = tmp_path / "contextlift.yaml"
    bad_yaml.write_text("[" * 1200 + "]" * 1200, encoding="utf-8")
    with pytest.raises(ValueError):
        config.load_project_config(search_dirs=[tmp_path])


def test_openai_compat_ssrf_userinfo_dns_empty_and_loopback_pricing(monkeypatch, capsys):
    # RT-11: URL userinfo rejected
    with pytest.raises(ValueError):
        openai_compat._validate_base_url("https://user:pass@api.openai.com/v1")

    # RT-11: *.metadata.goog blocked
    with pytest.raises(ValueError):
        openai_compat._validate_base_url("https://sub.metadata.goog/v1")

    # RT-11: empty DNS result fails closed at resolution/pinning time
    with pytest.raises(ValueError):
        openai_compat._resolve_and_validate_host(
            "https://unresolvable.example.invalid/v1",
            resolver=lambda *a, **kw: [],
        )

    # P1-2: loopback unlisted model defaults to $0.00/call
    runner = openai_compat.OpenAICompatRunner(
        model="qwen2.5-coder:32b",
        base_url="http://localhost:11434/v1",
    )
    sheet = runner.cost_sheet(10, 2, 1)
    assert sheet.usd_estimate == 0.0

    # P1-6: cleartext HTTP error must not be rewritten into missing API key hint
    from context_lift.commands.common import _make_runner

    class _Args:
        runner = "openai:gpt-4.1"
        backend = None
        base_url = "http://api.openai.com/v1"
        allow_private_endpoint = False
        model = None
        dialect = "sqlite"
        command = None
        max_turns = 1
        clarifier_cmd = None
        pass_env = None
        runner_version = None
        echo_response = ""
        usd_per_call = None

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy-key")
    capsys.readouterr()
    with pytest.raises(SystemExit):
        _make_runner(_Args(), "round")
    err_txt = capsys.readouterr().err
    assert "OPENAI_API_KEY" not in err_txt
    assert "https" in err_txt.lower()


def test_bundle_diff_review_csv_safe_secret_scan_and_steward_security(tmp_path):
    # RT-07: _safe_run_copy blocks path traversal outside <workspace>/runs/<run_id>
    ws_dir = tmp_path / "ws"
    (ws_dir / "runs" / "r1").mkdir(parents=True)
    outside = ws_dir / "secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")
    with pytest.raises(ValueError):
        bundle._safe_run_copy(ws_dir, "r1", "../../secret.txt")

    # RT-10 & F-18: _holdout_badge escapes HTML and bundle renders dark mode + --runner command
    _v_cls, head_html, body_html = bundle._holdout_badge(
        {
            "verdict": {"word": "REAL GAIN"},
            "n_holdout": 10,
            "holdout_looks": 1,
            "holdout_readings": [
                {"word": "REAL GAIN", "without_text": "<img onerror=1>", "with_text": "90%", "lift_text": "+10"}
            ],
        },
        False,
    )
    escaped = head_html + body_html
    assert "<img" not in escaped and "&lt;img" in escaped
    verdict_html = (ROOT / "docs" / "site" / "verdict.html").read_text(encoding="utf-8")
    assert "@media (prefers-color-scheme: dark)" in verdict_html

    # RT-12: CSV formula neutralization and lossless roundtrip
    for payload in ("|cmd", "\u22121+1", "\u034f=1+1", "\u3164=1+1", "=1+1"):
        guarded = csv_safe.csv_safe_cell(payload)
        assert guarded.startswith("'")
        assert csv_safe.strip_csv_guard(guarded) == payload
    assert csv_safe.strip_csv_guard(csv_safe.csv_safe_cell("'=1+1")) == "'=1+1"

    # RT-08: diff_review neutralizes formula payloads in SQL columns too
    db_diff = _make_sqlite(tmp_path / "diff.db")
    ctrl_diff = _write_csv(
        tmp_path / "ctrl_diff.csv",
        ["id", "question", "pred_sql"],
        [("q1", "=1+1", "=CMD|' /C calc'!A0")],
    )
    treat_diff = _write_csv(
        tmp_path / "treat_diff.csv",
        ["id", "question", "pred_sql"],
        [("q1", "=1+1", "SELECT SUM(amount) FROM orders")],
    )
    diff_dir = tmp_path / "diff_out"
    assert main([
        "review", "--diff", str(ctrl_diff), str(treat_diff),
        "--db", str(db_diff), "--out", str(diff_dir),
    ]) == 0
    raw_diff = (diff_dir / "diff.csv").read_text(encoding="utf-8")
    assert "'=CMD" in raw_diff
    diff_rows = list(csv.DictReader(io.StringIO(raw_diff)))
    assert any(r["gold_sql"].startswith("'=CMD") for r in diff_rows)

    # RT-13: expanded secret patterns catch GitLab, SendGrid, Vault, Groq, Age, JWT, DB URI
    # Construct synthetic tokens by concatenation so git-diff secret scanning stays clean.
    sample_secrets = "\n".join([
        "+token1 = " + "glpat" + "-1234567890abcdefghij",
        "+token2 = " + "SG." + "abcdefghijklmnopqrstuv" + "." + "1234567890abcdefghijklmnopqrstuvwxyz1234567",
        "+token3 = " + "hvs." + "CAESIFakeToken1234567890abcd",
        "+token4 = " + "gsk_" + "1234567890abcdefghijklmnopqrstuvwxyz1234567890abcdef",
        "+token5 = " + "AGE-SECRET-KEY-" + "1QQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQ",
        "+dsn = " + "postgresql://" + "admin:" + "Sup3rS3cretPass" + "@db.example.com:5432/prod",
    ]) + "\n"
    buf = io.StringIO()
    rc_scan = secret_scan.run_scan(
        tmp_path, tmp_path / "no_custom.txt", out=buf, text_fn=lambda _a, _s: sample_secrets,
    )
    assert rc_scan == 1
    assert "Sup3rS3cretPass" not in buf.getvalue()
    assert buf.getvalue().count("[REDACTED_SECRET]") >= 6

    # RT-14: Steward HTML uses SHA-256 CSP (no unsafe-inline in script-src) and rejects empty hash
    html_out = steward_review.render_steward_review_html(
        [{"id": "q1", "question": "Total?", "gold_sql": "SELECT 1"}],
        tmp_path / "steward.html",
    )
    html_text = html_out.read_text(encoding="utf-8")
    assert "script-src 'sha256-" in html_text
    assert "script-src 'unsafe-inline'" not in html_text
    assert "@media (prefers-color-scheme: dark)" in html_text
    assert steward_review._sql_hash_matches("", "SELECT 1") is False


# ---------------------------------------------------------------------------
# 3. Statistical & Scoring Calibration Fixes (S1..S5, S8)
# ---------------------------------------------------------------------------


def test_harness_excludes_empty_and_truncated_golds_unconditionally():
    class _Ex:
        def execute(self, sql: str) -> executor.ExecResult:
            if "EMPTY_GOLD" in sql:
                return executor.ExecResult(rows=[], truncated=False)
            if "TRUNC_GOLD" in sql:
                return executor.ExecResult(rows=[{"x": 1}], truncated=True)
            if "BAD_PRED" in sql:
                return executor.ExecResult(rows=[], error="syntax error")
            if "TRUNC_PRED" in sql:
                return executor.ExecResult(rows=[{"x": 1}] * 5, truncated=True)
            return executor.ExecResult(rows=[{"x": 1}], truncated=False)

    ans = harness._Answers(_Ex(), None)
    for pred_sql, ec in (
        ("SELECT 1", {"q": harness.REFUSED}),
        ("SELECT 1 -- BAD_PRED", None),
        ("SELECT 1 -- TRUNC_PRED", None),
        ("SELECT 1", None),
    ):
        r_empty = harness._evaluate_one(
            ans, ("q", "empty?", "SELECT 1 -- EMPTY_GOLD", pred_sql), None, error_classes=ec,
        )
        assert r_empty.execution_correct is None
        assert r_empty.verdict in (harness.GOLD_EMPTY, "EMPTY_BOTH")

        r_trunc = harness._evaluate_one(
            ans, ("q", "trunc?", "SELECT 1 -- TRUNC_GOLD", pred_sql), None, error_classes=ec,
        )
        assert r_trunc.execution_correct is None
        assert r_trunc.verdict == harness.ROW_CAP_HIT


def test_statistical_calibrations_sign_flip_clustered_kappa_power_and_degenerate():
    # S3: cluster_sign_flip_p is permutation-invariant for n > 18
    diffs = [0.33, -0.33, 0.67, 0.33, -0.67, 1.0, 0.33, -0.33, 0.33, 0.67] * 3
    p_orig = metrics.cluster_sign_flip_p(diffs)
    rng = random.Random(42)
    shuffled = list(diffs)
    rng.shuffle(shuffled)
    assert metrics.cluster_sign_flip_p(shuffled) == p_orig

    # S3: cluster_paired_interval on [1/3]*6 excludes 0 without degenerate zero-width collapse
    lo6, hi6 = metrics.cluster_paired_interval([1 / 3] * 6)
    assert lo6 > 0.0 and hi6 > 1 / 3 and lo6 < 1 / 3

    # S4: clustered_proportion monotonicity across 0/50 -> 1/50 -> 5/50
    p0 = metrics.clustered_proportion([0] * 10, [5] * 10)
    p1 = metrics.clustered_proportion([1] + [0] * 9, [5] * 10)
    p5 = metrics.clustered_proportion([5] + [0] * 9, [5] * 10)
    assert p0.low <= p1.low <= p5.low
    assert p0.high <= p1.high <= p5.high

    # S2: profile-likelihood kappa CI does not collapse to width 0 on boundary tables,
    # and Gwet AC1 SE/CI are populated
    agree = steward_review.compute_human_model_agreement(
        [
            {"id": f"q{i}", "keep": "yes", "model_keep": "yes", "source": "reviewed", "human_verified_by": "s"}
            for i in range(15)
        ]
        + [
            {"id": f"r{i}", "keep": "no", "model_keep": "no", "source": "reviewed", "human_verified_by": "s"}
            for i in range(5)
        ]
    )
    assert agree["cohen_kappa_ci"] is not None and agree["cohen_kappa_ci"][0] < 1.0
    assert agree["gwet_ac1_se"] is not None
    assert agree["gwet_ac1_ci"] is not None and agree["gwet_ac1_ci"][0] < 1.0

    # S5: power.can_resolve is monotone over 95..100
    vals = [power.can_resolve(10, t) for t in range(95, 101)]
    assert vals == sorted(vals)

    # S8: _is_degenerate flags multi-column trivial+NULL rows while allowing [(0, 0)]
    assert gate._is_degenerate([(0, None)]) is True
    assert gate._is_degenerate([(None, None)]) is True
    assert gate._is_degenerate([(0, 0)]) is False


# ---------------------------------------------------------------------------
# 4. CLI, SARIF, Round/OTel, Init/X-Ray, Compiler, Lint, Ledger, Site, PyPI
# ---------------------------------------------------------------------------


def test_sarif_refusal_level_and_uri():
    from types import SimpleNamespace

    report = SimpleNamespace(
        findings=[
            SimpleNamespace(
                check="conflict_metric",
                severity="refuse",
                where="orders.md:3 vs dbt.yml:5",
                message="Metric conflict",
            )
        ]
    )
    sarif = ci_formats.lint_to_sarif(report)
    assert sarif["runs"][0]["tool"]["driver"]["informationUri"] == (
        "https://github.com/moutasemalakkad/context-lift"
    )
    assert sarif["runs"][0]["results"][0]["level"] == "error"


def test_round_key_id_safety_otel_verify_drift_and_invalid_ledger(tmp_path, capsys):
    db = _make_sqlite(tmp_path / "shop.db")
    spec = _make_spec(tmp_path / "spec")
    gold_sql = "SELECT SUM(amount) FROM orders WHERE status = 'active'"
    golds = _write_csv(
        tmp_path / "golds.csv",
        ["id", "question", "gold_sql"],
        [(f"q{i:02d}", f"Active sum {i}?", gold_sql) for i in range(1, 31)],
    )
    ctrl = _write_csv(
        tmp_path / "ctrl.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", "SELECT SUM(amount) FROM orders") for i in range(1, 31)],
    )
    treat = _write_csv(
        tmp_path / "treat.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", "SELECT SUM(o.amount) AS rev FROM orders o WHERE o.status = 'active'") for i in range(1, 31)],
    )
    round_json = tmp_path / "round.json"
    att_json = tmp_path / "att.json"
    otel_json = tmp_path / "otel.json"
    ws = tmp_path / "ws"
    rc = main([
        "--workspace", str(ws), "round",
        "--db", str(db), "--spec", str(spec), "--golds", str(golds),
        "--predictions-control", str(ctrl), "--predictions-treatment", str(treat),
        "--target-lift", "50", "--yes", "--budget", "0",
        "--sign-key", "k-secret", "--key-id", "prod-2026-q4",
        "--out", str(round_json), "--attestation-out", str(att_json),
    ])
    assert rc == 0
    att_data = json.loads(att_json.read_text(encoding="utf-8"))
    assert att_data["signature"]["key_id"] == "prod-2026-q4"

    # P1-5: round.json includes safety and export-otel emits SAFE (not UNKNOWN)
    rd = json.loads(round_json.read_text(encoding="utf-8"))
    assert rd["round"]["safety"] == "SAFE"
    assert main(["export-otel", "--input", str(round_json), "--out", str(otel_json)]) == 0
    otel_text = otel_json.read_text(encoding="utf-8")
    assert '"SAFE"' in otel_text and '"UNKNOWN"' not in otel_text

    # P1-7: spec modification after attestation reports drift, not HMAC failure
    (spec / "rules" / "00-core.md").write_text(
        "- \"Active revenue\" -> On `orders` (`status = 'active'`): `SUM(amount)` (edited).\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    rc_v = main([
        "verify-attestation", str(att_json), "--spec", str(spec),
        "--sign-key", "k-secret", "--require-signature", "--json",
    ])
    assert rc_v != 0
    v_out = json.loads(capsys.readouterr().out)
    assert v_out["verified"] is False
    assert "spec" in str(v_out.get("certification_reason", "")).lower()
    assert "hmac" not in str(v_out.get("certification_reason", "")).lower()
    assert any("spec" in e.lower() for e in v_out.get("errors", []))
    assert not any("hmac" in e.lower() for e in v_out.get("errors", []))

    # P2-8: INVALID answer_key_copy round must NOT burn holdout_ledger.json
    ledger = tmp_path / "fresh_ledger.json"
    verbatim = _write_csv(
        tmp_path / "verbatim.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", gold_sql) for i in range(1, 31)],
    )
    rc_inv = main([
        "round", "--db", str(db), "--spec", str(spec), "--golds", str(golds),
        "--predictions-control", str(verbatim), "--predictions-treatment", str(verbatim),
        "--holdout-ledger", str(ledger), "--target-lift", "50", "--yes", "--budget", "0",
    ])
    assert rc_inv == 2
    assert not ledger.exists() or json.loads(ledger.read_text(encoding="utf-8")).get("questions", {}) == {}


def test_init_xray_lint_compiler_estate_shape_and_demo_fixes(tmp_path, capsys):
    db = _make_sqlite(tmp_path / "shop.db")
    proj = tmp_path / "proj"
    proj.mkdir()

    # F-08 / P1-1: init writes reps: 1 and immediate xray works without golds.csv
    assert main(["init", "--dir", str(proj), "--db", str(db)]) == 0
    cfg_txt = (proj / "contextlift.yaml").read_text(encoding="utf-8")
    assert re.search(r"^reps:\s*1\b", cfg_txt, re.M)
    capsys.readouterr()
    assert main(["xray", "--db", str(db), "--no-write"]) == 0

    # P2-5: lint does not flag single-quoted snake_case enum literal as unknown column
    spec_dir = _make_spec(tmp_path / "spec_enum")
    (spec_dir / "rules" / "01-enum.md").write_text(
        "- \"Past due\" -> On `orders`: exclude `status = 'past_due'`.\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    rc_lint = main(["lint", "--spec", str(spec_dir), "--db", str(db), "--json"])
    assert rc_lint == 0
    lint_payload = json.loads(capsys.readouterr().out)
    assert not any(
        f.get("code") == "UNKNOWN_COLUMN" and "past_due" in str(f.get("message", ""))
        for f in lint_payload.get("findings", [])
    )

    # P1-4: compiler rewrites compound expressions via CASE WHEN, supports Unicode slug,
    # disambiguates multi-schema dbt-yaml models, and maps ossie data types
    spec_comp = tmp_path / "spec_comp"
    (spec_comp / "rules").mkdir(parents=True)
    (spec_comp / "schema").mkdir(parents=True)
    (spec_comp / "schema" / "sales.orders.json").write_text(
        json.dumps({"description": "Sales orders", "columns": {"mrr_usd": {"description": "MRR", "data_type": "FLOAT64"}, "status": {"description": "Status", "data_type": "STRING"}}}),
        encoding="utf-8",
    )
    (spec_comp / "schema" / "billing.orders.json").write_text(
        json.dumps({"description": "Billing orders", "columns": {"id": {"description": "ID", "data_type": "INT64"}}}),
        encoding="utf-8",
    )
    (spec_comp / "rules" / "00-metrics.md").write_text(
        '- "Active ARR" -> On `sales.orders` (`status = \'active\'`): `SUM(mrr_usd) * 12`.\n'
        '- "売上合計" -> On `sales.orders` (`status = \'active\'`): `SUM(mrr_usd)`.\n',
        encoding="utf-8",
    )
    loaded = read_spec(spec_comp)
    sf_yaml, _ = compiler.compile_spec(loaded, "snowflake-yaml")
    assert "CASE WHEN" in sf_yaml and "* 12" in sf_yaml
    assert "FILTER (WHERE" not in sf_yaml.split("active_arr", 1)[1].split("name:", 1)[0]
    dbt_yaml, _ = compiler.compile_spec(loaded, "dbt-yaml")
    assert "sales__orders" in dbt_yaml and "billing__orders" in dbt_yaml
    ossie_yaml, _ = compiler.compile_spec(loaded, "ossie")
    assert "NUMBER" in ossie_yaml and "INTEGER" in ossie_yaml

    # P2-2: estate_shape_tables_of extracts unqualified tables and skips CTEs
    tables = packaged_tools.estate_shape_tables_of(
        "WITH cte_a AS (SELECT id FROM orders) SELECT * FROM cte_a JOIN customers ON cte_a.id = customers.id"
    )
    assert "orders" in tables and "customers" in tables and "cte_a" not in tables

    # F-07 / P2-3: demo round prints --workspace and prepare_demo_bundle resets workspace idempotently
    demo_dir = tmp_path / "demo_ws"
    lines: list[str] = []
    assert demo.run(lines.append, workdir=demo_dir) == 0
    round_lines = [line for line in lines if "contextlift round " in line]
    assert round_lines and "--workspace" in round_lines[0]


def test_site_csp_llms_rewrite_verdict_version_and_pypi_readme():
    # F-04: docs/site/verdict.html matches package __version__ with hardened CSP
    import context_lift

    verdict_html = (ROOT / "docs" / "site" / "verdict.html").read_text(encoding="utf-8")
    assert f"with contextlift {context_lift.__version__}" in verdict_html
    assert "base-uri 'none'" in verdict_html
    steward_html = (ROOT / "docs" / "site" / "steward_review.html").read_text(encoding="utf-8")
    assert "script-src 'sha256-" in steward_html

    # F-03 & F-05: build_site emits strict CSP and absolute links in llms.txt
    spec_mod = importlib.util.spec_from_file_location("build_site", ROOT / "scripts" / "build_site.py")
    assert spec_mod and spec_mod.loader
    mod = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(mod)
    with tempfile.TemporaryDirectory() as td:
        out_dir = pathlib.Path(td)
        assert mod.main(["--out", str(out_dir)]) == 0
        idx_html = (out_dir / "index.html").read_text(encoding="utf-8")
        assert 'http-equiv="Content-Security-Policy"' in idx_html
        llms_out = (out_dir / "llms.txt").read_text(encoding="utf-8")
        assert "(docs/quickstart.md)" not in llms_out
        assert "https://moutasemalakkad.github.io/context-lift/quickstart.html" in llms_out
        assert "https://github.com/moutasemalakkad/context-lift/blob/main/server.json" in llms_out

    # F-13: hatch_pypi_readme rewrites heading fragments and repo manifest links
    src = (ROOT / "scripts" / "hatch_pypi_readme.py").read_text(encoding="utf-8")
    ns: dict[str, object] = {}
    exec(
        re.sub(
            r"from hatchling\.metadata\.plugin\.interface import MetadataHookInterface",
            "class MetadataHookInterface:\n    pass",
            src,
        ),
        ns,
    )
    rw = ns["rewrite_readme_for_pypi"]
    out_md = rw(
        '<a href="#try-it-and-install">Install</a> [Plugin](packages/pytest-sql-eval/README.md) [Action](action.yml)',
        "0.4.0",
    )
    assert 'href="https://github.com/moutasemalakkad/context-lift/blob/v0.4.0/README.md#try-it-and-install"' in out_md
    assert "(https://github.com/moutasemalakkad/context-lift/blob/v0.4.0/packages/pytest-sql-eval/README.md)" in out_md
    assert "(https://github.com/moutasemalakkad/context-lift/blob/v0.4.0/action.yml)" in out_md


def test_release_workflows_stage_sha256sums_and_set_gh_repo():
    """Split release/publish jobs run without actions/checkout and publish via
    pypa/gh-action-pypi-publish: SHA256SUMS must be moved out of packages-dir
    before publish, and GH_REPO must be set for gh release commands."""
    for name in ("release.yml", "release-pytest-sql-eval.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert "GH_REPO: ${{ github.repository }}" in text, name
        mv_pos = text.find("SHA256SUMS SHA256SUMS")
        pub_pos = text.find("pypa/gh-action-pypi-publish@")
        assert mv_pos != -1 and pub_pos != -1 and mv_pos < pub_pos, name
