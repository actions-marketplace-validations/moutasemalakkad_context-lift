# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Blinded changed-answer adjudication (`contextlift review --diff / --verdict`).

Measures paired context lift WITHOUT writing gold SQL up front:

1. Execute two prediction CSVs read-only against a single database or a
   directory of per-`db_id` SQLite/DuckDB databases.
2. Filter strictly to questions whose execution outputs changed under symmetric
   `compare()`. Unchanged answers contribute to the denominator `n` but need no
   human review (and yield no absolute accuracy claim).
3. Deterministically blind and shuffle each changed pair into Option A and
   Option B (`diff.csv` + optional offline `steward_review.html`, zero arm
   labels anywhere in the CSV or HTML) while storing the unblinding map in
   hidden `.diff_key.json` (mode 0600 on POSIX).
4. Optional `--floor CONTROL_RERUN.csv` measures the baseline instability floor
   by running the same symmetric diff between two runs of the control arm.
5. `review --sheet diff.csv --verdict` (standalone or combined with
   `--import-decisions`) unblinds decisions, routes `"neither"` / double-reject
   pairs to `needs_gold.csv`, saves approved winning SQL to `golds_exhaust.csv`,
   refuses undecided or contradictory double-approved pairs, and computes the
   exact paired lift, 95% Tango CI, exact McNemar p-value, and safety badge
   labeled `ADJUDICATED` without estimating absolute accuracy.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import pathlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .ablate import DEFAULT_TARGET_PP, questions_for_target, safety_word
from .backends_db import executor_dialect, make_executor
from .compare import compare
from .csv_safe import csv_safe_row, strip_csv_guard, strip_csv_guard_row
from .executor import DEFAULT_ROW_CAP, DEFAULT_TIMEOUT_SECONDS, ExecResult, is_read_only
from .metrics import mcnemar_exact, paired_difference_interval
from .review import COLUMN_ORDER, NO, YES
from .steward_review import (
    COMMENT_COLUMN,
    compute_sql_sha256,
    render_steward_review_html,
)
from .workspace import redact_uri_secrets

DIFF_KEY_FILENAME = ".diff_key.json"
DEFAULT_BLIND_SEED = "contextlift-diff-v1"
MATCH_VERDICTS = frozenset({"MATCH", "EMPTY_BOTH"})


class DiffReviewError(ValueError):
    """Raised when blinded diff preparation or verdict unblinding must refuse."""


@dataclass
class DiffPrepareResult:
    """Summary of preparing a blinded changed-answer review pack."""

    out_dir: str
    diff_csv: str
    key_path: str
    html_path: str | None
    n_total: int
    n_changed: int
    n_unchanged: int
    floor_changed: int | None = None
    floor_total: int | None = None
    db_label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "out_dir": self.out_dir,
            "diff_csv": self.diff_csv,
            "key_path": self.key_path,
            "html_path": self.html_path,
            "n_total": self.n_total,
            "n_changed": self.n_changed,
            "n_unchanged": self.n_unchanged,
            "floor_changed": self.floor_changed,
            "floor_total": self.floor_total,
            "floor_rate": (
                round(self.floor_changed / self.floor_total, 4)
                if self.floor_changed is not None and self.floor_total
                else None
            ),
            "db": redact_uri_secrets(self.db_label),
        }


@dataclass
class DiffVerdictResult:
    """Exact paired verdict from unblinded changed-answer adjudication."""

    method: str
    verdict: str
    safety: str
    safety_reason: str
    n_total: int
    n_changed: int
    n_unchanged: int
    fixed: int
    broke: int
    neither: int
    lift_points: float
    ci_low_points: float
    ci_high_points: float
    p_value: float
    target_pp: float
    questions_needed: int | None
    fixed_ids: list[str] = field(default_factory=list)
    broke_ids: list[str] = field(default_factory=list)
    neither_ids: list[str] = field(default_factory=list)
    golds_exhaust_path: str = ""
    needs_gold_path: str = ""
    floor_changed: int | None = None
    floor_total: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "verdict": self.verdict,
            "safety": self.safety,
            "safety_reason": self.safety_reason,
            "n_total": self.n_total,
            "n_changed": self.n_changed,
            "n_unchanged": self.n_unchanged,
            "fixed": self.fixed,
            "broke": self.broke,
            "neither": self.neither,
            "lift_points": round(self.lift_points, 4),
            "ci_low_points": round(self.ci_low_points, 4),
            "ci_high_points": round(self.ci_high_points, 4),
            "p_value": round(self.p_value, 6),
            "target_pp": self.target_pp,
            "questions_needed": self.questions_needed,
            "absolute_accuracy_estimated": False,
            "fixed_ids": list(self.fixed_ids),
            "broke_ids": list(self.broke_ids),
            "neither_ids": list(self.neither_ids),
            "golds_exhaust_path": self.golds_exhaust_path,
            "needs_gold_path": self.needs_gold_path,
            "floor_changed": self.floor_changed,
            "floor_total": self.floor_total,
        }


