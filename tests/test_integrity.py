"""Regression tests for ledger integrity: balance, undo, preview and audit."""

import pytest

import db
import ledger_engine
import test_api
from models import CellAction

client = test_api.client  # reuse the API fixture


def _row(row, debit, credit, desc="Client's payment"):
    return CellAction(
        operation="insert_row", sheet="GeneralLedger", row_index=row,
        values=["2026-01-05", "TXN-9", desc, "1010", "Cash", debit, credit, 0],
        context="Debit" if debit else "Credit",
    ).model_dump()


def _pair(amount):
    return [_row(3, amount, 0), _row(4, 0, amount)]


@pytest.mark.parametrize("actions", [
    [_row(3, 500, 0)],
    [_row(3, "500", 0), _row(4, 0, 500)],
    [_row(1, 500, 0), _row(2, 0, 500)],
    [{"operation": "write_cell", "sheet": "GeneralLedger", "cell_ref": "F3",
      "new_value": 9999, "context": "fix amount"}],
    [{"operation": "write_range", "sheet": "GeneralLedger", "start_cell": "A900000",
      "end_cell": "A900000", "values_2d": [["x"]]}],
])
def test_unbalancing_or_invalid_writes_leave_ledger_untouched(ledger, actions):
    before = ledger_engine.take_snapshot()
    with pytest.raises(ValueError):
        ledger_engine.execute_actions(actions)
    assert ledger_engine.take_snapshot() == before


def _propose(client, actions):
    return client.portal.call(db.create_proposal, "msg", "why", actions)


def test_preview_shows_inserted_values(ledger, client):
    pid = _propose(client, _pair(125))
    shown = client.get(f"/api/proposals/{pid}").json()["actions"][0]
    assert "125" in shown["new_value_display"]
    assert "Client's payment" in shown["new_value_display"]


def test_undo_is_last_in_first_out_and_hides_undone_rows(ledger, client):
    first = _propose(client, _pair(10))
    second = _propose(client, _pair(20))
    for pid in (first, second):
        assert client.post(f"/api/proposals/{pid}/approve").json()["success"]

    txs = client.get("/api/transactions").json()["transactions"]
    assert sorted(t["debit"] for t in txs) == [0, 0, 10, 20]

    assert client.post(f"/api/proposals/{first}/restore").status_code == 409
    assert client.post(f"/api/proposals/{second}/restore").status_code == 200
    assert client.post(f"/api/proposals/{second}/restore").status_code == 404
    txs = client.get("/api/transactions").json()["transactions"]
    assert {t["proposal_id"] for t in txs} == {first}
    assert client.post(f"/api/proposals/{first}/restore").status_code == 200


def test_reject_does_not_overwrite_an_approval(ledger, client, monkeypatch):
    pid = _propose(client, _pair(10))
    real_get = db.get_proposal

    async def stale_get(proposal_id):
        """Return the pending row, then let an approval land before reject writes."""
        row = await real_get(proposal_id)
        if row["status"] == "pending":
            monkeypatch.setattr(db, "get_proposal", real_get)
            await db.approve_proposal_atomic(proposal_id)
        return row

    monkeypatch.setattr(db, "get_proposal", stale_get)
    assert client.post(f"/api/proposals/{pid}/reject").status_code == 409
    assert client.portal.call(real_get, pid)["status"] == "executed"


def test_range_write_is_not_listed_as_a_garbled_transaction(ledger, client):
    rows = [["2026-01-05", "T", "d", "1010", "Cash", 5, 0, 0],
            ["2026-01-05", "T", "d", "4100", "Service Revenue", 0, 5, 0]]
    pid = _propose(client, [CellAction(
        operation="write_range", sheet="GeneralLedger", start_cell="A9",
        end_cell="H10", values_2d=rows).model_dump()])
    assert client.post(f"/api/proposals/{pid}/approve").json()["success"]
    tx = client.get("/api/transactions").json()["transactions"][0]
    assert (tx["date"], tx["description"]) == ("", "msg")
