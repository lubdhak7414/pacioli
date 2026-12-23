"""Regression tests for bookkeeping amounts and totals."""

import pytest

import db
import test_api

client = test_api.client  # reuse the API fixture


def _balances(client):
    return {a["id"]: a["balance"] for a in client.get("/api/accounts").json()["accounts"]}


def test_recurring_expense_reduces_balance(ledger, client):
    client.post("/api/recurring", params=dict(
        account_id=1, category_id=3, description="Rent", amount=2000,
        tx_type="expense", frequency="monthly", next_date="2026-01-01"))
    assert client.post("/api/recurring/1/execute").status_code == 200
    assert _balances(client)[1] == -2000


@pytest.mark.parametrize("frequency,start,expected", [
    ("monthly", "2026-01-31", "2026-02-28"),
    ("quarterly", "2026-11-30", "2027-02-28"),
    ("yearly", "2028-02-29", "2029-02-28"),
    ("monthly", "2026-12-15", "2027-01-15"),
])
def test_recurring_date_advance_clamps_to_month_end(client, frequency, start, expected):
    client.portal.call(db.create_recurring, 1, 3, "x", 1.0, "expense", frequency, start)
    client.portal.call(db.advance_recurring, 1, frequency, start)
    assert client.portal.call(db.get_recurring)[0]["next_date"] == expected


def test_transfers_are_not_income_or_expense(client):
    client.post("/api/transfers", params=dict(
        from_account_id=1, to_account_id=2, amount=100, description="move"))
    summary = client.get("/api/dashboard").json()["summary"]
    assert (summary["total_income"], summary["total_expenses"]) == (0, 0)
    assert client.get("/api/dashboard").json()["by_category"] == []
    assert client.get("/api/tax/summary").json()["total_income"] == 0
    assert client.get("/api/tax/transactions").json()["transactions"] == []
    client.post("/api/budgets", params=dict(category_id=3, amount=500))
    client.post("/api/transactions/1/categorize", params=dict(category_id=3))
    assert client.get("/api/budgets").json()["budgets"][0]["spent"] == 0
    assert _balances(client) == {1: -100, 2: 100}


def test_tagged_income_is_not_deducted(client):
    for amount, kind in ((1000, "income"), (-300, "expense")):
        tx = client.portal.call(db.insert_transaction, None, 1, None, "2026-03-01",
                                kind, amount, kind)
        client.portal.call(db.tag_transaction, tx, "business")
    summary = client.get("/api/tax/summary", params={"year": 2026}).json()
    assert summary["taxable_income"] == 700


def test_csv_import_accepts_the_form_body_the_ui_sends(client):
    text = "Date,Description,Amount\n2026-01-02,Coffee,-4.50\n2026-01-03,Bad,inf\n"
    preview = client.post("/api/csv/preview", data={"csv_text": text})
    assert preview.json()["headers"] == ["Date", "Description", "Amount"]
    res = client.post("/api/csv/import", data={"csv_text": text, "account_id": "1"}).json()
    assert (res["imported"], res["skipped"]) == (1, 1)
    assert _balances(client)[1] == -4.5


@pytest.mark.parametrize("amount", ["inf", "nan"])
def test_non_finite_amounts_rejected(client, amount):
    res = client.post("/api/transfers", params=dict(
        from_account_id=1, to_account_id=2, amount=amount, description="x"))
    assert res.status_code == 422


def test_non_finite_reminder_amount_rejected(client):
    res = client.post("/api/reminders", params=dict(
        title="x", due_date="2026-01-01", amount="inf"))
    assert res.status_code == 422


def test_csv_import_skips_blank_lines(client):
    res = client.post("/api/csv/import", data={
        "csv_text": "\nDate,Description,Amount\n\n2026-01-02,Coffee,-4.50\n", "account_id": "1"})
    assert res.json() == {"success": True, "imported": 1, "skipped": 0}