def _read_prediction_rows(path: str | pathlib.Path) -> list[dict[str, str]]:
    p = pathlib.Path(path)
    if not p.is_file():
        raise DiffReviewError(f"predictions CSV does not exist: {p}")
    with p.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        cols = set(reader.fieldnames or [])
        if "id" not in cols or "pred_sql" not in cols:
            raise DiffReviewError(
                f"{p} must contain 'id' and 'pred_sql' columns (found: {sorted(cols)})"
            )
        return [strip_csv_guard_row(dict(r)) for r in reader if (r.get("id") or "").strip()]


class _DbPool:
    """Lazy read-only executor pool supporting a single DB URI or a per-db_id directory."""

    def __init__(
        self,
        db: str,
        *,
        timeout: float | None = None,
        row_cap: int = DEFAULT_ROW_CAP,
        db_role: str | None = None,
    ) -> None:
        self._db = db
        self._db_path = pathlib.Path(db)
        self._is_dir = self._db_path.is_dir()
        self._timeout = (
            None
            if timeout == 0
            else (timeout if timeout is not None else DEFAULT_TIMEOUT_SECONDS)
        )
        self._row_cap = row_cap
        self._db_role = db_role
        self._cache: dict[str, Any] = {}

    def _resolve_dir_db(self, db_id: str) -> str:
        if not db_id:
            raise DiffReviewError(
                f"--db {self._db} is a directory, so prediction rows must carry a non-empty 'db_id' column"
            )
        candidates = (
            self._db_path / f"{db_id}.sqlite",
            self._db_path / f"{db_id}.sqlite3",
            self._db_path / f"{db_id}.db",
            self._db_path / f"{db_id}.duckdb",
            self._db_path / f"{db_id}.ddb",
            self._db_path / db_id / f"{db_id}.sqlite",
            self._db_path / db_id / f"{db_id}.sqlite3",
            self._db_path / db_id / f"{db_id}.db",
            self._db_path / db_id / f"{db_id}.duckdb",
        )
        for cand in candidates:
            if cand.is_file():
                if cand.suffix.lower() in (".duckdb", ".ddb"):
                    return f"duckdb://{cand}"
                return str(cand)
        raise DiffReviewError(
            f"no SQLite or DuckDB database found for db_id={db_id!r} inside {self._db}"
        )

    def get(self, db_id: str = ""):
        key = db_id if self._is_dir else "__single__"
        if key not in self._cache:
            target = self._resolve_dir_db(db_id) if self._is_dir else self._db
            self._cache[key] = make_executor(
                target,
                timeout_seconds=self._timeout,
                row_cap=self._row_cap,
                db_role=self._db_role,
            )
        return self._cache[key]

    def close(self) -> None:
        for ex in self._cache.values():
            close = getattr(ex, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        self._cache.clear()


def _exec_safe(executor, sql: str) -> ExecResult:
    cleaned = (sql or "").strip()
    if not cleaned:
        return ExecResult(ok=False, rows=[], error="empty SQL")
    dialect = executor_dialect(executor)
    if not is_read_only(cleaned, dialect=dialect):
        return ExecResult(ok=False, rows=[], error="refused: non-read-only SQL")
    return executor.execute(cleaned)


def _answers_equal_symmetric(
    res1: ExecResult,
    sql1: str,
    res2: ExecResult,
    sql2: str,
) -> bool:
    """True iff two execution results are equivalent under symmetric compare()."""
    if not res1.ok and not res2.ok:
        return True
    if res1.ok != res2.ok:
        return False
    v12 = compare(res1, res2, sql1)
    if v12 not in MATCH_VERDICTS:
        return False
    v21 = compare(res2, res1, sql2)
    return v21 in MATCH_VERDICTS


def _blind_slot_is_treatment(question_id: str, seed: str = DEFAULT_BLIND_SEED) -> bool:
    digest = hashlib.sha256(f"{seed}:{question_id}".encode("utf-8")).digest()
    return bool(digest[0] & 1)


def _write_key_file(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def prepare_diff(
    control_csv: str | pathlib.Path,
    treatment_csv: str | pathlib.Path,
    *,
    db: str,
    out_dir: str | pathlib.Path = "diff_review",
    floor_csv: str | pathlib.Path | None = None,
    render_html: bool = False,
    seed: str = DEFAULT_BLIND_SEED,
    timeout: float | None = None,
    row_cap: int = DEFAULT_ROW_CAP,
    db_role: str | None = None,
) -> DiffPrepareResult:
    """Execute both prediction CSVs read-only, filter to changed answers via
    symmetric compare(), and write blinded `diff.csv` + hidden `.diff_key.json`."""
    ctrl_rows = _read_prediction_rows(control_csv)
    treat_rows = _read_prediction_rows(treatment_csv)
    ctrl_by_id = {(r.get("id") or "").strip(): r for r in ctrl_rows}
    treat_by_id = {(r.get("id") or "").strip(): r for r in treat_rows}

    common_ids = [
        (r.get("id") or "").strip()
        for r in ctrl_rows
        if (r.get("id") or "").strip() in treat_by_id
    ]
    if not common_ids:
        raise DiffReviewError(
            "no overlapping question IDs between the two prediction CSVs"
        )

    floor_by_id: dict[str, dict[str, str]] | None = None
    if floor_csv is not None:
        floor_rows = _read_prediction_rows(floor_csv)
        floor_by_id = {(r.get("id") or "").strip(): r for r in floor_rows}

    out_root = pathlib.Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    diff_csv_path = out_root / "diff.csv"
    key_path = out_root / DIFF_KEY_FILENAME

    pool = _DbPool(db, timeout=timeout, row_cap=row_cap, db_role=db_role)
    pairs_key: dict[str, dict[str, Any]] = {}
    diff_sheet_rows: list[dict[str, str]] = []
    previews: dict[str, list[dict[str, Any]]] = {}
    n_unchanged = 0
    floor_changed: int | None = 0 if floor_by_id is not None else None
    floor_total: int | None = 0 if floor_by_id is not None else None

    try:
        for qid in common_ids:
            c_row = ctrl_by_id[qid]
            t_row = treat_by_id[qid]
            question = (c_row.get("question") or t_row.get("question") or "").strip()
            db_id = (c_row.get("db_id") or t_row.get("db_id") or "").strip()
            c_sql = (c_row.get("pred_sql") or "").strip()
            t_sql = (t_row.get("pred_sql") or "").strip()

            executor = pool.get(db_id)
            c_res = _exec_safe(executor, c_sql)
            t_res = _exec_safe(executor, t_sql)

            if floor_by_id is not None and qid in floor_by_id:
                assert floor_changed is not None and floor_total is not None
                floor_total += 1
                f_sql = (floor_by_id[qid].get("pred_sql") or "").strip()
                f_res = _exec_safe(executor, f_sql)
                if not _answers_equal_symmetric(c_res, c_sql, f_res, f_sql):
                    floor_changed += 1

            if _answers_equal_symmetric(c_res, c_sql, t_res, t_sql):
                n_unchanged += 1
                continue

            a_is_treat = _blind_slot_is_treatment(qid, seed=seed)
            if a_is_treat:
                arm_a, sql_a, res_a = "treatment", t_sql, t_res
                arm_b, sql_b, res_b = "control", c_sql, c_res
            else:
                arm_a, sql_a, res_a = "control", c_sql, c_res
                arm_b, sql_b, res_b = "treatment", t_sql, t_res

            sha_a = compute_sql_sha256(sql_a)
            sha_b = compute_sql_sha256(sql_b)
            pairs_key[qid] = {
                "question": question,
                "db_id": db_id,
                "A": arm_a,
                "B": arm_b,
                "sql_a": sql_a,
                "sql_b": sql_b,
                "sql_a_sha256": sha_a,
                "sql_b_sha256": sha_b,
                "ok_a": bool(res_a.ok),
                "ok_b": bool(res_b.ok),
            }

            for slot, slot_sql, slot_res, slot_sha in (
                ("A", sql_a, res_a, sha_a),
                ("B", sql_b, res_b, sha_b),
            ):
                row_id = f"{qid}__{slot}"
                row = {col: "" for col in COLUMN_ORDER}
                row["id"] = row_id
                row["question"] = f"[Option {slot}] {question}" if question else f"[Option {slot}] {qid}"
                row["gold_sql"] = slot_sql
                row["gate_status"] = "" if slot_res.ok else "EXEC_FAIL"
                row["gate_detail"] = (
                    f"Blinded pair {qid}: Option {slot} of 2"
                    if slot_res.ok
                    else f"Blinded pair {qid}: Option {slot} failed to execute ({slot_res.error})"
                )
                row["table"] = db_id
                row["source"] = "diff-blind"
                row["sql_sha256"] = slot_sha
                diff_sheet_rows.append(row)
                if slot_res.ok and slot_res.rows:
                    previews[row_id] = list(slot_res.rows[:5])
    finally:
        pool.close()

    with diff_csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(COLUMN_ORDER))
        writer.writeheader()
        for row in diff_sheet_rows:
            writer.writerow(csv_safe_row(row, skip_columns=("gold_sql",)))

    key_payload = {
        "schema_version": "1",
        "seed": seed,
        "n_total": len(common_ids),
        "n_changed": len(pairs_key),
        "n_unchanged": n_unchanged,
        "floor_changed": floor_changed,
        "floor_total": floor_total,
        "pairs": pairs_key,
    }
    _write_key_file(key_path, key_payload)

    html_path: str | None = None
    if render_html:
        page = render_steward_review_html(
            diff_sheet_rows,
            out_root / "steward_review.html",
            title="Blinded Changed-Answer Review Pack",
            previews=previews,
            pre_filtered=True,
        )
        html_path = str(page)

    return DiffPrepareResult(
        out_dir=str(out_root),
        diff_csv=str(diff_csv_path),
        key_path=str(key_path),
        html_path=html_path,
        n_total=len(common_ids),
        n_changed=len(pairs_key),
        n_unchanged=n_unchanged,
        floor_changed=floor_changed,
        floor_total=floor_total,
        db_label=str(db),
    )


def compute_diff_verdict(
    sheet_path: str | pathlib.Path,
    *,
    target_pp: float = DEFAULT_TARGET_PP,
) -> DiffVerdictResult:
    """Unblind decisions in `diff.csv` using hidden `.diff_key.json`, write
    `golds_exhaust.csv` and `needs_gold.csv`, and compute the exact paired
    `ADJUDICATED` verdict without estimating absolute accuracy."""
    sheet = pathlib.Path(sheet_path)
    if not sheet.is_file():
        raise DiffReviewError(f"diff review sheet does not exist: {sheet}")
    key_path = sheet.with_name(DIFF_KEY_FILENAME)
    if not key_path.is_file():
        raise DiffReviewError(
            f"unblinding key {key_path} not found beside {sheet}; "
            "run `contextlift review --diff CONTROL.csv TREATMENT.csv --db DB` first"
        )
    key_data = json.loads(key_path.read_text(encoding="utf-8"))
    pairs: dict[str, dict[str, Any]] = key_data.get("pairs") or {}
    n_total = int(key_data.get("n_total") or 0)
    n_unchanged = int(key_data.get("n_unchanged") or 0)
    n_changed = len(pairs)
    floor_changed = key_data.get("floor_changed")
    floor_total = key_data.get("floor_total")

    with sheet.open(newline="", encoding="utf-8") as handle:
        rows = [strip_csv_guard_row(dict(r)) for r in csv.DictReader(handle)]
    by_id = {(r.get("id") or "").strip(): r for r in rows}

    undecided: list[str] = []
    double_approved: list[str] = []
    tampered: list[str] = []
    fixed_ids: list[str] = []
    broke_ids: list[str] = []
    neither_ids: list[str] = []
    exhaust_rows: list[dict[str, str]] = []
    needs_gold_rows: list[dict[str, str]] = []

    for qid, meta in pairs.items():
        row_a = by_id.get(f"{qid}__A")
        row_b = by_id.get(f"{qid}__B")
        if row_a is None or row_b is None:
            undecided.append(qid)
            continue

        # Verify blinded SQL was not silently tampered with.
        if compute_sql_sha256(row_a.get("gold_sql") or "") != meta.get("sql_a_sha256"):
            tampered.append(f"{qid}__A")
            continue
        if compute_sql_sha256(row_b.get("gold_sql") or "") != meta.get("sql_b_sha256"):
            tampered.append(f"{qid}__B")
            continue

        keep_a = (row_a.get("keep") or "").strip().lower()
        keep_b = (row_b.get("keep") or "").strip().lower()
        reason_a = (row_a.get("reason") or "").strip().lower()
        reason_b = (row_b.get("reason") or "").strip().lower()

        a_yes = keep_a in YES or keep_a in ("approve", "approved")
        b_yes = keep_b in YES or keep_b in ("approve", "approved")
        a_no = keep_a in NO or keep_a in ("neither", "wrong_definition", "not_a_question") or reason_a == "neither"
        b_no = keep_b in NO or keep_b in ("neither", "wrong_definition", "not_a_question") or reason_b == "neither"

        if a_yes and b_yes:
            double_approved.append(qid)
            continue
        if not (a_yes or a_no) or not (b_yes or b_no):
            undecided.append(qid)
            continue

        question = str(meta.get("question") or "")
        db_id = str(meta.get("db_id") or "")
        if a_yes and not b_yes:
            winner_arm = str(meta.get("A") or "")
            winner_sql = str(meta.get("sql_a") or "")
        elif b_yes and not a_yes:
            winner_arm = str(meta.get("B") or "")
            winner_sql = str(meta.get("sql_b") or "")
        else:
            winner_arm = "neither"
            winner_sql = ""

        if winner_arm == "treatment":
            fixed_ids.append(qid)
            exhaust_rows.append({
                "id": qid,
                "question": question,
                "gold_sql": winner_sql,
                "table": db_id,
                "source": "diff-adjudicated",
            })
        elif winner_arm == "control":
            broke_ids.append(qid)
            exhaust_rows.append({
                "id": qid,
                "question": question,
                "gold_sql": winner_sql,
                "table": db_id,
                "source": "diff-adjudicated",
            })
        else:
            neither_ids.append(qid)
            notes = [
                strip_csv_guard(r.get(COMMENT_COLUMN) or "").strip()
                for r in (row_a, row_b)
                if strip_csv_guard(r.get(COMMENT_COLUMN) or "").strip()
            ]
            needs_gold_rows.append({
                "id": qid,
                "question": question,
                "table": db_id,
                "option_a_sql": str(meta.get("sql_a") or ""),
                "option_b_sql": str(meta.get("sql_b") or ""),
                "comment": "; ".join(dict.fromkeys(notes)),
            })

    if tampered:
        raise DiffReviewError(
            f"diff verdict refused: SQL changed after blinding for {', '.join(tampered[:5])}"
        )
    if double_approved:
        shown = ", ".join(double_approved[:5])
        more = f" and {len(double_approved) - 5} more" if len(double_approved) > 5 else ""
        raise DiffReviewError(
            f"diff verdict refused: contradictory double-approved pair(s) ({shown}{more}); "
            "approve at most one option per question, or mark both rejected/neither"
        )
    if undecided:
        shown = ", ".join(undecided[:5])
        more = f" and {len(undecided) - 5} more" if len(undecided) > 5 else ""
        raise DiffReviewError(
            f"diff verdict refused: {len(undecided)} pair(s) still undecided ({shown}{more}); "
            "decide both Option A and Option B for every changed question first"
        )

    golds_exhaust_path = sheet.with_name("golds_exhaust.csv")
    with golds_exhaust_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["id", "question", "gold_sql", "table", "source"]
        )
        writer.writeheader()
        for row in exhaust_rows:
            writer.writerow(csv_safe_row(row, skip_columns=("gold_sql",)))

    needs_gold_path = sheet.with_name("needs_gold.csv")
    with needs_gold_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["id", "question", "table", "option_a_sql", "option_b_sql", "comment"],
        )
        writer.writeheader()
        for row in needs_gold_rows:
            writer.writerow(
                csv_safe_row(row, skip_columns=("option_a_sql", "option_b_sql"))
            )

    c = len(fixed_ids)
    b = len(broke_ids)
    neither_count = len(neither_ids)
    lift = ((c - b) / n_total) if n_total else 0.0
    ci_low, ci_high = paired_difference_interval(b, c, n_total)
    mc = mcnemar_exact(b, c)
    needed = questions_for_target(target_pp)

    if (b + c) > 0 and mc.p_value < 0.05 and lift != 0.0:
        verdict_word = "REAL GAIN" if lift > 0 else "REAL LOSS"
    elif needed and n_total < needed:
        verdict_word = "UNDERPOWERED"
    elif (b + c) == 0:
        verdict_word = "NO CHANGE"
    else:
        verdict_word = "NOT PROVEN"

    s_word, s_reason = safety_word(c, b, None, n_total, half="adjudicated")

    return DiffVerdictResult(
        method="ADJUDICATED",
        verdict=verdict_word,
        safety=s_word,
        safety_reason=s_reason,
        n_total=n_total,
        n_changed=n_changed,
        n_unchanged=n_unchanged,
        fixed=c,
        broke=b,
        neither=neither_count,
        lift_points=lift * 100.0,
        ci_low_points=ci_low * 100.0,
        ci_high_points=ci_high * 100.0,
        p_value=mc.p_value,
        target_pp=target_pp,
        questions_needed=needed,
        fixed_ids=fixed_ids,
        broke_ids=broke_ids,
        neither_ids=neither_ids,
        golds_exhaust_path=str(golds_exhaust_path),
        needs_gold_path=str(needs_gold_path),
        floor_changed=floor_changed,
        floor_total=floor_total,
    )


