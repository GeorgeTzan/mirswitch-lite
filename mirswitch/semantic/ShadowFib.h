// The semantic adaptor's shadow hardware FIB (NSDI '26 MirSwitch §3.3, App. A): a prefix
// table (TCAM) pointing into a next-hop table (SRAM), plus next-hop groups. It decides which
// one-level VPP route operations follow from each SAI request; it carries none of them out.
// A call that does not return Status::Ok changes nothing and has no ops. Not thread-safe.
// No SAI or VPP headers, and kept C++14-clean: libsaivs is built with -std=c++14.
#pragma once

#include <nlohmann/json.hpp>

#include <cstddef>
#include <cstdint>
#include <map>
#include <set>
#include <string>
#include <vector>

namespace mirsw
{

using Oid = uint64_t;

struct NextHop
{
    std::string ip;
    Oid rif = 0;
};

struct Prefix
{
    uint32_t vrf = 0;
    std::string cidr; // compared as text: the caller passes one canonical spelling
    bool operator<(const Prefix& other) const;
};

struct Path
{
    std::string ip;
    Oid rif = 0;
};

enum class OpKind { Add, Replace, Del };

// paths are sorted by ip as a number (IPv4 before IPv6), then rif, so that equal ops compare equal.
// This order is only the logged decision: VPP gets its paths from upstream's per-path adds, so its
// bucket order is VPP's own and must not be assumed to match (read the order from VPP, or sort
// in eVPP). An empty list (the prefix points at a group with no members) means the hardware
// has no next hop for it. A Del carries the paths the prefix had.
struct VppRouteOp
{
    OpKind kind = OpKind::Add;
    Prefix prefix;
    std::vector<Path> paths;
};

enum class Status { Ok, TableFull, InUse, NotFound, MissingDependency, Exists, Error };
// Error: only from PendingQueue, for an attempt that threw or named no missing object.

struct Result
{
    Status status = Status::Ok;
    std::vector<VppRouteOp> ops; // in prefix order
    Oid missing = 0;             // set with MissingDependency
};

class ShadowFib
{
public:
    explicit ShadowFib(size_t tcam_capacity);

    Result addNextHop(Oid id, NextHop nh);
    Result setNextHop(Oid id, NextHop nh); // Replace for every prefix that uses id, directly or via a group
    Result removeNextHop(Oid id);          // InUse if any prefix or group references it

    Result addGroup(Oid id);
    Result addGroupMember(Oid group, Oid member_id, Oid nh); // Replace for every prefix that uses the group
    Result removeGroupMember(Oid group, Oid member_id);
    Result removeGroup(Oid id); // InUse while it has members or a prefix points at it

    // target is a next hop or a group. addPrefix: TableFull when used() >= capacity(),
    // which is reported before a missing target.
    Result addPrefix(Prefix p, Oid target);
    Result setPrefix(Prefix p, Oid target);
    Result removePrefix(Prefix p);

    size_t used() const;
    size_t capacity() const;
    void setCapacity(size_t capacity); // may go below used(): existing prefixes stay

    // {"prefixes": [{vrf, prefix, nh_index | group}], "nexthops": [{index, id, ip, rif}]
    //  (by index), "groups": [{id, members: [{id, nh, nh_index}]}]}.
    // Object ids are "oid:0x..." strings: SAI ids do not fit a JavaScript number.
    nlohmann::json snapshot() const;

private:
    struct NextHopEntry
    {
        NextHop nh;
        size_t index;
    };
    using Members = std::map<Oid, Oid>; // member id -> next hop id

    bool isTarget(Oid id) const;
    bool uses(Oid target, Oid nh) const; // target is nh, or a group containing it
    std::vector<Path> pathsOf(Oid target) const;
    VppRouteOp makeOp(OpKind kind, const Prefix& p, Oid target) const;
    std::vector<VppRouteOp> replaceUsersOf(Oid target) const;

    size_t m_capacity;
    std::map<Oid, NextHopEntry> m_nexthops;
    std::set<size_t> m_freeIndices; // below m_nexthops.size() + m_freeIndices.size()
    std::map<Oid, Members> m_groups;
    std::map<Prefix, Oid> m_prefixes;
};

} // namespace mirsw
