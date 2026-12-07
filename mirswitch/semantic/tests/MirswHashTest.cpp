#include "MirswHash.h"

#include <gtest/gtest.h>

#include <map>
#include <set>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

using namespace mirsw;

namespace
{
// mirswitch/hwmodel/hash_sets.json
const char* const SETS = R"({
  "x86_64-mirlab_alpha32-r0": {"algorithm": "crc32c", "seed": "0x5A5A5A5A",
    "fields": ["src_ip", "dst_ip", "proto", "src_port", "dst_port"]},
  "x86_64-mirlab_beta16-r0": {"algorithm": "crc16_ccitt", "seed": "0x1D0F",
    "fields": ["src_ip", "dst_ip", "proto", "dst_port"]}
})";
const char* const ALPHA = "x86_64-mirlab_alpha32-r0";

// A VPP stand-in: the set each table has, the calls made, and tables that refuse.
struct FakeVpp
{
    std::map<uint32_t, HashSet> tables;
    std::vector<std::pair<uint32_t, std::string>> calls;
    std::set<uint32_t> refuse;

    HashTables::Apply apply()
    {
        return [this](uint32_t t, const HashSet& s, std::string& error) {
            calls.emplace_back(t, hashSetCommand(t, s));
            if (refuse.count(t))
            {
                error = "ip6 table " + std::to_string(t) + ": no such table";
                return false;
            }
            tables[t] = s;
            return true;
        };
    }
};

HashSet alpha()
{
    return hashSetFor(SETS, ALPHA);
}

std::string withAlpha(const std::string& entry)
{
    return std::string("{\"") + ALPHA + "\": " + entry + "}";
}
}  // namespace

TEST(MirswHash, SeedForm)
{
    uint32_t s = 0;
    EXPECT_TRUE(parseHashSeed("0x5A5A5A5A", s));
    EXPECT_EQ(s, 0x5A5A5A5Au);
    EXPECT_TRUE(parseHashSeed("0x0000001d0f", s));  // leading zeros, value fits
    EXPECT_EQ(s, 0x1D0Fu);
    for (const char* bad : {"5A5A", "0x", "0X10", " 0x10", "0x10 ", "-0x1", "0x1ffffffff", "0xg"})
        EXPECT_FALSE(parseHashSeed(bad, s)) << bad;
}

TEST(MirswHash, PlatformSets)
{
    HashSet a = alpha();
    EXPECT_TRUE(a.active);
    EXPECT_EQ(a.algo, "crc32c");
    EXPECT_EQ(a.seed, 0x5A5A5A5Au);
    EXPECT_EQ(a.fields, "src_ip,dst_ip,proto,src_port,dst_port");
    HashSet b = hashSetFor(SETS, "x86_64-mirlab_beta16-r0");
    EXPECT_EQ(b.algo, "crc16_ccitt");
    EXPECT_EQ(b.seed, 0x1D0Fu);
    EXPECT_EQ(b.fields, "src_ip,dst_ip,proto,dst_port");
    EXPECT_FALSE(hashSetFor(SETS, "x86_64-mirlab_gamma-r0").active);
    EXPECT_EQ(hashSetCommand(0, a),
              "set mirsw flow-hash table 0 algo crc32c seed 0x5a5a5a5a fields "
              "src_ip,dst_ip,proto,src_port,dst_port");
    EXPECT_EQ(hashSetCommand(7, HashSet()), "set mirsw flow-hash table 7 algo none");
}

TEST(MirswHash, InvalidFileRejectedWhole)
{
    const std::string ok = R"({"algorithm": "crc32c", "seed": "0x1", "fields": ["dst_ip"]})";
    EXPECT_TRUE(hashSetFor(withAlpha(ok), ALPHA).active);
    for (const std::string bad : {
             R"({"algorithm": "xor", "seed": "0x1", "fields": ["dst_ip"]})",
             R"({"algorithm": "crc32c", "seed": "1", "fields": ["dst_ip"]})",
             R"({"algorithm": "crc32c", "seed": 1, "fields": ["dst_ip"]})",
             R"({"algorithm": "crc32c", "seed": "0x1", "fields": []})",
             R"({"algorithm": "crc32c", "seed": "0x1", "fields": ["dst_ip", "dst_ip"]})",
             R"({"algorithm": "crc32c", "seed": "0x1", "fields": ["vlan"]})",
             R"({"algorithm": "crc32c", "seed": "0x1"})"})
        EXPECT_THROW(hashSetFor(withAlpha(bad), ALPHA), std::runtime_error) << bad;
    // another platform's bad entry invalidates the file for this one too
    const std::string mixed = std::string("{\"") + ALPHA + "\": " + ok +
                              R"(, "other": {"algorithm": "crc32c", "seed": "0x1", "fields": []}})";
    EXPECT_THROW(hashSetFor(mixed, ALPHA), std::runtime_error);
    EXPECT_THROW(hashSetFor("not json", ALPHA), std::runtime_error);
    EXPECT_THROW(hashSetFor("[]", ALPHA), std::runtime_error);
}

