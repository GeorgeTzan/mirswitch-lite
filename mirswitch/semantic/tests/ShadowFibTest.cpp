#include "ShadowFib.h"

#include <gtest/gtest.h>

#include <cstdio>
#include <string>

using namespace mirsw;

namespace
{
const Oid NH1 = 0x4000000000001ULL;
const Oid NH2 = 0x4000000000002ULL;
const Oid GRP = 0x5000000000001ULL;
const Oid RIF = 0x6000000000001ULL;

Prefix pfx(const std::string& cidr, uint32_t vrf = 0) { return Prefix{vrf, cidr}; }

std::string numbered(int i)
{
    char buf[32];
    std::snprintf(buf, sizeof(buf), "10.%03d.%03d.0/24", i / 256, i % 256);
    return buf;
}

void addTwoNextHops(ShadowFib& fib)
{
    ASSERT_EQ(fib.addNextHop(NH1, NextHop{"10.0.0.1", RIF}).status, Status::Ok);
    ASSERT_EQ(fib.addNextHop(NH2, NextHop{"10.0.0.2", RIF}).status, Status::Ok);
}
}

TEST(ShadowFib, InsertNextHopThenPrefixEmitsAdd)
{
    ShadowFib fib(16);
    EXPECT_TRUE(fib.addNextHop(NH1, NextHop{"10.0.0.1", RIF}).ops.empty());
    const Result r = fib.addPrefix(pfx("192.168.1.0/24", 3), NH1);
    ASSERT_EQ(r.status, Status::Ok);
    ASSERT_EQ(r.ops.size(), 1u);
    EXPECT_EQ(r.ops[0].kind, OpKind::Add);
    EXPECT_EQ(r.ops[0].prefix.vrf, 3u);
    EXPECT_EQ(r.ops[0].prefix.cidr, "192.168.1.0/24");
    ASSERT_EQ(r.ops[0].paths.size(), 1u);
    EXPECT_EQ(r.ops[0].paths[0].ip, "10.0.0.1");
    EXPECT_EQ(r.ops[0].paths[0].rif, RIF);
}

TEST(ShadowFib, PrefixBeforeNextHopIsMissingDependency)
{
    ShadowFib fib(16);
    const Result r = fib.addPrefix(pfx("192.168.1.0/24"), NH1);
    EXPECT_EQ(r.status, Status::MissingDependency);
    EXPECT_EQ(r.missing, NH1);
    EXPECT_TRUE(r.ops.empty());
    EXPECT_EQ(fib.used(), 0u);
}

TEST(ShadowFib, ModifyNextHopTouchesOnlyUsers)
{
    ShadowFib fib(2000);
    addTwoNextHops(fib);
    for (int i = 999; i >= 0; --i)
        ASSERT_EQ(fib.addPrefix(pfx(numbered(i)), NH1).status, Status::Ok);
    for (int i = 1000; i < 1010; ++i)
        ASSERT_EQ(fib.addPrefix(pfx(numbered(i)), NH2).status, Status::Ok);

    const Result r = fib.setNextHop(NH1, NextHop{"10.0.0.9", RIF});
    ASSERT_EQ(r.status, Status::Ok);
    ASSERT_EQ(r.ops.size(), 1000u);
    for (size_t i = 0; i < r.ops.size(); ++i)
    {
        EXPECT_EQ(r.ops[i].kind, OpKind::Replace);
        EXPECT_EQ(r.ops[i].prefix.cidr, numbered(static_cast<int>(i)));
        ASSERT_EQ(r.ops[i].paths.size(), 1u);
        EXPECT_EQ(r.ops[i].paths[0].ip, "10.0.0.9");
    }
}

TEST(ShadowFib, GroupFlattensToMultipath)
{
    ShadowFib fib(16);
    addTwoNextHops(fib);
    ASSERT_EQ(fib.addGroup(GRP).status, Status::Ok);
    ASSERT_EQ(fib.addGroupMember(GRP, 1, NH2).status, Status::Ok);
    ASSERT_EQ(fib.addGroupMember(GRP, 2, NH1).status, Status::Ok);
    const Result r = fib.addPrefix(pfx("192.168.1.0/24"), GRP);
    ASSERT_EQ(r.status, Status::Ok);
    ASSERT_EQ(r.ops.size(), 1u);
    EXPECT_EQ(r.ops[0].kind, OpKind::Add);
    ASSERT_EQ(r.ops[0].paths.size(), 2u);
    EXPECT_EQ(r.ops[0].paths[0].ip, "10.0.0.1");
    EXPECT_EQ(r.ops[0].paths[1].ip, "10.0.0.2");
}

