"""Tests protecting Google token refresh write-back and deletion against concurrent reauth (#719)."""

from __future__ import annotations

import ast
from pathlib import Path


def test_refresh_writeback_and_delete_check_current_grant():
    src = (Path(__file__).resolve().parents[1] / "account_auth.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "refresh_access_token")
    code = ast.unparse(fn)
    assert "current.refresh_token != real_refresh_token" in code
    assert "current.refresh_token == real_refresh_token" in code
    # Ensure delete_account is guarded by the grant check
    assert "if current is not None and current.refresh_token == real_refresh_token:\n                    owning_store.delete_account(latest.sub)" in src
