#include "MirswHash.h"

#include <nlohmann/json.hpp>

#include <cctype>
#include <cstdio>
#include <stdexcept>
#include <utility>
#include <vector>

namespace mirsw
{

namespace
{
const char* const FIELD_NAMES[] = {"src_ip", "dst_ip", "proto", "src_port", "dst_port"};

std::string hex(uint32_t v)
{
    char buf[16];
    std::snprintf(buf, sizeof(buf), "0x%x", v);
    return buf;
}
}  // namespace

bool parseHashSeed(const std::string& text, uint32_t& seed)
{
    if (text.size() < 3 || text[0] != '0' || text[1] != 'x')
        return false;
    uint64_t v = 0;
    for (size_t i = 2; i < text.size(); i++)
    {
        const int c = std::tolower(static_cast<unsigned char>(text[i]));
        uint64_t d;
        if (c >= '0' && c <= '9')
            d = static_cast<uint64_t>(c - '0');
        else if (c >= 'a' && c <= 'f')
            d = static_cast<uint64_t>(c - 'a' + 10);
        else
            return false;
        v = (v << 4) | d;
        if (v > 0xffffffffULL)
            return false;
    }
    seed = static_cast<uint32_t>(v);
    return true;
}

HashSet hashSetFor(const std::string& json, const std::string& platform)
{
    nlohmann::json sets;
    try
    {
        sets = nlohmann::json::parse(json);
    }
    catch (const std::exception& e)
    {
        throw std::runtime_error(std::string("not JSON: ") + e.what());
    }
    if (!sets.is_object())
        throw std::runtime_error("not a JSON object");

    HashSet found;
    for (auto it = sets.begin(); it != sets.end(); ++it)
    {
        const auto& entry = it.value();
        const std::string name = it.key();
        if (!entry.is_object() || !entry.contains("algorithm") || !entry.contains("seed") ||
            !entry.contains("fields"))
            throw std::runtime_error(name + ": needs algorithm, seed and fields");
        HashSet s;
        s.active = true;
        if (!entry["algorithm"].is_string())
            throw std::runtime_error(name + ": algorithm is not a string");
        s.algo = entry["algorithm"].get<std::string>();
        if (s.algo != "crc32c" && s.algo != "crc16_ccitt")
            throw std::runtime_error(name + ": unknown algorithm " + s.algo);
        if (!entry["seed"].is_string() || !parseHashSeed(entry["seed"].get<std::string>(), s.seed))
            throw std::runtime_error(name + ": seed is not a 32-bit 0x<hex> string");
        const auto& fields = entry["fields"];
        if (!fields.is_array() || fields.empty())
            throw std::runtime_error(name + ": fields is not a non-empty list");
        std::set<std::string> seen;
        for (const auto& f : fields)
        {
            if (!f.is_string())
                throw std::runtime_error(name + ": a field is not a string");
            const std::string field = f.get<std::string>();
            bool known = false;
            for (const char* k : FIELD_NAMES)
                known = known || field == k;
            if (!known || !seen.insert(field).second)
                throw std::runtime_error(name + ": unknown or repeated field " + field);
            s.fields += (s.fields.empty() ? "" : ",") + field;
        }
        if (name == platform)
            found = s;
    }
    return found;
}

std::string hashSetCommand(uint32_t table, const HashSet& set)
{
    std::string cmd = "set mirsw flow-hash table " + std::to_string(table);
    if (set.active)
        cmd += " algo " + set.algo + " seed " + hex(set.seed) + " fields " + set.fields;
    else
        cmd += " algo none";
    return cmd;
}

HashResult HashTables::replace(const HashSet& set, const std::set<uint32_t>& tables,
                               std::string& log)
{
    std::vector<uint32_t> done;
    for (uint32_t table : tables)
    {
        std::string error;
        if (!m_apply(table, set, error))
        {
            log = "table " + std::to_string(table) + ": " + error;
            for (uint32_t t : done)
            {
                std::string e2;
                if (!m_apply(t, m_current, e2))
                    log += "; restoring table " + std::to_string(t) + ": " + e2;
            }
            return HashResult::Failed;
        }
        done.push_back(table);
    }
    m_current = set;
    log = "algo " + (set.active ? set.algo : std::string("none")) + " seed " + hex(set.seed) +
          " on " + std::to_string(done.size()) + " table(s)";
    return HashResult::Ok;
}

HashResult HashTables::setSeed(uint32_t seed, const std::set<uint32_t>& tables, std::string& log)
{
    if (!m_current.active)
    {
        log = "no hash set";
        return HashResult::NoSet;
    }
    HashSet s = m_current;
    s.seed = seed;
    return replace(s, tables, log);
}

HashResult HashTables::setAlgorithm(const std::string& saiName, const std::set<uint32_t>& tables,
                                    std::string& log)
{
    std::string algo;
    if (saiName == "SAI_HASH_ALGORITHM_CRC")
        algo = "crc32c";
    else if (saiName == "SAI_HASH_ALGORITHM_CRC_CCITT")
        algo = "crc16_ccitt";

    if (!m_current.active)
    {
        log = "no hash set, " + saiName;
        return algo == "crc32c" ? HashResult::NoSet : HashResult::NotSupported;
    }
    if (algo.empty())
    {
        log = saiName + " not supported (crc32c and crc16_ccitt only)";
        return HashResult::NotSupported;
    }
    HashSet s = m_current;
    s.algo = algo;
    return replace(s, tables, log);
}

}  // namespace mirsw