TEST(ShadowFib, GroupMemberAddReplacesUsers)
{
    ShadowFib fib(16);
    addTwoNextHops(fib);
    fib.addGroup(GRP);
    fib.addGroupMember(GRP, 1, NH1);
    fib.addPrefix(pfx("192.168.2.0/24"), GRP);
    fib.addPrefix(pfx("192.168.1.0/24"), GRP);
    fib.addPrefix(pfx("192.168.3.0/24"), NH1);

    const Result r = fib.addGroupMember(GRP, 2, NH2);
    ASSERT_EQ(r.status, Status::Ok);
    ASSERT_EQ(r.ops.size(), 2u);
    EXPECT_EQ(r.ops[0].prefix.cidr, "192.168.1.0/24");
    EXPECT_EQ(r.ops[1].prefix.cidr, "192.168.2.0/24");
    for (const auto& op : r.ops)
    {
        EXPECT_EQ(op.kind, OpKind::Replace);
        EXPECT_EQ(op.paths.size(), 2u);
    }

    const Result removed = fib.removeGroupMember(GRP, 1);
    ASSERT_EQ(removed.ops.size(), 2u);
    ASSERT_EQ(removed.ops[0].paths.size(), 1u);
    EXPECT_EQ(removed.ops[0].paths[0].ip, "10.0.0.2");
}

TEST(ShadowFib, ModifyNextHopReachesGroupUsers)
{
    ShadowFib fib(16);
    addTwoNextHops(fib);
    fib.addGroup(GRP);
    fib.addGroupMember(GRP, 1, NH1);
    fib.addGroupMember(GRP, 2, NH2);
    fib.addPrefix(pfx("192.168.1.0/24"), GRP);
    fib.addPrefix(pfx("192.168.2.0/24"), NH2);
    const Result r = fib.setNextHop(NH1, NextHop{"10.0.0.3", RIF});
    ASSERT_EQ(r.ops.size(), 1u);
    ASSERT_EQ(r.ops[0].paths.size(), 2u);
    EXPECT_EQ(r.ops[0].paths[0].ip, "10.0.0.2");
    EXPECT_EQ(r.ops[0].paths[1].ip, "10.0.0.3");
}

TEST(ShadowFib, RemoveInUseNextHop)
{
    ShadowFib fib(16);
    addTwoNextHops(fib);
    fib.addPrefix(pfx("192.168.1.0/24"), NH1);
    fib.addGroup(GRP);
    fib.addGroupMember(GRP, 1, NH2);
    EXPECT_EQ(fib.removeNextHop(NH1).status, Status::InUse);
    EXPECT_EQ(fib.removeNextHop(NH2).status, Status::InUse);
    EXPECT_EQ(fib.removeGroup(GRP).status, Status::InUse); // still has a member
    fib.removeGroupMember(GRP, 1);
    fib.addPrefix(pfx("192.168.2.0/24"), GRP);
    EXPECT_EQ(fib.removeGroup(GRP).status, Status::InUse); // a prefix points at it
    fib.removePrefix(pfx("192.168.2.0/24"));
    fib.removePrefix(pfx("192.168.1.0/24"));
    EXPECT_EQ(fib.removeGroup(GRP).status, Status::Ok);
    EXPECT_EQ(fib.removeNextHop(NH1).status, Status::Ok);
    EXPECT_EQ(fib.removeNextHop(NH2).status, Status::Ok);
}

TEST(ShadowFib, SetAndRemovePrefixOps)
{
    ShadowFib fib(1);
    addTwoNextHops(fib);
    fib.addPrefix(pfx("192.168.1.0/24"), NH1);
    const Result set = fib.setPrefix(pfx("192.168.1.0/24"), NH2); // allowed on a full table
    ASSERT_EQ(set.ops.size(), 1u);
    EXPECT_EQ(set.ops[0].kind, OpKind::Replace);
    EXPECT_EQ(set.ops[0].paths.at(0).ip, "10.0.0.2");
    const Result del = fib.removePrefix(pfx("192.168.1.0/24"));
    ASSERT_EQ(del.ops.size(), 1u);
    EXPECT_EQ(del.ops[0].kind, OpKind::Del);
    EXPECT_EQ(del.ops[0].paths.at(0).ip, "10.0.0.2"); // what is being removed
    EXPECT_EQ(fib.used(), 0u);
}

