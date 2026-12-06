// Requests whose dependency has not arrived yet (NSDI '26 MirSwitch §3.3): parked under the
// missing object's id, without blocking anything else, and replayed when the caller reports
// that the object exists. Nothing polls. Not thread-safe. An attempt may call back into the
// queue (submit, cancel, resolved).
#pragma once

#include "ShadowFib.h"

#include <cstddef>
#include <cstdint>
#include <functional>
#include <map>
#include <string>
#include <utility>
#include <vector>

namespace mirsw
{

struct Request
{
    uint64_t seq = 0;
    std::string kind;
    std::function<Result()> attempt;
    // The object the request is about; empty: none. At most one request per key is parked,
    // so keys must be unique across object types and VRFs (e.g. "route:<vrf>:<cidr>").
    std::string key = std::string();
};

class PendingQueue
{
public:
    // Attempts now; if MissingDependency, parks under r.missing and returns the Result.
    // A request parked under the same key is then dropped, whatever the outcome. If the
    // attempt throws, the exception reaches the caller and the queue is unchanged.
    // MissingDependency with missing == 0 becomes Status::Error and is not parked.
    Result submit(Request r);

    // Dependency `id` now exists: re-attempts the requests parked for it in seq order and
    // returns their results. One that is still MissingDependency is parked again and has no
    // result; one that fails otherwise is returned and forgotten. Ids that a replay creates
    // are the caller's to report with further calls. An attempt that throws gives a
    // Status::Error result with no ops and the others still run. Does not throw for it.
    std::vector<Result> resolved(Oid id);

    // Drops the request parked under `key` (its object is being removed); one being
    // replayed right now will not be parked again. False if there is neither.
    bool cancel(const std::string& key);

    size_t parked() const;
    std::map<Oid, size_t> parkedByDependency() const;

private:
    using Slot = std::pair<uint64_t, uint64_t>; // seq, then a ticket in parking order
    using Bucket = std::map<Slot, Request>;

    void park(Oid dependency, Request r);

    std::map<Oid, Bucket> m_parked;
    std::map<std::string, std::pair<Oid, Slot>> m_keys; // key -> where it is parked
    std::map<std::string, bool> m_replaying; // key being replayed -> superseded meanwhile
    uint64_t m_ticket = 0;
};

} // namespace mirsw
