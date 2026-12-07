# MirSwitch-lite ECMP hash specification

Status: normative. This document is the single ground
truth for which ECMP next hop a flow takes. The Python reference model
(`mirswitch/hwmodel/ecmp.py`) and the VPP patch (C) are each written from this
text alone and share no code. If they disagree with this document, they are
wrong, not the document. Keywords MUST / MUST NOT are used in the RFC 2119 sense.

The "hardware" in question is fictional: two MirLab platforms, each with its own
hash set (section 6). The hash sets are shipped as `hash_sets.json` (section 8).

## 1. Notation

- All multi-byte integers in the key are big-endian (network order).
- `‖` is byte concatenation.
- `x ^ y` is bitwise xor, `>>` and `<<` are logical shifts on the stated width,
  `%` is the integer remainder on non-negative integers.
- A CRC result is an unsigned integer (32 bits for `crc32c`, 16 bits for
  `crc16_ccitt`). `h` denotes that integer. It is never byte-swapped and never
  truncated or widened: `h` for `crc16_ccitt` is in `0..65535`, so a 2-member
  route uses `h % 2` on that 16-bit value.

## 2. Flow and input key

A flow is `(src_ip, dst_ip, proto, src_port, dst_port, fragment)`.
`proto` is the IPv4 Protocol field, or for IPv6 the Next Header field of the
**base IPv6 header**, read as is. There is **no extension-header walk**: a packet
whose base Next Header is an extension header (0, 43, 44, 60, ...) has that
value as `proto`, which is neither 6 nor 17, so its ports are 0 (section 2.2).
IPv6 fragments and extension headers are out of scope of this spec beyond that
rule; the C side reads the base header only, and the model's `proto` input is
that same value.

`fragment` is a flag for IPv4: true for a **non-first** IPv4 fragment (fragment
offset != 0). The first fragment (offset 0) carries the L4 header and is treated
as an ordinary packet. For IPv6 the flag is always false.

The hash input is exactly the fields in section 2.3. The IPv6 flow label, DSCP/
TOS, ingress port, VLAN and every other header field are **not** hash inputs.

### 2.1 Field encodings

| field      | IPv4 bytes | IPv6 bytes | encoding                   |
|------------|-----------|-----------|----------------------------|
| `src_ip`   | 4         | 16        | address in network order   |
| `dst_ip`   | 4         | 16        | address in network order   |
| `proto`    | 1         | 1         | unsigned 8-bit             |
| `src_port` | 2         | 2         | unsigned 16-bit big-endian |
| `dst_port` | 2         | 2         | unsigned 16-bit big-endian |

`src_ip` and `dst_ip` are always the same family; the family of the packet picks
4-byte or 16-byte addresses. There is no padding, no length prefix and no
family tag.

### 2.2 Ports

The ports used are the real L4 ports **only if** `proto` is 6 (TCP) or 17 (UDP)
**and** the packet is not a non-first fragment. In every other case (ICMP,
ICMPv6, GRE, ESP, any other protocol, and non-first fragments of any protocol)
**both ports are 0** (`0x0000`). ICMP type/code and identifiers are not used.
This substitution happens before field selection, so a set that keeps a port
field hashes the value 0 for it.

### 2.3 Field selection and order

A hash set has a `fields` list, a subset of
`src_ip, dst_ip, proto, src_port, dst_port`. The key is the concatenation of
exactly the fields in the list, **always in the canonical order**
`src_ip ‖ dst_ip ‖ proto ‖ src_port ‖ dst_port` (the order inside the JSON list
is not significant). A field not in the list contributes no bytes at all (the
key becomes shorter; it is not zero-filled).

Full key (Alpha32), IPv4: 13 bytes; IPv6: 37 bytes. Beta16 (no `src_port`),
IPv4: 11 bytes; IPv6: 35 bytes.

## 3. Algorithms

Both CRCs consume the key bytes in order, first byte first. `seed` is an
unsigned integer; its use is stated per algorithm. Both are defined here as bit
loops so they can be implemented without a library.

### 3.1 `crc32c` (CRC-32C, Castagnoli)