TEST(ShadowFib, ErrorsLeaveTablesUnchanged)
{
    ShadowFib fib(16);
    addTwoNextHops(fib);
    fib.addGroup(GRP);
    fib.addGroupMember(GRP, 1, NH1);
    fib.addPrefix(pfx("192.168.1.0/24"), NH1);
    const auto before = fib.snapshot();

    EXPECT_EQ(fib.addNextHop(NH1, NextHop{"10.9.9.9", RIF}).status, Status::Exists);
    EXPECT_EQ(fib.addNextHop(GRP, NextHop{"10.9.9.9", RIF}).status, Status::Exists);
    EXPECT_EQ(fib.addGroup(GRP).status, Status::Exists);
    EXPECT_EQ(fib.addGroup(NH1).status, Status::Exists);
    EXPECT_EQ(fib.addGroupMember(GRP, 1, NH2).status, Status::Exists);
    EXPECT_EQ(fib.addPrefix(pfx("192.168.1.0/24"), NH2).status, Status::Exists);
    EXPECT_EQ(fib.setNextHop(99, NextHop{"10.9.9.9", RIF}).status, Status::NotFound);
    EXPECT_EQ(fib.removeNextHop(99).status, Status::NotFound);
    EXPECT_EQ(fib.removeGroup(99).status, Status::NotFound);
    EXPECT_EQ(fib.removeGroupMember(99, 1).status, Status::NotFound);
    EXPECT_EQ(fib.removeGroupMember(GRP, 99).status, Status::NotFound);
    EXPECT_EQ(fib.setPrefix(pfx("192.168.9.0/24"), NH1).status, Status::NotFound);
    EXPECT_EQ(fib.removePrefix(pfx("192.168.1.0/24", 1)).status, Status::NotFound);
    EXPECT_EQ(fib.setPrefix(pfx("192.168.1.0/24"), 99).missing, 99u);
    EXPECT_EQ(fib.addGroupMember(98, 2, NH1).missing, 98u);
    EXPECT_EQ(fib.addGroupMember(GRP, 2, 97).missing, 97u);

    EXPECT_EQ(fib.snapshot(), before);
}

TEST(ShadowFib, TableFullAtCapacity)
{
    ShadowFib fib(2);
    addTwoNextHops(fib);
    EXPECT_EQ(fib.capacity(), 2u);
    EXPECT_EQ(fib.addPrefix(pfx("192.168.1.0/24"), NH1).status, Status::Ok);
    EXPECT_EQ(fib.addPrefix(pfx("192.168.2.0/24"), NH1).status, Status::Ok);
    const Result r = fib.addPrefix(pfx("192.168.3.0/24"), NH1);
    EXPECT_EQ(r.status, Status::TableFull);
    EXPECT_TRUE(r.ops.empty());
    EXPECT_EQ(fib.used(), 2u);
    // a full table answers at once, even if the next hop has not arrived yet
    EXPECT_EQ(fib.addPrefix(pfx("192.168.3.0/24"), 99).status, Status::TableFull);
}

TEST(ShadowFib, RouteFlapKeepsCountExact)
{
    ShadowFib fib(1);
    addTwoNextHops(fib);
    const Prefix p = pfx("192.168.1.0/24");
    for (int i = 0; i < 1000; ++i)
    {
        if (i != 0)
        {
            ASSERT_EQ(fib.removePrefix(p).status, Status::Ok);
        }
        ASSERT_EQ(fib.addPrefix(p, NH1).status, Status::Ok);
        ASSERT_EQ(fib.removePrefix(p).status, Status::Ok);
        ASSERT_EQ(fib.used(), 0u);
        ASSERT_EQ(fib.addPrefix(p, NH1).status, Status::Ok);
        ASSERT_EQ(fib.used(), 1u);
    }
    EXPECT_EQ(fib.used(), 1u);
}

