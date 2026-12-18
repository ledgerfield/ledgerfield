"""Strict canonical decoding, as pulse ``canonical.decode``: one value, one byte string."""
from __future__ import annotations

import pytest

from ledgerfield.p2p import canonical

from .test_canonical_golden import GOLDEN, untag


@pytest.mark.parametrize("vector", GOLDEN["vectors"], ids=lambda v: v["name"])
def test_every_golden_vector_decodes_back_to_its_value(vector):
    data = bytes.fromhex(vector["hex"])
    value = canonical.decode(data)
    assert value == untag(vector["value"])
    assert canonical.encode(value) == data


def test_signed_record_bytes_decode_to_the_same_cid():
    for link in GOLDEN["record"]["chain"]:
        record = canonical.decode(bytes.fromhex(link["hex"]))
        assert record == untag(link["record"])
        assert canonical.cid(record) == link["cid"]


def test_bytearray_input_gives_bytes_values():
    value = canonical.decode(bytearray(canonical.encode({"body": b"\x01\x02"})))
    assert type(value["body"]) is bytes


@pytest.mark.parametrize(
    "hexdata",
    [
        "",                    # empty input
        "1817",                # 23 in a 1-byte head: not the shortest form
        "190017",              # 23 in a 2-byte head
        "1a000000ff",          # 255 in a 4-byte head
        "a2617a016161" "02",   # keys {"z", "a"}: not in canonical order
        "a26161016161" "02",   # duplicate key "a"
        "0000",                # trailing bytes
        "9fff",                # indefinite-length array
        "5f41ff",              # indefinite-length byte string
        "fb3ff0000000000000",  # float64 1.0
        "f93c00",              # float16 1.0
        "f7",                  # undefined
        "d82a4100",            # tag 42
        "1c",                  # reserved minor value
        "5a7fffffff",          # byte string claims 2 GiB
        "9b0000000100000000",  # array claims 2^32 items
        "62ffff",              # text that is not UTF-8
        "6261",                # truncated text
        "19ff",                # truncated head
        "a18000",              # a list as map key
        "a1f500",              # a bool as map key
    ],
)
def test_rejects_non_canonical_and_hostile_input(hexdata):
    with pytest.raises(canonical.CanonicalError):
        canonical.decode(bytes.fromhex(hexdata))


def test_rejects_too_deep_nesting_and_non_bytes():
    with pytest.raises(canonical.CanonicalError):
        canonical.decode(b"\x81" * (canonical.MAX_DEPTH + 2) + b"\x80")
    with pytest.raises(canonical.CanonicalError):
        canonical.decode("00")
