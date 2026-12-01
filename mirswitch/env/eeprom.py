"""ONIE TlvInfo EEPROM codec (stdlib only).

Layout: b"TlvInfo\0" | version=1 | total TLV length (2 bytes, big endian) |
TLVs (type, length, value) | CRC TLV (0xFE, 4, crc32 big endian). The CRC
covers every byte before the CRC value, and the total length includes the
CRC TLV.
"""
import zlib

# Where the switch's system EEPROM lives in a mirswitch container (written before boot).
# One constant for the ONIE step, the devicegen eeprom plugin and the BSP.
EEPROM_PATH = "/etc/mirswitch/eeprom.bin"

TLV = {
    "product_name": 0x21,
    "part_number": 0x22,
    "serial_number": 0x23,
    "base_mac": 0x24,
    "manufacture_date": 0x25,
    "device_version": 0x26,
    "platform_name": 0x28,
    "onie_version": 0x29,
    "mac_count": 0x2A,
    "manufacturer": 0x2B,
    "vendor": 0x2D,
}
_BY_CODE = {v: k for k, v in TLV.items()}
_MAGIC = b"TlvInfo\x00"
_CRC = 0xFE
_INT_LEN = {"device_version": 1, "mac_count": 2}


class EepromError(ValueError):
    pass


def _encode_value(name, value):
    if name == "base_mac":
        parts = str(value).split(":")
        try:
            raw = bytes(int(p, 16) for p in parts)
        except ValueError as e:
            raise EepromError(f"bad base_mac {value!r}") from e
        if len(raw) != 6 or any(len(p) != 2 for p in parts):
            raise EepromError(f"bad base_mac {value!r}")
        return raw
    if name in _INT_LEN:
        try:
            return int(value).to_bytes(_INT_LEN[name], "big")
        except OverflowError as e:
            raise EepromError(f"{name} out of range: {value!r}") from e
    try:
        raw = str(value).encode("ascii")
    except UnicodeEncodeError as e:
        raise EepromError(f"{name} is not ASCII") from e
    if len(raw) > 255:
        raise EepromError(f"{name} too long")
    return raw


def _decode_value(name, raw):
    if name == "base_mac":
        if len(raw) != 6:
            raise EepromError("base_mac must be 6 bytes")
        return ":".join(f"{b:02x}" for b in raw)
    if name in _INT_LEN:
        if len(raw) != _INT_LEN[name]:
            raise EepromError(f"{name} must be {_INT_LEN[name]} byte(s)")
        return int.from_bytes(raw, "big")
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError as e:
        raise EepromError(f"{name} is not ASCII") from e


def encode(fields):
    body = b""
    for name, value in fields.items():
        if name not in TLV:
            raise EepromError(f"unknown field {name!r}")
        raw = _encode_value(name, value)
        body += bytes([TLV[name], len(raw)]) + raw
    body += bytes([_CRC, 4])
    prefix = _MAGIC + b"\x01" + (len(body) + 4).to_bytes(2, "big") + body
    return prefix + zlib.crc32(prefix).to_bytes(4, "big")


def decode(blob):
    if len(blob) < 11 or blob[:8] != _MAGIC or blob[8] != 1:
        raise EepromError("bad TlvInfo header")
    total = int.from_bytes(blob[9:11], "big")
    if len(blob) < 11 + total or total < 6:
        raise EepromError("truncated EEPROM")
    blob = blob[: 11 + total]
    if blob[-6:-4] != bytes([_CRC, 4]):
        raise EepromError("missing CRC TLV")
    if zlib.crc32(blob[:-4]).to_bytes(4, "big") != blob[-4:]:
        raise EepromError("CRC mismatch")
    out, i, end = {}, 11, len(blob) - 6
    while i < end:
        if i + 2 > end or i + 2 + blob[i + 1] > end:
            raise EepromError("malformed TLV")
        code, n = blob[i], blob[i + 1]
        name = _BY_CODE.get(code)
        if name is not None:
            out[name] = _decode_value(name, blob[i + 2 : i + 2 + n])
        i += 2 + n
    return out
