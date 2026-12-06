#include "ShadowFib.h"

#include <arpa/inet.h>

#include <algorithm>
#include <array>
#include <sstream>
#include <tuple>
#include <utility>

namespace mirsw
{

namespace
{
// (family rank, address bytes, text): the text only orders strings that are not addresses.
std::tuple<int, std::array<uint8_t, 16>, std::string> ipKey(const std::string& ip)
{
    std::array<uint8_t, 16> bytes{{}};
    int rank = 2;
    if (inet_pton(AF_INET, ip.c_str(), bytes.data()) == 1)
        rank = 0;
    else if (inet_pton(AF_INET6, ip.c_str(), bytes.data()) == 1)
        rank = 1;
    return std::make_tuple(rank, bytes, ip);
}

bool pathLess(const Path& a, const Path& b)
{
    const auto ka = ipKey(a.ip);
    const auto kb = ipKey(b.ip);
    return ka != kb ? ka < kb : a.rif < b.rif;
}

std::string oidText(Oid id)
{
    std::ostringstream s;
    s << "oid:0x" << std::hex << id;
    return s.str();
}

Result done(Status status, std::vector<VppRouteOp> ops = std::vector<VppRouteOp>())
{
    Result r{status, std::move(ops)};
    return r;
}

Result missingDependency(Oid id)
{
    Result r = done(Status::MissingDependency);
    r.missing = id;
    return r;
}
} // namespace

bool Prefix::operator<(const Prefix& other) const
{
    return std::tie(vrf, cidr) < std::tie(other.vrf, other.cidr);
}

ShadowFib::ShadowFib(size_t tcam_capacity) : m_capacity(tcam_capacity) {}

bool ShadowFib::isTarget(Oid id) const
{
    return m_nexthops.count(id) != 0 || m_groups.count(id) != 0;
}

bool ShadowFib::uses(Oid target, Oid nh) const
{
    if (target == nh)
        return true;
    const auto group = m_groups.find(target);
    if (group == m_groups.end())
        return false;
    for (const auto& member : group->second)
    {
        if (member.second == nh)
            return true;
    }
    return false;
}

std::vector<Path> ShadowFib::pathsOf(Oid target) const
{
    std::vector<Path> paths;
    const auto add = [&](Oid id) {
        const NextHop& nh = m_nexthops.at(id).nh;
        paths.push_back(Path{nh.ip, nh.rif});
    };
    const auto group = m_groups.find(target);
    if (group == m_groups.end())
    {
        add(target);
    }
    else
    {
        for (const auto& member : group->second)
            add(member.second);
        std::sort(paths.begin(), paths.end(), pathLess);
    }
    return paths;
}

VppRouteOp ShadowFib::makeOp(OpKind kind, const Prefix& p, Oid target) const
{
    return VppRouteOp{kind, p, pathsOf(target)};
}

// target is a next hop (its direct and group users) or a group (its users)
std::vector<VppRouteOp> ShadowFib::replaceUsersOf(Oid target) const
{
    std::vector<VppRouteOp> ops;
    for (const auto& prefix : m_prefixes)
    {
        if (uses(prefix.second, target))
            ops.push_back(makeOp(OpKind::Replace, prefix.first, prefix.second));
    }
    return ops;
}

Result ShadowFib::addNextHop(Oid id, NextHop nh)
{
    if (isTarget(id))
        return done(Status::Exists);
    // the lowest free slot; with none free the table is dense and grows by one
    const bool reuse = !m_freeIndices.empty();
    const size_t index = reuse ? *m_freeIndices.begin() : m_nexthops.size();
    m_nexthops.emplace(id, NextHopEntry{std::move(nh), index});
    if (reuse)
        m_freeIndices.erase(m_freeIndices.begin()); // only now: emplace may throw
    return done(Status::Ok);
}

Result ShadowFib::setNextHop(Oid id, NextHop nh)
{
    const auto it = m_nexthops.find(id);
    if (it == m_nexthops.end())
        return done(Status::NotFound);
    std::swap(it->second.nh, nh);
    try
    {
        return done(Status::Ok, replaceUsersOf(id));
    }
    catch (...)
    {
        std::swap(it->second.nh, nh); // a failed call changes nothing
        throw;
    }
}

Result ShadowFib::removeNextHop(Oid id)
{
    const auto it = m_nexthops.find(id);
    if (it == m_nexthops.end())
        return done(Status::NotFound);
    for (const auto& prefix : m_prefixes)
    {
        if (prefix.second == id)
            return done(Status::InUse);
    }
    for (const auto& group : m_groups)
    {
        if (uses(group.first, id))
            return done(Status::InUse);
    }
    m_freeIndices.insert(it->second.index);
    m_nexthops.erase(it);
    return done(Status::Ok);
}

Result ShadowFib::addGroup(Oid id)
{
    if (isTarget(id))
        return done(Status::Exists);
    m_groups.emplace(id, Members());
    return done(Status::Ok);
}

Result ShadowFib::addGroupMember(Oid group, Oid member_id, Oid nh)
{
    const auto it = m_groups.find(group);
    if (it == m_groups.end())
        return missingDependency(group);
    if (it->second.count(member_id) != 0)
        return done(Status::Exists);
    if (m_nexthops.count(nh) == 0)
        return missingDependency(nh);
    it->second.emplace(member_id, nh);
    return done(Status::Ok, replaceUsersOf(group));
}

Result ShadowFib::removeGroupMember(Oid group, Oid member_id)
{
    const auto it = m_groups.find(group);
    if (it == m_groups.end() || it->second.erase(member_id) == 0)
        return done(Status::NotFound);
    return done(Status::Ok, replaceUsersOf(group));
}

Result ShadowFib::removeGroup(Oid id)
{
    const auto it = m_groups.find(id);
    if (it == m_groups.end())
        return done(Status::NotFound);
    if (!it->second.empty())
        return done(Status::InUse);
    for (const auto& prefix : m_prefixes)
    {
        if (prefix.second == id)
            return done(Status::InUse);
    }
    m_groups.erase(it);
    return done(Status::Ok);
}

Result ShadowFib::addPrefix(Prefix p, Oid target)
{
    if (m_prefixes.count(p) != 0)
        return done(Status::Exists);
    if (m_prefixes.size() >= m_capacity)
        return done(Status::TableFull);
    if (!isTarget(target))
        return missingDependency(target);
    m_prefixes.emplace(p, target);
    return done(Status::Ok, {makeOp(OpKind::Add, p, target)});
}

Result ShadowFib::setPrefix(Prefix p, Oid target)
{
    const auto it = m_prefixes.find(p);
    if (it == m_prefixes.end())
        return done(Status::NotFound);
    if (!isTarget(target))
        return missingDependency(target);
    it->second = target;
    return done(Status::Ok, {makeOp(OpKind::Replace, p, target)});
}

Result ShadowFib::removePrefix(Prefix p)
{
    const auto it = m_prefixes.find(p);
    if (it == m_prefixes.end())
        return done(Status::NotFound);
    VppRouteOp op = makeOp(OpKind::Del, p, it->second);
    m_prefixes.erase(it);
    return done(Status::Ok, {std::move(op)});
}

size_t ShadowFib::used() const { return m_prefixes.size(); }

size_t ShadowFib::capacity() const { return m_capacity; }

void ShadowFib::setCapacity(size_t capacity) { m_capacity = capacity; }

nlohmann::json ShadowFib::snapshot() const
{
    using nlohmann::json;

    json prefixes = json::array();
    for (const auto& prefix : m_prefixes)
    {
        json entry = {{"vrf", prefix.first.vrf}, {"prefix", prefix.first.cidr}};
        const auto nh = m_nexthops.find(prefix.second);
        if (nh != m_nexthops.end())
            entry["nh_index"] = nh->second.index;
        else
            entry["group"] = oidText(prefix.second);
        prefixes.push_back(std::move(entry));
    }

    std::map<size_t, json> byIndex;
    for (const auto& nh : m_nexthops)
    {
        byIndex[nh.second.index] = {{"index", nh.second.index},
                                    {"id", oidText(nh.first)},
                                    {"ip", nh.second.nh.ip},
                                    {"rif", oidText(nh.second.nh.rif)}};
    }
    json nexthops = json::array();
    for (auto& entry : byIndex)
        nexthops.push_back(std::move(entry.second));

    json groups = json::array();
    for (const auto& group : m_groups)
    {
        json members = json::array();
        for (const auto& member : group.second)
        {
            members.push_back({{"id", oidText(member.first)},
                               {"nh", oidText(member.second)},
                               {"nh_index", m_nexthops.at(member.second).index}});
        }
        groups.push_back({{"id", oidText(group.first)}, {"members", std::move(members)}});
    }

    return {{"prefixes", std::move(prefixes)},
            {"nexthops", std::move(nexthops)},
            {"groups", std::move(groups)}};
}

} // namespace mirsw
