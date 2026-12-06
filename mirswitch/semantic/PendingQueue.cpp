#include "PendingQueue.h"

namespace mirsw
{

void PendingQueue::park(Oid dependency, Request r)
{
    const Slot slot(r.seq, m_ticket++);
    if (!r.key.empty())
        m_keys[r.key] = std::make_pair(dependency, slot);
    m_parked[dependency].emplace(slot, std::move(r));
}

Result PendingQueue::submit(Request r)
{
    Result result = r.attempt(); // first, so that a throw leaves the queue as it was
    cancel(r.key);
    if (result.status == Status::MissingDependency)
    {
        if (result.missing == 0)
            result.status = Status::Error;
        else
            park(result.missing, std::move(r));
    }
    return result;
}

std::vector<Result> PendingQueue::resolved(Oid id)
{
    std::vector<Result> results;
    const auto it = m_parked.find(id);
    if (it == m_parked.end())
        return results;

    // Only what is parked on `id` now. The requests stay in the queue until their own turn,
    // so that cancel() and submit() from an attempt find them.
    std::vector<Slot> due;
    for (const auto& entry : it->second)
        due.push_back(entry.first);

    for (const Slot& slot : due)
    {
        const auto bucket = m_parked.find(id);
        if (bucket == m_parked.end())
            break;
        const auto entry = bucket->second.find(slot);
        if (entry == bucket->second.end())
            continue; // cancelled or replaced by an earlier attempt

        Request r = std::move(entry->second);
        bucket->second.erase(entry);
        if (bucket->second.empty())
            m_parked.erase(bucket);
        m_keys.erase(r.key);

        const bool nested = m_replaying.count(r.key) != 0;
        if (!r.key.empty())
            m_replaying[r.key] = false;
        Result result;
        try
        {
            result = r.attempt();
        }
        catch (...)
        {
            result = Result{Status::Error, {}};
        }
        bool superseded = false;
        const auto mark = m_replaying.find(r.key);
        if (mark != m_replaying.end())
        {
            superseded = mark->second;
            if (nested)
                mark->second = true; // the outer replay of this key is out of date
            else
                m_replaying.erase(mark);
        }

        if (result.status == Status::MissingDependency && result.missing == 0)
            result.status = Status::Error;
        if (result.status != Status::MissingDependency)
            results.push_back(std::move(result));
        else if (!superseded)
            park(result.missing, std::move(r));
    }
    return results;
}

bool PendingQueue::cancel(const std::string& key)
{
    bool found = false;
    const auto replaying = m_replaying.find(key);
    if (replaying != m_replaying.end() && !replaying->second)
    {
        replaying->second = true;
        found = true;
    }

    const auto where = m_keys.find(key);
    if (where == m_keys.end())
        return found;
    const auto bucket = m_parked.find(where->second.first);
    if (bucket != m_parked.end())
    {
        found = bucket->second.erase(where->second.second) != 0 || found;
        if (bucket->second.empty())
            m_parked.erase(bucket);
    }
    m_keys.erase(where);
    return found;
}

size_t PendingQueue::parked() const
{
    size_t count = 0;
    for (const auto& bucket : m_parked)
        count += bucket.second.size();
    return count;
}

std::map<Oid, size_t> PendingQueue::parkedByDependency() const
{
    std::map<Oid, size_t> counts;
    for (const auto& bucket : m_parked)
        counts[bucket.first] = bucket.second.size();
    return counts;
}

} // namespace mirsw
