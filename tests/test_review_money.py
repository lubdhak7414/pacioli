"""Regression tests: CSV import, bookkeeping endpoints and exports."""

import contextlib
import csv
import io
import sqlite3
from pathlib import Path

import pytest

import db
import test_api

client = test_api.client  # reuse the API fixture


def _import(client, text, **extra):
    return client.post("/api/csv/import",
                       data={"csv_text": text, "account_id": "1", **extra})


def _txs(client):
    return client.get("/api/transactions/list", params={"limit": 200}).json()["transactions"]


def _balances(client):
    return {a["id"]: a["balance"] for a in client.get("/api/accounts").json()["accounts"]}


@pytest.mark.parametrize("fmt,date,amount", [
    ("YYYY-MM-DD", "01/15/2026", "-5"),
    ("YYYY-MM-DD", "hello", "-5"),
    ("YYYY-MM-DD", "", "-5"),
    ("MM/DD/YYYY", "25/12/2026", "-5"),
    ("YYYY-MM-DD", "2026-01-15", '"-1234,56"'),
])
def test_csv_bad_rows_are_skipped(client, fmt, date, amount):
    res = _import(client, f"Date,Description,Amount\n{date},x,{amount}\n",
                  date_format=fmt).json()
    assert (res["imported"], res["skipped"]) == (0, 1)


def test_csv_row_without_amount_is_skipped(client):
    res = _import(client, "Date,Description,Amount\n2026-01-15,x\n").json()
    assert (res["imported"], res["skipped"]) == (0, 1)


def test_csv_dates_stored_as_iso_and_thousands_accepted(client):
    text = 'Date,Description,Amount\n1/5/26,a,"-1,234.50"\n1/6/2026,b,"$2,000"\n'
    assert _import(client, text, date_format="MM/DD/YYYY").json()["imported"] == 2
    assert sorted((t["date"], t["amount"]) for t in _txs(client)) == [
        ("2026-01-05", -1234.5), ("2026-01-06", 2000.0)]


def test_csv_headerless_text_first_column_keeps_first_row(client):
    res = _import(client, "Coffee,2026-01-02,-4\nTea,2026-01-03,-3\n",
                  date_col="1", desc_col="0").json()
    assert (res["imported"], res["skipped"]) == (2, 0)


def test_csv_repeated_profile_and_bad_delimiter(client):
    text = "Date,Description,Amount\n2026-01-02,x,-1\n"
    for _ in range(2):
        assert _import(client, text, profile_name="bank").status_code == 200
    assert len(client.get("/api/csv/profiles").json()["profiles"]) == 1
    assert _import(client, text, delimiter=";;").status_code == 400
    assert client.post("/api/csv/preview",
                       data={"csv_text": text, "delimiter": ";;"}).status_code == 400


def test_csv_over_one_megabyte(client):
    text = "Date,Description,Amount\n" + f"2026-01-02,{'x' * 600},-1\n" * 2000
    assert len(text) > 1024 * 1024
    assert client.post("/api/csv/preview", data={"csv_text": text}).status_code == 200
    assert _import(client, text).json()["imported"] == 2000


def test_export_is_not_capped(client):
    async def fill():
        async with db._conn() as conn:
            await conn.executemany(
                "INSERT INTO transactions (account_id, date, amount, type) "
                "VALUES (1, '2026-01-01', -1, 'expense')", [()] * 10050)

    client.portal.call(fill)
    text = client.get("/api/export/csv").text
    assert len(text.strip().splitlines()) == 10051
    data = client.get("/api/export/json").json()
    assert len(data["transactions"]) == 10050
    assert {"budgets", "tax_tags", "reminders", "csv_profiles"} <= set(data)


def test_categorizing_an_older_transaction_learns_a_rule(client):
    _import(client, "Date,Description,Amount\n2026-01-01,Acme Hosting,-5\n"
                    "2026-02-01,Other thing,-5\n")
    old = [t for t in _txs(client) if t["description"] == "Acme Hosting"][0]
    client.post(f"/api/transactions/{old['id']}/categorize", params={"category_id": 4})
    assert [r["pattern"] for r in client.get("/api/rules").json()["rules"]] == ["acme hosting"]


def test_rules_are_limited_to_their_account(client):
    client.post("/api/rules", params={"pattern": "acme", "category_id": 4, "account_id": 2})
    _import(client, "Date,Description,Amount\n2026-01-01,Acme,-5\n")
    assert _txs(client)[0]["category_id"] is None


@pytest.mark.parametrize("target", [999, 2])
def test_no_money_to_missing_or_removed_accounts(client, target):
    client.delete("/api/accounts/2")
    res = client.post("/api/transfers", params=dict(
        from_account_id=1, to_account_id=target, amount=100, description="x"))
    assert res.status_code == 404
    assert _txs(client) == []
    assert client.post("/api/csv/import", data={
        "csv_text": "2026-01-01,x,-1\n", "account_id": str(target)}).status_code == 404


def _recurring(client, **extra):
    params = dict(account_id=1, description="Rent", amount=5, tx_type="expense",
                  frequency="monthly", next_date="2026-01-15")
    return client.post("/api/recurring", params={**params, **extra})


def test_recurring_without_category(client):
    assert _recurring(client).status_code == 200


