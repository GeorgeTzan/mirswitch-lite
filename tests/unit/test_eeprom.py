import zlib

import pytest

from mirswitch.env.eeprom import TLV, EepromError, decode, encode

FIELDS = {
    "product_name": "MirLab-S6000",
    "part_number": "ML-S6000-01",
    "serial_number": "MLSN0000001",
    "base_mac": "52:54:00:aa:bb:01",
    "manufacture_date": "12/02/2026 10:00:00",
    "device_version": 2,
    "platform_name": "x86_64-mirlab_s6000-r0",
    "onie_version": "2025.05-mirlab",
    "mac_count": 130,
    "manufacturer": "MirLab",
    "vendor": "MirLab",
}


def test_tlv_codes():
    assert TLV["base_mac"] == 0x24 and TLV["vendor"] == 0x2D and len(TLV) == 11


def test_roundtrip():
    assert decode(encode(FIELDS)) == FIELDS


def test_roundtrip_subset():
    f = {"product_name": "x", "base_mac": "52:54:00:00:00:02"}
    assert decode(encode(f)) == f


def test_header():
    blob = encode(FIELDS)
    assert blob[:8] == b"TlvInfo\x00"
    assert blob[8] == 1
    assert int.from_bytes(blob[9:11], "big") == len(blob) - 11


def test_crc_is_crc32_over_prefix():
    blob = encode(FIELDS)
    assert blob[-6:-4] == b"\xfe\x04"
    assert blob[-4:] == zlib.crc32(blob[:-4]).to_bytes(4, "big")


def test_binary_values():
    blob = encode(FIELDS)
    assert bytes([0x24, 6, 0x52, 0x54, 0x00, 0xAA, 0xBB, 0x01]) in blob
    assert bytes([0x2A, 2, 0, 130]) in blob
    assert bytes([0x26, 1, 2]) in blob


def test_rejects_bad_crc():
    blob = bytearray(encode(FIELDS))
    blob[20] ^= 0x01
    with pytest.raises(EepromError):
        decode(bytes(blob))


def test_rejects_bad_header():
    blob = bytearray(encode(FIELDS))
    blob[0] = ord("X")
    with pytest.raises(EepromError):
        decode(bytes(blob))
    with pytest.raises(EepromError):
        decode(b"")


def test_rejects_truncated():
    with pytest.raises(EepromError):
        decode(encode(FIELDS)[:-3])


def test_encode_rejects_unknown_field():
    with pytest.raises(EepromError):
        encode({"bogus": "x"})
