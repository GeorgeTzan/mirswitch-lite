// The platform's ECMP hash set and its SAI overrides (eVPP; docs/ecmp-hash.md
// sections 5, 6 and 8). Plain C++ with no SAI or VPP headers: SAI-VPP
// (patches/sairedis/0002, SwitchVppHash.cpp) gives it the hash-set file, the platform name,
// the list of FIB tables and a function that puts a set on one table in VPP; the decisions
// (file validation, which algorithm a SAI value means, all-or-none replace with rollback)
// are made here, so they are unit-tested (tests/MirswHashTest.cpp). Not thread-safe.
#pragma once

#include <cstdint>
#include <functional>
#include <set>
#include <string>
#include <utility>

namespace mirsw
{

struct HashSet
{
    bool active = false;   // a platform set is in effect; false: `algo none` (VPP default)
    std::string algo;      // "crc32c" or "crc16_ccitt"
    uint32_t seed = 0;
    std::string fields;    // "src_ip,dst_ip,..." in the file's order

    bool operator==(const HashSet& o) const
    {
        return active == o.active && algo == o.algo && seed == o.seed && fields == o.fields;
    }
};

// Spec 8: "0x" then one or more hex digits, nothing else; the value fits 32 bits.
bool parseHashSeed(const std::string& text, uint32_t& seed);

// The set of `platform` in the hash-set file `json`. Throws std::runtime_error (the reason)
// when the file is invalid: any invalid entry makes the whole file invalid (spec 8).
// Returns an inactive set when the file has no entry for the platform.
HashSet hashSetFor(const std::string& json, const std::string& platform);

// The VPP CLI command that puts `set` on table `table` (both protocols), as eVPP parses it.
std::string hashSetCommand(uint32_t table, const HashSet& set);

enum class HashResult
{
    Ok,            // every table has the new set
    NoSet,         // no platform set: the caller keeps upstream's behaviour
    NotSupported,  // refused (spec 5), nothing changed
    Failed,        // a table refused it; the tables already changed got the old set back
};

class HashTables
{
public:
    // Puts a set on one table; false and `error` when VPP refuses it.
    using Apply = std::function<bool(uint32_t table, const HashSet& set, std::string& error)>;

    explicit HashTables(Apply apply) : m_apply(std::move(apply)) {}

    const HashSet& current() const { return m_current; }
    void reset(const HashSet& set) { m_current = set; }

    // SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_SEED: the seed of every table in `tables`; the
    // algorithm and fields stay (spec 5). NoSet without a platform set.
    HashResult setSeed(uint32_t seed, const std::set<uint32_t>& tables, std::string& log);

    // SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_ALGORITHM, by its SAI enum name: CRC -> crc32c,
    // CRC_CCITT -> crc16_ccitt; seed and fields stay. Anything else NotSupported, nothing
    // changes. Without a platform set: NoSet for CRC (the only value SAI-VPP's capability
    // lists then), NotSupported for the rest.
    HashResult setAlgorithm(const std::string& saiName, const std::set<uint32_t>& tables,
                            std::string& log);

    // `set` on every table, all or none (the old set goes back on the tables already done).
    HashResult replace(const HashSet& set, const std::set<uint32_t>& tables, std::string& log);

private:
    Apply m_apply;
    HashSet m_current;
};

}  // namespace mirsw
