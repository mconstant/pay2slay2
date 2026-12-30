from http import HTTPStatus


def test_link_wallet_validates_banano_address(client):
    resp = client.post("/link/wallet", json={"banano_address": "invalid"})
    assert resp.status_code in (HTTPStatus.UNPROCESSABLE_ENTITY, HTTPStatus.BAD_REQUEST)


def test_link_wallet_success_path(client):
    # Ensure a user exists via auth dry-run
    client.get("/auth/discord/callback?state=xyz&code=dummy")
    valid_addr = "ban_3i1aq1cchnmbn9x5rsbap8b15akfh7wj7pwskuzi7ahz8oq6cobd99d4r3b7"
    resp = client.post(
        "/link/wallet",
        json={"banano_address": valid_addr},
    )
    assert resp.status_code in (HTTPStatus.OK, HTTPStatus.ACCEPTED)
