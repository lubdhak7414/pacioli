"""Other websites must not be able to read or change the books."""

import pytest

import test_api

client = test_api.client  # reuse the API fixture


def test_no_cross_origin_read_access(client):
    res = client.get("/api/accounts", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in res.headers


@pytest.mark.parametrize("site,status", [
    ("cross-site", 403), ("same-site", 403), ("same-origin", 200), (None, 200),
])
def test_cross_site_writes_blocked(client, site, status):
    headers = {"Sec-Fetch-Site": site} if site else {}
    res = client.post("/api/categories", params={"name": "x"}, headers=headers)
    assert res.status_code == status


@pytest.mark.parametrize("origin,status", [
    ("http://evil.example", 403), ("null", 403), ("http://testserver", 200),
])
def test_origin_is_checked_when_browser_sends_no_fetch_metadata(client, origin, status):
    res = client.post("/api/categories", params={"name": "x"}, headers={"Origin": origin})
    assert res.status_code == status
