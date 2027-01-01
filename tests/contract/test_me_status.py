from http import HTTPStatus


def test_me_status_returns_linkage_and_rewards(client):
    client.get("/auth/discord/callback?state=xyz&code=dummy")
    valid_addr = "ban_3i1aq1cchnmbn9x5rsbap8b15akfh7wj7pwskuzi7ahz8oq6cobd99d4r3b7"
    client.post("/link/wallet", json={"banano_address": valid_addr})
    resp = client.get("/me/status")
    assert resp.status_code == HTTPStatus.OK
    body = resp.json()
    for key in ("linked", "last_verified_at", "accrued_rewards_ban"):
        assert key in body
