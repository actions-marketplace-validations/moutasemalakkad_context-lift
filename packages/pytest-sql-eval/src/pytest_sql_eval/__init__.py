# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""pytest-sql-eval: execution-accurate SQL agent testing powered by contextlift."""
from __future__ import annotations

from .executor import DBAPIExecutor, infer_dialect
from .plugin import GoldCase, SqlEval, SqlEvalResult

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "DBAPIExecutor",
    "GoldCase",
    "SqlEval",
    "SqlEvalResult",
    "infer_dialect",
]