TEST(ShadowFib, CapacityLoweredBelowUsage)
{
    ShadowFib fib(10);
    addTwoNextHops(fib);
    for (int i = 0; i < 5; ++i)
        ASSERT_EQ(fib.addPrefix(pfx(numbered(i)), NH1).status, Status::Ok);
    fib.setCapacity(3);
    EXPECT_EQ(fib.capacity(), 3u);
    EXPECT_EQ(fib.used(), 5u);
    EXPECT_EQ(fib.addPrefix(pfx(numbered(5)), NH1).status, Status::TableFull);
    for (int i = 0; i < 3; ++i)
        ASSERT_EQ(fib.removePrefix(pfx(numbered(i))).status, Status::Ok);
    EXPECT_EQ(fib.addPrefix(pfx(numbered(5)), NH1).status, Status::Ok);
    EXPECT_EQ(fib.used(), 3u);
}

TEST(ShadowFib, SnapshotShowsTwoLevels)
{
    ShadowFib fib(16);
    addTwoNextHops(fib);
    fib.addGroup(GRP);
    fib.addGroupMember(GRP, 7, NH1);
    fib.addPrefix(pfx("192.168.1.0/24"), NH2);
    fib.addPrefix(pfx("192.168.2.0/24"), GRP);

    const nlohmann::json s = fib.snapshot();
    ASSERT_EQ(s.at("prefixes").size(), 2u);
    const auto& direct = s.at("prefixes").at(0);
    EXPECT_EQ(direct.at("prefix"), "192.168.1.0/24");
    EXPECT_EQ(direct.at("vrf"), 0);
    EXPECT_EQ(direct.count("group"), 0u);
    bool found = false;
    for (const auto& e : s.at("nexthops"))
    {
        if (e.at("index") == direct.at("nh_index"))
        {
            found = true;
            EXPECT_EQ(e.at("ip"), "10.0.0.2");
            EXPECT_EQ(e.at("rif"), "oid:0x6000000000001");
        }
    }
    EXPECT_TRUE(found);
    EXPECT_EQ(s.at("prefixes").at(1).at("group"), "oid:0x5000000000001");
    EXPECT_EQ(s.at("prefixes").at(1).count("nh_index"), 0u);
    ASSERT_EQ(s.at("groups").size(), 1u);
    EXPECT_EQ(s.at("groups").at(0).at("members").at(0).at("nh_index"), 0);
}

TEST(ShadowFib, NextHopIndexIsDenseAndReused)
{
    ShadowFib fib(16);
    for (Oid id = 1; id <= 3; ++id)
        fib.addNextHop(id, NextHop{"10.0.0." + std::to_string(id), RIF});
    fib.removeNextHop(2);
    fib.addNextHop(4, NextHop{"10.0.0.4", RIF});
    fib.addNextHop(5, NextHop{"10.0.0.5", RIF});
    fib.setNextHop(1, NextHop{"10.0.0.11", RIF}); // keeps its index

    const nlohmann::json s = fib.snapshot();
    const char* expected[] = {"10.0.0.11", "10.0.0.4", "10.0.0.3", "10.0.0.5"};
    ASSERT_EQ(s.at("nexthops").size(), 4u);
    for (size_t i = 0; i < 4; ++i)
    {
        EXPECT_EQ(s.at("nexthops").at(i).at("index"), i);
        EXPECT_EQ(s.at("nexthops").at(i).at("ip"), expected[i]);
    }
}

TEST(ShadowFib, PathsSortByNumericAddress)
{
    ShadowFib fib(16);
    fib.addNextHop(1, NextHop{"10.0.0.10", RIF});
    fib.addNextHop(2, NextHop{"10.0.0.9", RIF});
    fib.addNextHop(3, NextHop{"fc00::10", RIF});
    fib.addNextHop(4, NextHop{"fc00::9", RIF});
    fib.addGroup(GRP);
    for (Oid nh = 1; nh <= 4; ++nh)
        fib.addGroupMember(GRP, nh, nh);
    const Result r = fib.addPrefix(pfx("192.168.1.0/24"), GRP);
    const char* expected[] = {"10.0.0.9", "10.0.0.10", "fc00::9", "fc00::10"};
    ASSERT_EQ(r.ops.at(0).paths.size(), 4u);
    for (size_t i = 0; i < 4; ++i)
        EXPECT_EQ(r.ops[0].paths[i].ip, expected[i]);
}