Reflected algorithm, polynomial `0x1EDC6F41` (reflected `0x82F63B78`).

```
reg = 0xFFFFFFFF ^ (seed & 0xFFFFFFFF)
for each byte b:
    reg = reg ^ b                 # b in the low 8 bits
    repeat 8 times:
        if reg & 1: reg = (reg >> 1) ^ 0x82F63B78
        else:       reg = reg >> 1
h = reg ^ 0xFFFFFFFF
```

### 3.2 `crc16_ccitt` (CRC-16/CCITT-FALSE)

Not reflected, polynomial `0x1021`, final xor 0.

```
reg = 0xFFFF ^ (seed & 0xFFFF)    # only the low 16 bits of the seed are used
for each byte b:
    reg = reg ^ (b << 8)
    repeat 8 times:
        if reg & 0x8000: reg = ((reg << 1) ^ 0x1021) & 0xFFFF
        else:            reg = (reg << 1) & 0xFFFF
h = reg
```

### 3.3 Check values

Over the ASCII bytes `123456789` with `seed = 0`:

- `crc32c  = 0xE3069283`
- `crc16_ccitt = 0x29B1`

An implementation MUST reproduce both before anything else is trusted. (With
`seed = 0` the init values are the standard ones, so these are the published
CRC-32C and CRC-16/CCITT-FALSE check values.)

## 4. Member selection

The ECMP members of a route are the next-hop IP addresses of its paths.

1. Duplicates are removed. The dedup key is **the next-hop address alone**: the
   same address reached through two interfaces, or listed twice, or with
   different weights, counts once. There are no weights. (Vector: A.1 with the
   member list `[10.9.0.2, 10.9.0.1, 10.9.0.2]` has n = 2.)
2. The members are sorted **ascending as numbers**, i.e. by the address read as
   an unsigned integer: a 32-bit integer for IPv4, a 128-bit integer for IPv6.
   They are not sorted as strings: `10.0.0.9` sorts before `10.0.0.10`, and
   `fd00::9` before `fd00::10` (0x9 < 0x10). A route's members are all one
   address family; mixed families are not defined.
3. With `n` members (sorted list `members[0..n-1]`) and `n >= 2`, the chosen
   member is `members[h % n]`.
4. With `n == 1` the single member is used and the hash is not evaluated
   (section 7).

When a member is added or removed, the new member list is re-sorted and `h % n`
uses the new `n`; there is no consistent-hashing or flow-stickiness behaviour.
A flow's hash `h` does not depend on the members.

## 5. SAI overrides

These replace parts of the platform's hash set at runtime; the key fields never
change.

- `SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_SEED` (u32) replaces `seed` of the active
  set. For `crc16_ccitt` only its low 16 bits matter (section 3.2).
- `SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_ALGORITHM` replaces `algorithm`:

  | SAI value                      | algorithm     |
  |--------------------------------|---------------|
  | `SAI_HASH_ALGORITHM_CRC`       | `crc32c`      |
  | `SAI_HASH_ALGORITHM_CRC_CCITT` | `crc16_ccitt` |

  Any other value MUST be rejected with `SAI_STATUS_NOT_SUPPORTED` and the
  previous algorithm stays in effect.
- An override replaces only the attribute it names. A seed override keeps the
  algorithm, and an algorithm override keeps the seed (which is then interpreted
  per the new algorithm: low 16 bits for `crc16_ccitt`, all 32 for `crc32c`).

Note (not normative): in this SONiC, orchagent sends the seed override from APPL_DB
`SWITCH_TABLE:switch ecmp_hash_seed`, which `swssconfig` writes; the mlab images write
none, so the platform's seed stays. A full SONiC image loads `switch.json`
(`docker-orchagent/switch.json.j2`) at swss start, which sets `ecmp_hash_seed` to 0, 10
or 25 by device type, so there the platform's seed is replaced at boot, as this section
says. A CRC's seed enters its value linearly: for keys of one length a new seed XORs
every `h` with one constant, so with a power-of-two member count a seed change permutes
members (every flow on member i moves to the same member j) instead of reshuffling them.

## 6. Hash sets

