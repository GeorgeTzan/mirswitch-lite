import json
import re
from pathlib import Path

import pytest

from mirswitch.hwmodel import ecmp
from mirswitch.hwmodel.ecmp import Flow, crc16_ccitt, crc32c, key, load_sets, select

ALPHA = "x86_64-mirlab_alpha32-r0"
BETA = "x86_64-mirlab_beta16-r0"
MEMBERS = ["10.9.0.2", "10.9.0.1"]
FLOW = Flow("10.1.1.1", "10.2.2.2", 17, 40000, 53)

# Numbers from docs/ecmp-hash.md appendix A.1
A_KEY = "0a0101010a020202119c400035"
A_TRACE = [0xa5a5a5a5, 0xfcfd2c27, 0x06e0941a, 0x89d18cc0, 0x316f744b, 0xb321f1cb,
           0xbb8cdcf9, 0x6a5c4892, 0x92c2a05f, 0xed91603b, 0x766c402d, 0xde98b3f1,
           0x01db74c5, 0xf36fb401]
B_KEY = "0a0101010a020202110035"
B_TRACE = [0xe2f0, 0x8c26, 0x6625, 0x3941, 0xf65b, 0x7593, 0x9d70, 0x0256, 0x5600,
           0x3823, 0x945b, 0xfecb]


# Second, independent implementation: table driven (the model is bit by bit).
def _table32():
    t = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
        t.append(c)
    return t


def _table16():
    t = []
    for i in range(256):
        c = i << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
        t.append(c)
    return t


T32, T16 = _table32(), _table16()


def t_crc32c_trace(data, seed):
    reg = 0xFFFFFFFF ^ seed
    out = [reg]
    for b in data:
        reg = T32[(reg ^ b) & 0xFF] ^ (reg >> 8)
        out.append(reg)
    return out


def t_crc16_trace(data, seed):
    reg = 0xFFFF ^ (seed & 0xFFFF)
    out = [reg]
    for b in data:
        reg = T16[((reg >> 8) ^ b) & 0xFF] ^ ((reg << 8) & 0xFFFF)
        out.append(reg)
    return out


def test_check_values():
    assert crc32c(b"123456789", seed=0) == 0xE3069283
    assert crc16_ccitt(b"123456789", seed=0) == 0x29B1


def test_worked_example():
    sets = load_sets()
    a, b = sets[ALPHA], sets[BETA]
    assert (a["algorithm"], a["seed"]) == ("crc32c", 0x5A5A5A5A)
    assert (b["algorithm"], b["seed"]) == ("crc16_ccitt", 0x1D0F)
    ka, kb = key(FLOW, a["fields"]), key(FLOW, b["fields"])
    assert ka.hex() == A_KEY and kb.hex() == B_KEY
    # independent table-driven trace equals the spec's per-byte registers
    assert t_crc32c_trace(ka, a["seed"]) == A_TRACE
    assert t_crc16_trace(kb, b["seed"]) == B_TRACE
    assert A_TRACE[0] == 0xFFFFFFFF ^ 0x5A5A5A5A and B_TRACE[0] == 0xFFFF ^ 0x1D0F
    # model
    assert crc32c(ka, a["seed"]) == A_TRACE[-1] ^ 0xFFFFFFFF == 0x0C904BFE == 210783230
    assert crc16_ccitt(kb, b["seed"]) == B_TRACE[-1] == 0xFECB == 65227
    assert select(ALPHA, FLOW, MEMBERS) == "10.9.0.1"   # h % 2 == 0
    assert select(BETA, FLOW, MEMBERS) == "10.9.0.2"    # h % 2 == 1
    # the table check values too
    assert t_crc32c_trace(b"123456789", 0)[-1] ^ 0xFFFFFFFF == 0xE3069283
    assert t_crc16_trace(b"123456789", 0)[-1] == 0x29B1