def test_paused_or_orphaned_recurring_does_not_post(client):
    _recurring(client, category_id=3)
    client.delete("/api/recurring/1")
    assert client.post("/api/recurring/1/execute").status_code == 409
    _recurring(client, category_id=3, account_id=2)
    client.delete("/api/accounts/2")
    assert client.post("/api/recurring/2/execute").status_code == 404
    assert _txs(client) == []


def test_recurring_keeps_its_day_of_month(client):
    _recurring(client, category_id=3, next_date="2020-01-31")
    client.post("/api/recurring/1/execute")
    next_date = client.get("/api/recurring").json()["recurring"][0]["next_date"]
    # Month end is preserved (or clamped), never replaced by today's day.
    from calendar import monthrange
    y, m, d = map(int, next_date.split("-"))
    assert d == monthrange(y, m)[1]


def test_removed_account_name_can_be_reused(client):
    first = client.post("/api/accounts", params={"name": "Sav", "acc_type": "savings"}).json()
    assert client.post("/api/accounts",
                       params={"name": "Sav", "acc_type": "savings"}).status_code == 409
    client.delete(f"/api/accounts/{first['id']}")
    again = client.post("/api/accounts", params={"name": "Sav", "acc_type": "cash"})
    assert again.status_code == 200 and again.json()["id"] == first["id"]
    assert client.put("/api/accounts/1", params={"name": "Sav"}).status_code == 409


@pytest.mark.parametrize("report", [
    {"title": "Odd", "sections": None},
    {"title": "Odd", "sections": [{"heading": "h", "lines": [{"amount": "5,000"}]}]},
    {"title": "Odd", "sections": [{"heading": "h", "lines": [{"amount": "lots"}]}]},
    {"title": "Odd", "sections": ["text"]},
])
def test_odd_ai_report_shapes(ledger, client, monkeypatch, report):
    async def mock_call(*args, **kwargs):
        return {"report": report}

    monkeypatch.setattr("ai_client.call_model", mock_call)
    assert client.post("/api/chat", json={"message": "odd"}).status_code == 200


@pytest.mark.parametrize("method,url,params", [
    ("post", "/api/accounts", {"name": "z", "acc_type": "piggy"}),
    ("put", "/api/accounts/1", {"acc_type": "piggy"}),
    ("post", "/api/tax/tag", {"transaction_id": 1, "tag": "nope"}),
    ("post", "/api/recurring", {"account_id": 1, "description": "x", "amount": 1,
                                "tx_type": "expense", "frequency": "daily",
                                "next_date": "2026-01-01"}),
    ("post", "/api/recurring", {"account_id": 1, "description": "x", "amount": 1,
                                "tx_type": "expense", "frequency": "weekly",
                                "next_date": "soon"}),
])
def test_invalid_input_is_a_client_error(client, method, url, params):
    assert getattr(client, method)(url, params=params).status_code == 422


def test_duplicate_top_level_category(client):
    assert client.post("/api/categories", params={"name": "Pets"}).status_code == 200
    assert client.post("/api/categories", params={"name": "Pets"}).status_code == 409


def test_dashboard_lists_reminders(client):
    client.post("/api/reminders", params={"title": "Tax", "due_date": "2027-01-01"})
    assert client.get("/api/dashboard").json()["reminders"][0]["title"] == "Tax"


def test_upgrade_negates_old_recurring_expenses(client):
    async def scenario():
        await db.insert_transaction(None, 1, None, "2026-01-01", "old", 50, "expense")
        async with db._conn() as conn:
            await conn.execute("PRAGMA user_version = 0")
        await db.init_db()

    client.portal.call(scenario)
    assert _balances(client)[1] == -50


def test_upgrade_backs_up_first_and_applies_once(client):
    def backups():
        db_path = Path(db.DB_PATH)
        return list(db_path.parent.glob(db_path.name + ".pre-upgrade-*.bak"))

    async def scenario():
        await db.insert_transaction(None, 1, None, "2026-01-01", "old", 50, "expense")
        async with db._conn() as conn:
            await conn.execute("PRAGMA user_version = 0")
        await db.init_db()
        await db.init_db()

    client.portal.call(scenario)
    assert _balances(client)[1] == -50
    [backup] = backups()
    with contextlib.closing(sqlite3.connect(backup)) as conn:
        assert conn.execute("SELECT amount FROM transactions").fetchall() == [(50,)]


def test_csv_byte_order_mark_does_not_lose_the_first_row(client):
    res = _import(client, "\ufeff2026-01-02,Coffee,-4\n").json()
    assert (res["imported"], res["skipped"]) == (1, 0)


@pytest.mark.parametrize("url", ["/api/export/csv", "/api/tax/export?year=2026"])
def test_csv_exports_neutralise_formulas(client, url):
    client.portal.call(db.insert_transaction, None, 1, None, "2026-01-01",
                       "=cmd|x", -5, "expense")
    rows = list(csv.reader(io.StringIO(client.get(url).text)))
    assert rows[1][1] == "'=cmd|x"
    assert rows[1][4] in ("-5", "-5.0")


@pytest.mark.parametrize("host,status", [
    ("localhost:8000", 200), ("127.0.0.1:8000", 200), ("[::1]:8000", 200),
    ("192.168.1.5", 200), ("rebind.evil.example", 403),
])
def test_dns_rebinding_hosts_blocked_without_password(client, host, status):
    assert client.get("/api/accounts", headers={"Host": host}).status_code == status


def test_service_worker_is_served_from_the_root(client):
    res = client.get("/sw.js")
    assert res.status_code == 200 and "javascript" in res.headers["content-type"]