| platform                    | name    | algorithm     | seed         | fields                                      |
|-----------------------------|---------|---------------|--------------|---------------------------------------------|
| `x86_64-mirlab_alpha32-r0`  | Alpha32 | `crc32c`      | `0x5A5A5A5A` | `src_ip, dst_ip, proto, src_port, dst_port` |
| `x86_64-mirlab_beta16-r0`   | Beta16  | `crc16_ccitt` | `0x1D0F`     | `src_ip, dst_ip, proto, dst_port`           |

Beta16 does not look at the source port: flows that differ only in `src_port`
always pick the same member on Beta16.

The stock VPP default hash (stock `vpp` and `vs`) is not part of this package.
It is the baseline the experiments compare against.

## 7. Scope

The hash is evaluated only where a route has more than one path. A single-path
route is unaffected: its one next hop is used and no hash is computed.

## 8. The hash-set package

`mirswitch/hwmodel/hash_sets.json` maps platform name to
`{"algorithm", "seed", "fields"}`. `seed` is a JSON string of the form `0x`
followed by one or more hexadecimal digits and nothing else (no decimal, no
octal, no leading/trailing space, no sign); its value MUST fit in 32 bits. Any
other form makes the file invalid and a reader MUST reject it. `algorithm` MUST
be one of the two names in section 3. `fields` MUST be a non-empty list of
distinct names from `src_ip, dst_ip, proto, src_port, dst_port`; an unknown
name, an empty list or a duplicate makes the set invalid. It is installed on the switch as
`/usr/share/mirswitch/hash-sets.json`. A platform missing from the file has no
hash set (the consumer falls back loudly, outside this spec).

## Appendix A. Worked examples

Members in all examples: `["10.9.0.2", "10.9.0.1"]`, which sort to
`members = [10.9.0.1, 10.9.0.2]` (n = 2). `h % 2 = 0` picks `10.9.0.1`,
`h % 2 = 1` picks `10.9.0.2`.

### A.1 IPv4 UDP 10.1.1.1:40000 -> 10.2.2.2:53 (proto 17), not a fragment

Field bytes: `src_ip = 0a 01 01 01`, `dst_ip = 0a 02 02 02`, `proto = 11`,
`src_port = 40000 = 0x9C40 -> 9c 40`, `dst_port = 53 = 0x0035 -> 00 35`.

**Alpha32** (`crc32c`, seed `0x5A5A5A5A`). Key (13 bytes):
`0a0101010a020202 11 9c40 0035` = `0a0101010a020202119c400035`.
Init `reg = 0xFFFFFFFF ^ 0x5A5A5A5A = 0xA5A5A5A5`. Register after each byte
(before the final xor):

| after byte | byte | reg        |
|-----------:|:----:|------------|
| 0 (init)   |      | `a5a5a5a5` |
| 1          | 0a   | `fcfd2c27` |
| 2          | 01   | `06e0941a` |
| 3          | 01   | `89d18cc0` |
| 4          | 01   | `316f744b` |
| 5          | 0a   | `b321f1cb` |
| 6          | 02   | `bb8cdcf9` |
| 7          | 02   | `6a5c4892` |
| 8          | 02   | `92c2a05f` |
| 9          | 11   | `ed91603b` |
| 10         | 9c   | `766c402d` |
| 11         | 40   | `de98b3f1` |
| 12         | 00   | `01db74c5` |
| 13         | 35   | `f36fb401` |

`h = 0xf36fb401 ^ 0xFFFFFFFF = 0x0c904bfe = 210783230`.
`h % 2 = 0`, so the chosen member is **10.9.0.1**.

**Beta16** (`crc16_ccitt`, seed `0x1D0F`). Key (11 bytes, no `src_port`):
`0a0101010a020202 11 0035` = `0a0101010a020202110035`.
Init `reg = 0xFFFF ^ 0x1D0F = 0xE2F0`. Register after each byte:

