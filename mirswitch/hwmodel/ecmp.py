"""Reference "hardware" ECMP model, written from docs/ecmp-hash.md.

Shares no code with the VPP patch.  No CRC library: both CRCs run bit by bit.
"""
import ipaddress
import functools
import json
import re
from dataclasses import dataclass
from pathlib import Path

HASH_SETS = Path(__file__).resolve().parent / "hash_sets.json"
FIELD_ORDER = ("src_ip", "dst_ip", "proto", "src_port", "dst_port")
ALGORITHMS = ("crc32c", "crc16_ccitt")
# SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_ALGORITHM value -> spec algorithm
SAI_ALGORITHMS = {"SAI_HASH_ALGORITHM_CRC": "crc32c",
                  "SAI_HASH_ALGORITHM_CRC_CCITT": "crc16_ccitt"}
PORT_PROTOS = (6, 17)  # TCP, UDP


class NotSupported(ValueError):
    """Maps to SAI_STATUS_NOT_SUPPORTED."""


@dataclass(frozen=True)
class Flow:
    src_ip: str
    dst_ip: str
    proto: int
    src_port: int = 0
    dst_port: int = 0
    fragment: bool = False  # True for a NON-first fragment


def crc32c(data: bytes, seed: int = 0) -> int:
    """CRC-32C, reflected, poly 0x1EDC6F41 (reversed 0x82F63B78)."""
    reg = (0xFFFFFFFF ^ seed) & 0xFFFFFFFF
    for byte in data:
        reg ^= byte
        for _ in range(8):
            reg = (reg >> 1) ^ 0x82F63B78 if reg & 1 else reg >> 1
    return reg ^ 0xFFFFFFFF


def crc16_ccitt(data: bytes, seed: int = 0) -> int:
    """CRC-16/CCITT-FALSE: poly 0x1021, MSB first, no reflection, xorout 0."""
    reg = 0xFFFF ^ (seed & 0xFFFF)
    for byte in data:
        reg ^= byte << 8
        for _ in range(8):
            reg = ((reg << 1) ^ 0x1021) & 0xFFFF if reg & 0x8000 else (reg << 1) & 0xFFFF
    return reg


def key(flow: Flow, fields: list) -> bytes:
    src = ipaddress.ip_address(flow.src_ip)
    dst = ipaddress.ip_address(flow.dst_ip)
    if src.version != dst.version:
        raise ValueError("src_ip and dst_ip must be the same address family")
    ports = flow.proto in PORT_PROTOS and not flow.fragment
    sport = flow.src_port if ports else 0
    dport = flow.dst_port if ports else 0
    parts = {"src_ip": src.packed, "dst_ip": dst.packed,
             "proto": bytes([flow.proto]),
             "src_port": sport.to_bytes(2, "big"),
             "dst_port": dport.to_bytes(2, "big")}
    unknown = set(fields) - set(FIELD_ORDER)
    if unknown:
        raise ValueError(f"unknown key fields: {sorted(unknown)}")
    return b"".join(parts[f] for f in FIELD_ORDER if f in fields)


def parse_seed(text) -> int:
    """Seed strings are 0x + hex digits only, at most 32 bits (spec section 8)."""
    if not isinstance(text, str) or not re.fullmatch(r"0x[0-9A-Fa-f]+", text):
        raise ValueError(f"bad seed {text!r}: want 0x-prefixed hex")
    val = int(text, 16)
    if val > 0xFFFFFFFF:
        raise ValueError(f"seed {text} does not fit in 32 bits")
    return val


def sai_algorithm(name: str) -> str:
    """SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_ALGORITHM value -> algorithm name."""
    try:
        return SAI_ALGORITHMS[name]
    except KeyError:
        raise NotSupported(name) from None


def _validate(hs: dict) -> dict:
    if hs["algorithm"] not in ALGORITHMS:
        raise ValueError(f"unknown algorithm {hs['algorithm']!r}")
    fields = hs["fields"]
    if not fields or len(set(fields)) != len(fields) or set(fields) - set(FIELD_ORDER):
        raise ValueError(f"bad fields {fields!r}")
    return {"algorithm": hs["algorithm"], "seed": parse_seed(hs["seed"]), "fields": list(fields)}


def load_sets(path=None) -> dict:
    with open(path or HASH_SETS) as f:
        return {p: _validate(hs) for p, hs in json.load(f).items()}


@functools.lru_cache(maxsize=None)
def _default_sets() -> dict:
    return load_sets()



def sort_members(members: list) -> list:
    addrs = {ipaddress.ip_address(m) for m in members}
    if len({a.version for a in addrs}) > 1:
        raise ValueError("members must be one address family")
    return [str(a) for a in sorted(addrs)]


def hash_value(flow: Flow, hs: dict, seed=None, algorithm=None) -> int:
    algo = algorithm or hs["algorithm"]
    if algo in SAI_ALGORITHMS or algo.startswith("SAI_"):
        algo = sai_algorithm(algo)
    if algo not in ALGORITHMS:
        raise NotSupported(algo)
    s = hs["seed"] if seed is None else seed
    fn = crc32c if algo == "crc32c" else crc16_ccitt
    return fn(key(flow, hs["fields"]), s)


def select(platform: str, flow: Flow, members: list, seed=None, algorithm=None) -> str:
    ordered = sort_members(members)
    if not ordered:
        raise ValueError("no members")
    if len(ordered) == 1:
        return ordered[0]  # hash not evaluated for single-path routes
    h = hash_value(flow, _default_sets()[platform], seed, algorithm)
    return ordered[h % len(ordered)]
