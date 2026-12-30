from __future__ import annotations

import pytest

from src.services.banano_client import is_valid_banano_address, seed_to_address


@pytest.mark.parametrize("index", [0, 1, 2, 3, 42])
def test_valid_banano_addresses_round_trip(index: int) -> None:
    addr = seed_to_address("0" * 64, index)
    assert addr is not None
    assert is_valid_banano_address(addr) is True


def test_valid_banano_burn_address() -> None:
    burn = "ban_1111111111111111111111111111111111111111111111111111hifc8npp"
    assert is_valid_banano_address(burn) is True


def test_invalid_banano_addresses() -> None:
    valid = seed_to_address("0" * 64, 0)
    assert valid is not None

    flipped_checksum = valid[:-1] + ("a" if valid[-1] != "a" else "b")
    flipped_body = valid[:20] + ("a" if valid[20] != "a" else "b") + valid[21:]
    bad_first_digit = "ban_4" + valid[5:]
    bad_alpha = valid[:10] + "0" + valid[11:]
    bad_prefix = "nano_" + valid[4:]
    uppercase = valid.upper()
    short = valid[:-1]
    too_long = valid + "1"

    for candidate in (
        "",
        "ban_",
        flipped_checksum,
        flipped_body,
        bad_first_digit,
        bad_alpha,
        bad_prefix,
        uppercase,
        short,
        too_long,
    ):
        assert is_valid_banano_address(candidate) is False, candidate