def test_worked_example_other_cases():
    sets = load_sets()
    a, b = sets[ALPHA], sets[BETA]
    # A.2 ICMP, ports given but ignored
    icmp = Flow("10.1.1.1", "10.2.2.2", 1, 1234, 80)
    assert key(icmp, a["fields"]).hex() == "0a0101010a0202020100000000"
    assert key(icmp, b["fields"]).hex() == "0a0101010a020202010000"
    assert crc32c(key(icmp, a["fields"]), a["seed"]) == 0x7767DD4E
    assert crc16_ccitt(key(icmp, b["fields"]), b["seed"]) == 0xDB5E
    # A.3 non-first fragment
    frag = Flow("10.1.1.1", "10.2.2.2", 17, 40000, 53, fragment=True)
    assert key(frag, a["fields"]).hex() == "0a0101010a0202021100000000"
    assert crc32c(key(frag, a["fields"]), a["seed"]) == 0xF845BC9D
    assert crc16_ccitt(key(frag, b["fields"]), b["seed"]) == 0x983D
    assert select(ALPHA, frag, MEMBERS) == "10.9.0.2"
    # A.4 IPv6
    v6 = Flow("fd00::1", "fd00::2", 17, 40000, 53)
    ka = key(v6, a["fields"])
    assert len(ka) == 37 and len(key(v6, b["fields"])) == 35
    assert ka.hex() == ("fd000000000000000000000000000001"
                        "fd000000000000000000000000000002" "119c400035")
    assert crc32c(ka, a["seed"]) == 0x1D952C6A
    assert crc16_ccitt(key(v6, b["fields"]), b["seed"]) == 0xE329
    # A.5 overrides
    assert crc32c(key(FLOW, a["fields"]), 0x12345678) == 0x42CBEF41
    assert ecmp.hash_value(FLOW, a, algorithm="crc16_ccitt") == 0xF023
    # cross-check with the independent tables
    for data, seed in ((ka, a["seed"]), (key(frag, a["fields"]), a["seed"])):
        assert crc32c(data, seed) == t_crc32c_trace(data, seed)[-1] ^ 0xFFFFFFFF
    kb = key(v6, b["fields"])
    assert crc16_ccitt(kb, b["seed"]) == t_crc16_trace(kb, b["seed"])[-1]


def test_beta_ignores_src_port():
    members = [f"10.9.0.{i}" for i in range(1, 9)]
    for sp in range(1000, 1200, 7):
        f1 = Flow("10.1.1.1", "10.2.2.2", 6, sp, 80)
        f2 = Flow("10.1.1.1", "10.2.2.2", 6, sp + 1000, 80)
        assert select(BETA, f1, members) == select(BETA, f2, members)
    # but Alpha does look at it for at least some ports
    picks = {select(ALPHA, Flow("10.1.1.1", "10.2.2.2", 6, sp, 80), members)
             for sp in range(1000, 1200)}
    assert len(picks) > 1


def test_model_icmp_vector():
    f = Flow("10.1.1.1", "10.2.2.2", 1, 5555, 7777)
    for p in (ALPHA, BETA):
        fields = load_sets()[p]["fields"]
        k = key(f, fields)
        assert k == key(Flow("10.1.1.1", "10.2.2.2", 1, 0, 0), fields)
        assert k[8] == 1
        assert k[9:] == bytes(len(k) - 9)
    # non-first fragment of TCP also has zero ports
    k = key(Flow("10.1.1.1", "10.2.2.2", 6, 5, 6, fragment=True), ["src_ip", "dst_ip", "proto", "src_port", "dst_port"])
    assert k[9:] == bytes(4)
    # first fragment (fragment=False) keeps ports
    assert key(Flow("10.1.1.1", "10.2.2.2", 6, 5, 6), ["src_port", "dst_port"]) == b"\x00\x05\x00\x06"


def test_members_sorted_numerically():
    assert ecmp.sort_members(["10.0.0.10", "10.0.0.9"]) == ["10.0.0.9", "10.0.0.10"]
    assert ecmp.sort_members(["fd00::10", "fd00::9"]) == ["fd00::9", "fd00::10"]
    # h = 0xfecb is odd on Beta16 -> index 1 of the numerically sorted list
    assert select(BETA, FLOW, ["10.0.0.10", "10.0.0.9"]) == "10.0.0.10"
    assert select(BETA, FLOW, ["10.0.0.9", "10.0.0.10"]) == "10.0.0.10"
    # duplicates collapse, single member short-circuits
    assert ecmp.sort_members(["10.0.0.1", "10.0.0.1"]) == ["10.0.0.1"]
    assert select(BETA, FLOW, ["10.0.0.7"]) == "10.0.0.7"