TEST(MirswHash, SeedOverrideOnEveryTable)
{
    FakeVpp vpp;
    HashTables t(vpp.apply());
    t.reset(alpha());
    std::string log;
    ASSERT_EQ(t.setSeed(10, {0, 1048576}, log), HashResult::Ok) << log;
    HashSet want = alpha();
    want.seed = 10;  // spec 5: algorithm and fields stay
    EXPECT_EQ(t.current(), want);
    EXPECT_EQ(vpp.tables.at(0), want);
    EXPECT_EQ(vpp.tables.at(1048576), want);
    EXPECT_EQ(log, "algo crc32c seed 0xa on 2 table(s)");
}

TEST(MirswHash, AlgorithmOverride)
{
    FakeVpp vpp;
    HashTables t(vpp.apply());
    t.reset(alpha());
    std::string log;
    ASSERT_EQ(t.setAlgorithm("SAI_HASH_ALGORITHM_CRC_CCITT", {0}, log), HashResult::Ok);
    HashSet want = alpha();
    want.algo = "crc16_ccitt";  // the seed stays (eVPP uses its low 16 bits)
    EXPECT_EQ(t.current(), want);
    ASSERT_EQ(t.setAlgorithm("SAI_HASH_ALGORITHM_CRC", {0}, log), HashResult::Ok);
    EXPECT_EQ(t.current(), alpha());
}

TEST(MirswHash, OtherAlgorithmsNotSupportedNothingChanges)
{
    FakeVpp vpp;
    HashTables t(vpp.apply());
    t.reset(alpha());
    std::string log;
    for (const char* sai : {"SAI_HASH_ALGORITHM_XOR", "SAI_HASH_ALGORITHM_RANDOM",
                            "SAI_HASH_ALGORITHM_CRC_32LO", "SAI_HASH_ALGORITHM_CRC_32HI",
                            "SAI_HASH_ALGORITHM_CRC_XOR"})
    {
        EXPECT_EQ(t.setAlgorithm(sai, {0, 5}, log), HashResult::NotSupported) << sai;
        EXPECT_NE(log.find("not supported"), std::string::npos);
    }
    EXPECT_TRUE(vpp.calls.empty());  // VPP never asked
    EXPECT_EQ(t.current(), alpha());
}

TEST(MirswHash, WithoutPlatformSet)
{
    FakeVpp vpp;
    HashTables t(vpp.apply());
    std::string log;
    EXPECT_EQ(t.setSeed(10, {0}, log), HashResult::NoSet);  // upstream's router-id path
    EXPECT_EQ(t.setAlgorithm("SAI_HASH_ALGORITHM_CRC", {0}, log), HashResult::NoSet);
    EXPECT_EQ(t.setAlgorithm("SAI_HASH_ALGORITHM_XOR", {0}, log), HashResult::NotSupported);
    EXPECT_EQ(t.setAlgorithm("SAI_HASH_ALGORITHM_CRC_CCITT", {0}, log), HashResult::NotSupported);
    EXPECT_TRUE(vpp.calls.empty());
}

TEST(MirswHash, RefusedTableRollsBack)
{
    FakeVpp vpp;
    HashTables t(vpp.apply());
    t.reset(alpha());
    vpp.tables[0] = vpp.tables[3] = vpp.tables[9] = alpha();
    vpp.refuse = {9};
    std::string log;
    EXPECT_EQ(t.setSeed(10, {0, 3, 9}, log), HashResult::Failed);
    EXPECT_NE(log.find("table 9:"), std::string::npos) << log;
    // 0 and 3 got seed 10, then the old set back; 9 never changed
    EXPECT_EQ(vpp.tables.at(0), alpha());
    EXPECT_EQ(vpp.tables.at(3), alpha());
    EXPECT_EQ(vpp.tables.at(9), alpha());
    EXPECT_EQ(t.current(), alpha());
    ASSERT_EQ(vpp.calls.size(), 5u);
    EXPECT_EQ(vpp.calls[3].first, 0u);
    EXPECT_EQ(vpp.calls[4].first, 3u);
    EXPECT_NE(vpp.calls[3].second.find("seed 0x5a5a5a5a"), std::string::npos);
}