| after byte | byte | reg    |
|-----------:|:----:|--------|
| 0 (init)   |      | `e2f0` |
| 1          | 0a   | `8c26` |
| 2          | 01   | `6625` |
| 3          | 01   | `3941` |
| 4          | 01   | `f65b` |
| 5          | 0a   | `7593` |
| 6          | 02   | `9d70` |
| 7          | 02   | `0256` |
| 8          | 02   | `5600` |
| 9          | 11   | `3823` |
| 10         | 00   | `945b` |
| 11         | 35   | `fecb` |

`h = 0xfecb = 65227`. `h % 2 = 1`, so the chosen member is **10.9.0.2**.

The two sets choose different members for this flow.

### A.2 Same addresses, proto 1 (ICMP), ports given as 1234 and 80

Ports are forced to 0 (section 2.2), so the result does not depend on them.

- Alpha32 key: `0a0101010a0202020100000000` (13 bytes), `h = 0x7767dd4e`,
  `h % 2 = 0` -> 10.9.0.1.
- Beta16 key: `0a0101010a020202010000` (11 bytes), `h = 0xdb5e`,
  `h % 2 = 0` -> 10.9.0.1.

### A.3 Same as A.1 but a non-first fragment (`fragment = true`)

Ports forced to 0 although `proto` is 17.

- Alpha32 key: `0a0101010a0202021100000000`, `h = 0xf845bc9d`,
  `h % 2 = 1` -> 10.9.0.2.
- Beta16 key: `0a0101010a020202110000`, `h = 0x983d`,
  `h % 2 = 1` -> 10.9.0.2.

### A.4 IPv6 UDP fd00::1 port 40000 -> fd00::2 port 53

`fd00::1` is `fd00 0000 0000 0000 0000 0000 0000 0001` (16 bytes), likewise
`fd00::2`.

IPv6 members for this example: `[fd00:9::2, fd00:9::1]`, sorted
`[fd00:9::1, fd00:9::2]`.

- Alpha32 key (37 bytes):
  `fd000000000000000000000000000001 fd000000000000000000000000000002 11 9c40 0035`,
  `h = 0x1d952c6a`, `h % 2 = 0` -> fd00:9::1.
- Beta16 key (35 bytes):
  `fd000000000000000000000000000001 fd000000000000000000000000000002 11 0035`,
  `h = 0xe329`, `h % 2 = 1` -> fd00:9::2.

### A.5 Overrides on the A.1 flow, Alpha32 set

Members as at the top (`[10.9.0.1, 10.9.0.2]` sorted).

- Seed override `0x12345678`: `h = 0x42cbef41`, `h % 2 = 1` -> 10.9.0.2.
- Algorithm override `SAI_HASH_ALGORITHM_CRC_CCITT` (seed stays `0x5A5A5A5A`,
  so the CRC-16 seed is `0x5A5A`): the key stays the 13-byte Alpha32 key and
  `h = 0xf023`, `h % 2 = 1` -> 10.9.0.2.
- Seed wider than the algorithm: for `crc16_ccitt`, seeds `0x5A5A5A5A` and
  `0xFFFF5A5A` both act as `0x5A5A`; a crc32c seed given above 32 bits keeps
  only its low 32 bits.
- Rejected override: `SAI_HASH_ALGORITHM_XOR` -> `SAI_STATUS_NOT_SUPPORTED`; the
  algorithm stays as it was and A.1 still picks 10.9.0.1.

### A.6 Reference code (no CRC library)

The numbers above were produced by this inline code and cross-checked by a
table-driven implementation in the unit tests.

```python
def crc32c(data, seed=0):
    reg = (0xFFFFFFFF ^ seed) & 0xFFFFFFFF
    for b in data:
        reg ^= b
        for _ in range(8):
            reg = (reg >> 1) ^ 0x82F63B78 if reg & 1 else reg >> 1
    return reg ^ 0xFFFFFFFF

def crc16_ccitt(data, seed=0):
    reg = 0xFFFF ^ (seed & 0xFFFF)
    for b in data:
        reg ^= b << 8
        for _ in range(8):
            reg = ((reg << 1) ^ 0x1021) & 0xFFFF if reg & 0x8000 else (reg << 1) & 0xFFFF
    return reg

assert crc32c(b"123456789") == 0xE3069283
assert crc16_ccitt(b"123456789") == 0x29B1
```