def test_sai_overrides_and_unsupported():
    assert ecmp.SAI_ALGORITHMS["SAI_HASH_ALGORITHM_CRC"] == "crc32c"
    assert ecmp.SAI_ALGORITHMS["SAI_HASH_ALGORITHM_CRC_CCITT"] == "crc16_ccitt"
    with pytest.raises(ecmp.NotSupported):
        ecmp.hash_value(FLOW, load_sets()[ALPHA], algorithm="xor16")
    # seed override changes the hash on Alpha
    assert select(ALPHA, FLOW, MEMBERS, seed=0x12345678) == "10.9.0.2"  # 0x42cbef41 odd


# ---- more cases -------------------------------------------------------

SPEC = Path(__file__).resolve().parents[2] / "docs" / "ecmp-hash.md"


def _sections():
    text = SPEC.read_text()
    out = {}
    for part in re.split(r"(?m)^### ", text)[1:]:
        out[part[:4].strip()] = re.sub(r"\s+", " ", part)
    return out


def test_worked_example_matches_spec_text():
    """Every key, h, parity and pick in A.1-A.5 is computed by the model AND
    found in the spec text, so doc drift fails here."""
    sec = _sections()
    sets = load_sets()
    m4 = ["10.9.0.2", "10.9.0.1"]
    m6 = ["fd00:9::2", "fd00:9::1"]
    icmp = Flow("10.1.1.1", "10.2.2.2", 1, 1234, 80)
    frag = Flow("10.1.1.1", "10.2.2.2", 17, 40000, 53, fragment=True)
    v6 = Flow("fd00::1", "fd00::2", 17, 40000, 53)
    cases = [("A.1", FLOW, m4), ("A.2", icmp, m4), ("A.3", frag, m4), ("A.4", v6, m6)]
    for name, flow, members in cases:
        text = sec[name]
        flat = text.replace(" ", "").replace("`", "")
        for plat in (ALPHA, BETA):
            hs = sets[plat]
            h = ecmp.hash_value(flow, hs)
            width = 8 if hs["algorithm"] == "crc32c" else 4
            assert key(flow, hs["fields"]).hex() in flat, (name, plat)
            assert f"0x{h:0{width}x}" in flat, (name, plat)
            pick = select(plat, flow, members)
            assert pick == ecmp.sort_members(members)[h % 2]
            assert re.search(rf"h % 2 = {h % 2}`?,? (so the chosen member is \*\*|-> ){re.escape(pick)}", text), (name, plat, pick)
    # A.5 overrides
    t5 = sec["A.5"]
    a = sets[ALPHA]
    for kw, h in (({"seed": 0x12345678}, 0x42CBEF41), ({"algorithm": "SAI_HASH_ALGORITHM_CRC_CCITT"}, 0xF023)):
        assert ecmp.hash_value(FLOW, a, **kw) == h
        pick = select(ALPHA, FLOW, m4, **kw)
        assert pick == "10.9.0.2"
        assert re.search(rf"0x{h:x}`, `h % 2 = {h % 2}` -> {re.escape(pick)}", t5)
    # A.1 per-byte tables in the spec text
    for name, trace in (("A.1", None),):
        rows = re.findall(r"\| (\d+)\s*(?:\(init\))?\s*\| (?:[0-9a-f]{2})?\s*\| `([0-9a-f]+)` \|", _spec_a1_raw())
        got = [int(r[1], 16) for r in rows]
        assert got == A_TRACE + B_TRACE


def _spec_a1_raw():
    text = SPEC.read_text()
    start = text.index("### A.1")
    return text[start:text.index("### A.2")]


def test_sai_algorithm_mapping_and_rejection():
    assert ecmp.sai_algorithm("SAI_HASH_ALGORITHM_CRC") == "crc32c"
    assert ecmp.sai_algorithm("SAI_HASH_ALGORITHM_CRC_CCITT") == "crc16_ccitt"
    with pytest.raises(ecmp.NotSupported):
        ecmp.sai_algorithm("SAI_HASH_ALGORITHM_XOR")
    before = select(ALPHA, FLOW, MEMBERS)
    with pytest.raises(ecmp.NotSupported):
        select(ALPHA, FLOW, MEMBERS, algorithm="SAI_HASH_ALGORITHM_XOR")
    assert select(ALPHA, FLOW, MEMBERS) == before == "10.9.0.1"
    # select accepts SAI names
    assert (select(ALPHA, FLOW, MEMBERS, algorithm="SAI_HASH_ALGORITHM_CRC_CCITT")
            == select(ALPHA, FLOW, MEMBERS, algorithm="crc16_ccitt") == "10.9.0.2")


