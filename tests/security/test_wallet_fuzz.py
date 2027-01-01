from http import HTTPStatus

from sqlalchemy import select

VALID_BANANO_ADDR = "ban_3i1aq1cchnmbn9x5rsbap8b15akfh7wj7pwskuzi7ahz8oq6cobd99d4r3b7"
TAMPERED_CHECKSUM_ADDR = VALID_BANANO_ADDR[:-1] + ("a" if VALID_BANANO_ADDR[-1] != "a" else "b")

INVALID_ADDRESSES = [
    "",  # empty
    "ban",  # too short & missing underscore
    "banX_1foo",  # wrong prefix
    "nan_1something",  # different currency style
    "ban_ whitespace",  # space (should be rejected)
    "ban_@!#$%",  # symbols
    "ban_1too_short",  # short body (<64 chars)
    "ban_" + "1" * 200,  # excessively long
    "ban_" + "1" * 59,  # 63 chars (off by one)
    "ban_1exampleaddresslongenoughfortestpurpose",  # valid length range previously, invalid checksum
    TAMPERED_CHECKSUM_ADDR,  # valid format/body, bad Blake2b checksum
    "ban_4" + VALID_BANANO_ADDR[5:],  # invalid first body char (not 1 or 3)
    VALID_BANANO_ADDR[:10] + "0" + VALID_BANANO_ADDR[11:],  # invalid base32 char '0'
    VALID_BANANO_ADDR[:10] + "l" + VALID_BANANO_ADDR[11:],  # invalid base32 char 'l'
]


def test_wallet_address_fuzz_invalid_rejections(client, db_session):
    from src.models.models import User, WalletLink  # type: ignore

    client.get("/auth/discord/callback?state=xyz&code=dummy")
    # Snapshot baseline wallet link count (could be >0 if other tests created one)
    uid_row = db_session.execute(select(User.id)).first()
    user_id = uid_row[0] if uid_row else None
    baseline_count = 0
    if user_id:
        baseline_count = len(
            db_session.execute(select(WalletLink).where(WalletLink.user_id == user_id)).all()
        )
    for addr in INVALID_ADDRESSES:
        resp = client.post("/link/wallet", json={"banano_address": addr})
        assert resp.status_code in (HTTPStatus.BAD_REQUEST, HTTPStatus.UNPROCESSABLE_ENTITY), addr

    # Ensure no additional wallet links created by invalid attempts
    if user_id:
        wl_after = db_session.execute(select(WalletLink).where(WalletLink.user_id == user_id)).all()
        assert len(wl_after) == baseline_count

    # Now a valid checksummed Banano address works
    good = client.post(
        "/link/wallet",
        json={"banano_address": VALID_BANANO_ADDR},
    )
    assert good.status_code == HTTPStatus.OK
