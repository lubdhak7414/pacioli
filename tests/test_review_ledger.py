"""Regression tests: proposals, the ledger guard and undo."""

import aiosqlite
import pytest
from openpyxl import load_workbook

import db
import ledger_engine
import test_api
from models import CellAction, Proposal

client = test_api.client  # reuse the API fixture


def _insert(row, debit, credit, account="1010", desc="Test"):
    return {
        "operation": "insert_row", "sheet": "GeneralLedger", "row_index": row,
        "values": ["2026-01-05", "TXN-9", desc, account, "Cash", debit, credit, 0],
        "context": "Debit" if debit else "Credit",
    }


def _pair(amount, desc="Test"):
    return [_insert(3, amount, 0, desc=desc), _insert(4, 0, amount, desc=desc)]


def _cell(ref, value):
    return {"operation": "write_cell", "sheet": "GeneralLedger", "cell_ref": ref,
            "new_value": value, "context": "edit"}


def _range(start, end, rows):
    return {"operation": "write_range", "sheet": "GeneralLedger", "start_cell": start,
            "end_cell": end, "values_2d": rows}


def _proposal(actions):
    return {"proposal": {
        "summary": "s", "justification": "j",
        "accounting_equation_check": {"balance_confirmed": True},
        "actions": actions,
    }}


def _chat(client, monkeypatch, actions):
    async def mock_call(*args, **kwargs):
        return _proposal(actions)

    monkeypatch.setattr("ai_client.call_model", mock_call)
    return client.post("/api/chat", json={"message": "do it"}).json()


def _approve(client, pid):
    return client.post(f"/api/proposals/{pid}/approve").json()


@pytest.mark.parametrize("actions", [
    [_insert(3, 500, 0), _insert(4, 0, 500, account=None)],
    [_insert(3, 500, 0), _insert(4, 0, 500, account="")],
    [_range("A9", "H10", [["2026-01-05", "T", "d", "9999", "x", 500, 0, 0],
                          ["2026-01-05", "T", "d", "1010", "Cash", 0, 500, 0]])],
    [_cell("D3", "9999")],
    [_cell("F1", "Dr")],
    [_range("F1", "G1", [["Dr", "Cr"]])],
    [{"operation": "write_formula", "sheet": "GeneralLedger", "cell_ref": "G1",
      "formula": "=1", "context": "x"}],
])
def test_writes_that_would_unbalance_reports_are_rejected(ledger, actions):
    before = ledger_engine.take_snapshot()
    with pytest.raises(ValueError):
        ledger_engine.execute_actions(actions)
    assert ledger_engine.take_snapshot() == before


def test_missing_debit_column_blocks_writes(ledger):
    wb = load_workbook(ledger)
    wb["GeneralLedger"]["F1"] = "Dr"
    wb.save(ledger)
    ledger_engine._invalidate_caches()
    with pytest.raises(ValueError):
        ledger_engine.execute_actions([_insert(3, 777, 0)])


def test_stale_proposal_is_refused(ledger, client, monkeypatch):
    first = _chat(client, monkeypatch, _pair(10))["proposal_id"]
    second = _chat(client, monkeypatch, [_cell("C5", "Stationery")])["proposal_id"]
    assert _approve(client, first)["success"]
    result = _approve(client, second)
    assert not result["success"]
    assert "changed since" in result["message"]


def test_unbalanced_ai_proposal_is_retried(ledger, client, monkeypatch):
    seen = []

    async def mock_call(*args, **kwargs):
        seen.append(kwargs["user_message"])
        good = len(seen) > 1
        return _proposal([_insert(3, 500, 0), _insert(4, 0, 500 if good else 400)])

    monkeypatch.setattr("ai_client.call_model", mock_call)
    before = ledger_engine.take_snapshot()
    pid = client.post("/api/chat", json={"message": "do it"}).json()["proposal_id"]
    assert len(seen) == 2 and "Double-entry" in seen[1]
    assert ledger_engine.take_snapshot() == before
    assert _approve(client, pid)["success"]


def test_search_and_audit_keep_accented_text(ledger, client, monkeypatch):
    pid = _chat(client, monkeypatch, _pair(10, desc="Café Zürich"))["proposal_id"]
    assert _approve(client, pid)["success"]
    found = client.get("/api/transactions", params={"search": "Café"}).json()
    assert len(found["transactions"]) == 2


def test_executed_proposal_shows_the_real_old_value(ledger, client, monkeypatch):
    action = {**_cell("C3", "NEW"), "old_value": "AIclaim"}
    pid = _chat(client, monkeypatch, [action])["proposal_id"]
    assert _approve(client, pid)["success"]
    shown = client.get(f"/api/proposals/{pid}").json()["actions"][0]
    assert shown["old_value_display"] == "Client payment"
    assert client.get("/api/audit").json()["entries"][0]["old_value"] == "Client payment"


def test_undone_proposal_is_flagged(ledger, client, monkeypatch):
    pid = _chat(client, monkeypatch, _pair(10))["proposal_id"]
    assert _approve(client, pid)["success"]
    assert client.get(f"/api/proposals/{pid}").json()["undone"] is False
    assert client.post(f"/api/proposals/{pid}/restore").status_code == 200
    assert client.get(f"/api/proposals/{pid}").json()["undone"] is True
    assert client.get("/api/proposals").json()["proposals"][0]["undone"]


def test_upgrade_drops_snapshots_left_by_an_old_undo(client):
    """The previous release kept snapshots after a restore."""
    async def scenario():
        async with aiosqlite.connect(db.DB_PATH) as conn:
            for pid, at in ((1, "10:00"), (2, "10:01"), (3, "10:05")):
                await conn.execute(
                    "INSERT INTO ledger_snapshots (proposal_id, snapshot, created_at) "
                    "VALUES (?, x'00', ?)", (pid, f"2026-01-01 {at}:00"))
            # Proposal 1 was undone after 2 ran and before 3 ran.
            await conn.execute(
                "INSERT INTO audit_log (proposal_id, action_index, sheet, executed_at) "
                "VALUES (1, -1, '*', '2026-01-01 10:02:00')")
            await conn.execute("PRAGMA user_version = 0")
            await conn.commit()
        await db.init_db()
        return [await db.get_snapshot(pid) is not None for pid in (1, 2, 3)]

    assert client.portal.call(scenario) == [False, False, True]


@pytest.mark.parametrize("action", [
    _cell("C3", '=WEBSERVICE("http://x")'),
    _insert(3, 1, 0, desc="=1+1"),
    _range("C3", "C3", [["=1+1"]]),
    {"operation": "write_formula", "sheet": "GeneralLedger", "cell_ref": "C3",
     "formula": '=WEBSERVICE("http://x")'},
])
def test_formulas_cannot_bypass_the_filter(action):
    with pytest.raises(ValueError):
        CellAction(**action)


def test_empty_proposal_rejected():
    with pytest.raises(ValueError):
        Proposal(**_proposal([])["proposal"])