def format_diff_prepare(res: DiffPrepareResult) -> str:
    lines = [
        f"diff review pack -> {res.diff_csv}  "
        f"({res.n_changed} changed of {res.n_total} questions; {res.n_unchanged} unchanged skipped)"
    ]
    if res.floor_changed is not None and res.floor_total:
        pct = (res.floor_changed / res.floor_total) * 100.0
        lines.append(
            f"  noise floor (--floor): {res.floor_changed} of {res.floor_total} "
            f"({pct:.1f}%) changed on repeated control runs"
        )
    if res.html_path:
        lines.append(
            f"  blinded steward pack -> {res.html_path}  "
            "(Option A vs Option B, zero arm labels; saves decisions.json)"
        )
    lines.append(
        f"  next: contextlift review --sheet {res.diff_csv} --import-decisions decisions.json --verdict"
    )
    return "\n".join(lines)


def format_diff_verdict(res: DiffVerdictResult) -> str:
    lines = [
        f"verdict: {res.verdict}  [ADJUDICATED]",
        f"  paired lift: {res.lift_points:+.1f} points "
        f"[{res.ci_low_points:+.1f}, {res.ci_high_points:+.1f}] "
        f"(exact McNemar p = {res.p_value:.4f}; n = {res.n_total})",
        f"  safety: {res.safety}  ({res.safety_reason})",
        f"  adjudicated: {res.n_changed} changed ({res.fixed} fixed, {res.broke} broke, "
        f"{res.neither} neither) + {res.n_unchanged} unchanged (absolute accuracy not estimated)",
    ]
    if res.broke_ids:
        lines.append("  broke: " + ", ".join(res.broke_ids))
    if res.floor_changed is not None and res.floor_total:
        pct = (res.floor_changed / res.floor_total) * 100.0
        lines.append(
            f"  noise floor: {res.floor_changed} of {res.floor_total} ({pct:.1f}%) "
            "changed on repeated control runs"
        )
    if res.verdict == "UNDERPOWERED" and res.questions_needed:
        lines.append(
            f"  about {res.questions_needed} questions needed to resolve a "
            f"{res.target_pp:.0f}-point shift"
        )
    lines.append(f"  wrote {res.golds_exhaust_path} ({res.fixed + res.broke} approved gold(s))")
    lines.append(f"  wrote {res.needs_gold_path} ({res.neither} neither/unanswered pair(s))")
    return "\n".join(lines)