def test_seed_wider_than_algorithm():
    k = key(FLOW, load_sets()[ALPHA]["fields"])
    assert crc16_ccitt(k, 0x5A5A5A5A) == crc16_ccitt(k, 0xFFFF5A5A) == crc16_ccitt(k, 0x5A5A)
    assert crc32c(k, 0x5A5A5A5A) == crc32c(k, 0x1_5A5A5A5A) == crc32c(k, 0xFF_5A5A5A5A)
    assert crc32c(k, 0x5A5A5A5A) != crc32c(k, 0x5A5A)


@pytest.mark.parametrize("bad", ["10", "010", "0X10", " 0x10", "0x", "0x1_0", "-0x1", "0x100000000", 16])
def test_seed_parse_rejects(bad):
    with pytest.raises(ValueError):
        ecmp.parse_seed(bad)


def test_seed_parse_accepts_hex():
    assert ecmp.parse_seed("0x5A5A5A5A") == 0x5A5A5A5A
    assert ecmp.parse_seed("0x1d0f") == 0x1D0F


def test_load_sets_rejects_bad_files(tmp_path):
    def write(d):
        p = tmp_path / "s.json"
        p.write_text(json.dumps({"p": d}))
        return p
    ok = {"algorithm": "crc32c", "seed": "0x1", "fields": ["src_ip"]}
    assert load_sets(write(ok))["p"]["seed"] == 1
    for bad in ({**ok, "seed": "17"}, {**ok, "seed": 17}, {**ok, "algorithm": "xor"},
                {**ok, "fields": []}, {**ok, "fields": ["src_ip", "src_ip"]},
                {**ok, "fields": ["vlan"]}):
        with pytest.raises(ValueError):
            load_sets(write(bad))


def test_duplicate_members_dedup_by_address():
    dup = ["10.9.0.2", "10.9.0.1", "10.9.0.2"]
    assert ecmp.sort_members(dup) == ["10.9.0.1", "10.9.0.2"]
    for p, want in ((ALPHA, "10.9.0.1"), (BETA, "10.9.0.2")):
        assert select(p, FLOW, dup) == select(p, FLOW, MEMBERS) == want


def test_ipv6_members_and_proto_is_base_header():
    m = ["fd00:9::2", "fd00:9::1"]
    v6 = Flow("fd00::1", "fd00::2", 17, 40000, 53)
    assert select(ALPHA, v6, m) == "fd00:9::1" and select(BETA, v6, m) == "fd00:9::2"
    # base Next Header = 44 (fragment) / 0 (hop-by-hop): proto taken as is, ports 0
    ext = Flow("fd00::1", "fd00::2", 44, 40000, 53)
    assert key(ext, ["proto", "src_port", "dst_port"]) == bytes([44, 0, 0, 0, 0])


def test_image_and_sai_vpp_use_the_spec_path():
    """Spec 8: the hash sets are installed as /usr/share/mirswitch/hash-sets.json, which is
    the file patches/sairedis/0002 reads, and both platforms' sets are in it."""
    root = Path(__file__).resolve().parents[2]
    dockerfile = (root / "lab/images/mirswitch/Dockerfile").read_text(encoding="utf-8")
    assert ("install -m 644 /usr/share/mirswitch/src/mirswitch/hwmodel/hash_sets.json "
            "/usr/share/mirswitch/hash-sets.json") in dockerfile
    patch = (root / "patches/sairedis/0002-mirsw-platform-hash-set.patch").read_text(encoding="utf-8")
    assert '"/usr/share/mirswitch/hash-sets.json"' in patch
    assert '"/etc/mirswitch/platform"' in patch
    series = (root / "patches/sairedis/series").read_text(encoding="utf-8").split()
    assert "0002-mirsw-platform-hash-set.patch" in series
    assert set(load_sets()) == {ALPHA, BETA}
