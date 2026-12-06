#include "PendingQueue.h"

#include <gtest/gtest.h>

#include <stdexcept>

#include <string>
#include <vector>

using namespace mirsw;

namespace
{
const Oid RIF = 6;

// A request that adds `cidr` towards next hop `nh` and records that it ran.
Request addRoute(ShadowFib& fib, uint64_t seq, const std::string& cidr, Oid nh,
                 std::vector<uint64_t>* ran = nullptr)
{
    Request r;
    r.seq = seq;
    r.kind = "create ROUTE_ENTRY";
    r.key = cidr;
    r.attempt = [&fib, seq, cidr, nh, ran]() {
        if (ran != nullptr)
            ran->push_back(seq);
        return fib.addPrefix(Prefix{0, cidr}, nh);
    };
    return r;
}
}

TEST(PendingQueue, ParkedForeverDoesNotBlock)
{
    ShadowFib fib(1000);
    PendingQueue queue;
    fib.addNextHop(1, NextHop{"10.0.0.1", RIF});

    const Result parked = queue.submit(addRoute(fib, 0, "192.168.0.0/24", 7));
    EXPECT_EQ(parked.status, Status::MissingDependency);
    EXPECT_EQ(parked.missing, 7u);

    for (int i = 1; i <= 100; ++i)
    {
        const std::string cidr = "10.1." + std::to_string(i) + ".0/24";
        EXPECT_EQ(queue.submit(addRoute(fib, static_cast<uint64_t>(i), cidr, 1)).status, Status::Ok);
    }
    EXPECT_EQ(fib.used(), 100u);
    EXPECT_EQ(queue.parked(), 1u);
    const std::map<Oid, size_t> expected{{7, 1}};
    EXPECT_EQ(queue.parkedByDependency(), expected);
}

TEST(PendingQueue, ResolvedReplaysInArrivalOrder)
{
    ShadowFib fib(16);
    PendingQueue queue;
    std::vector<uint64_t> ran;
    queue.submit(addRoute(fib, 2, "192.168.2.0/24", 7, &ran));
    queue.submit(addRoute(fib, 1, "192.168.3.0/24", 7, &ran));
    queue.submit(addRoute(fib, 3, "192.168.1.0/24", 7, &ran));
    EXPECT_EQ(queue.parked(), 3u);

    fib.addNextHop(7, NextHop{"10.0.0.7", RIF});
    ran.clear();
    const std::vector<Result> results = queue.resolved(7);

    EXPECT_EQ(ran, (std::vector<uint64_t>{1, 2, 3}));
    ASSERT_EQ(results.size(), 3u);
    EXPECT_EQ(results[0].ops.at(0).prefix.cidr, "192.168.3.0/24");
    EXPECT_EQ(results[1].ops.at(0).prefix.cidr, "192.168.2.0/24");
    EXPECT_EQ(results[2].ops.at(0).prefix.cidr, "192.168.1.0/24");
    EXPECT_EQ(queue.parked(), 0u);
    EXPECT_TRUE(queue.parkedByDependency().empty());
    EXPECT_TRUE(queue.resolved(7).empty());
}

TEST(PendingQueue, ResolvedCascades)
{
    ShadowFib fib(16);
    PendingQueue queue;
    fib.addNextHop(1, NextHop{"10.0.0.1", RIF});

    // B: a route to group 8. A: creating group 8, which waits for dependency 7.
    queue.submit(addRoute(fib, 1, "192.168.1.0/24", 8));
    bool ready = false;
    Request a;
    a.seq = 2;
    a.kind = "create NEXT_HOP_GROUP";
    a.attempt = [&]() {
        if (!ready)
        {
            Result r{Status::MissingDependency, {}};
            r.missing = 7;
            return r;
        }
        fib.addGroup(8);
        return fib.addGroupMember(8, 1, 1);
    };
    queue.submit(a);
    EXPECT_EQ(queue.parked(), 2u);

    ready = true;
    ASSERT_EQ(queue.resolved(7).size(), 1u);
    EXPECT_EQ(queue.parked(), 1u); // B waits for the caller to announce 8
    const std::vector<Result> cascade = queue.resolved(8);
    ASSERT_EQ(cascade.size(), 1u);
    EXPECT_EQ(cascade[0].status, Status::Ok);
    EXPECT_EQ(cascade[0].ops.at(0).prefix.cidr, "192.168.1.0/24");
    EXPECT_EQ(queue.parked(), 0u);
}

TEST(PendingQueue, ReplayStillMissingIsParkedAgain)
{
    ShadowFib fib(16);
    PendingQueue queue;
    queue.submit(addRoute(fib, 1, "192.168.1.0/24", 7));
    EXPECT_TRUE(queue.resolved(7).empty()); // 7 still is not in the tables
    EXPECT_EQ(queue.parked(), 1u);
    fib.addNextHop(7, NextHop{"10.0.0.7", RIF});
    EXPECT_EQ(queue.resolved(7).size(), 1u);
}

TEST(PendingQueue, FailedReplayIsReturnedAndNotParked)
{
    ShadowFib fib(1);
    PendingQueue queue;
    queue.submit(addRoute(fib, 1, "192.168.1.0/24", 7));
    fib.addNextHop(7, NextHop{"10.0.0.7", RIF});
    ASSERT_EQ(fib.addPrefix(Prefix{0, "192.168.2.0/24"}, 7).status, Status::Ok); // table now full
    const auto before = fib.snapshot();

    const std::vector<Result> results = queue.resolved(7);
    ASSERT_EQ(results.size(), 1u);
    EXPECT_EQ(results[0].status, Status::TableFull);
    EXPECT_TRUE(results[0].ops.empty());
    EXPECT_EQ(queue.parked(), 0u);
    EXPECT_EQ(fib.snapshot(), before);
    EXPECT_EQ(fib.used(), 1u);
}

TEST(PendingQueue, CancelParkedRequest)
{
    ShadowFib fib(16);
    PendingQueue queue;
    queue.submit(addRoute(fib, 1, "192.168.1.0/24", 7));
    queue.submit(addRoute(fib, 2, "192.168.2.0/24", 7));

    EXPECT_TRUE(queue.cancel("192.168.1.0/24"));
    EXPECT_FALSE(queue.cancel("192.168.1.0/24"));
    EXPECT_FALSE(queue.cancel(""));
    EXPECT_EQ(queue.parked(), 1u);

    fib.addNextHop(7, NextHop{"10.0.0.7", RIF});
    ASSERT_EQ(queue.resolved(7).size(), 1u);
    EXPECT_EQ(fib.used(), 1u); // the removed route did not come back
    EXPECT_FALSE(queue.cancel("192.168.2.0/24")); // no longer parked
}

TEST(PendingQueue, NewerSubmitReplacesParkedKey)
{
    ShadowFib fib(16);
    PendingQueue queue;
    queue.submit(addRoute(fib, 1, "192.168.1.0/24", 7));
    queue.submit(addRoute(fib, 2, "192.168.1.0/24", 8));
    const std::map<Oid, size_t> onEight{{8, 1}};
    EXPECT_EQ(queue.parkedByDependency(), onEight);

    // a newer one that succeeds at once drops the parked one too
    fib.addNextHop(1, NextHop{"10.0.0.1", RIF});
    EXPECT_EQ(queue.submit(addRoute(fib, 3, "192.168.1.0/24", 1)).status, Status::Ok);
    EXPECT_EQ(queue.parked(), 0u);
}

TEST(PendingQueue, RequestsWithoutKeyDoNotReplaceEachOther)
{
    ShadowFib fib(16);
    PendingQueue queue;
    Request a = addRoute(fib, 1, "192.168.1.0/24", 7);
    Request b = addRoute(fib, 1, "192.168.2.0/24", 7); // same seq as well
    a.key.clear();
    b.key.clear();
    queue.submit(a);
    queue.submit(b);
    EXPECT_EQ(queue.parked(), 2u);
    fib.addNextHop(7, NextHop{"10.0.0.7", RIF});
    EXPECT_EQ(queue.resolved(7).size(), 2u);
}

TEST(PendingQueue, ThrowDuringReplayLosesNothing)
{
    ShadowFib fib(16);
    PendingQueue queue;
    bool ready = false;
    queue.submit(addRoute(fib, 1, "192.168.1.0/24", 7));
    Request bad;
    bad.seq = 2;
    bad.key = "bad";
    bad.attempt = [&ready]() -> Result {
        if (ready)
            throw std::runtime_error("hook failed");
        Result r{Status::MissingDependency, {}};
        r.missing = 7;
        return r;
    };
    queue.submit(bad);
    queue.submit(addRoute(fib, 3, "192.168.3.0/24", 7));
    queue.submit(addRoute(fib, 4, "192.168.4.0/24", 7));

    ready = true;
    fib.addNextHop(7, NextHop{"10.0.0.7", RIF});
    fib.setCapacity(2);
    const std::vector<Result> results = queue.resolved(7);

    ASSERT_EQ(results.size(), 4u);
    EXPECT_EQ(results[0].status, Status::Ok);
    EXPECT_EQ(results[1].status, Status::Error);
    EXPECT_TRUE(results[1].ops.empty());
    EXPECT_EQ(results[2].status, Status::Ok);
    EXPECT_EQ(results[3].status, Status::TableFull);
    EXPECT_EQ(queue.parked(), 0u);
    EXPECT_FALSE(queue.cancel("bad"));
    EXPECT_FALSE(queue.cancel("192.168.3.0/24"));
    EXPECT_TRUE(queue.resolved(7).empty());
}

TEST(PendingQueue, ThrowingSubmitKeepsTheParkedRequest)
{
    ShadowFib fib(16);
    PendingQueue queue;
    queue.submit(addRoute(fib, 1, "192.168.1.0/24", 7));
    Request bad;
    bad.key = "192.168.1.0/24";
    bad.attempt = []() -> Result { throw std::runtime_error("hook failed"); };
    EXPECT_THROW(queue.submit(bad), std::runtime_error);
    EXPECT_EQ(queue.parked(), 1u);
    EXPECT_TRUE(queue.cancel("192.168.1.0/24"));
}

TEST(PendingQueue, CancelFromAnAttemptStopsALaterReplay)
{
    ShadowFib fib(16);
    PendingQueue queue;
    std::vector<uint64_t> ran;
    bool ready = false;
    Request first;
    first.seq = 1;
    first.attempt = [&]() {
        Result r{Status::MissingDependency, {}};
        r.missing = 7;
        if (ready)
        {
            EXPECT_TRUE(queue.cancel("192.168.2.0/24"));
            r.status = Status::Ok;
        }
        return r;
    };
    queue.submit(first);
    queue.submit(addRoute(fib, 2, "192.168.2.0/24", 7, &ran));

    ready = true;
    fib.addNextHop(7, NextHop{"10.0.0.7", RIF});
    ran.clear();
    EXPECT_EQ(queue.resolved(7).size(), 1u);
    EXPECT_TRUE(ran.empty());
    EXPECT_EQ(fib.used(), 0u);
    EXPECT_EQ(queue.parked(), 0u);
    EXPECT_FALSE(queue.cancel("192.168.2.0/24"));
}

TEST(PendingQueue, ReplaySupersededFromItsOwnAttemptIsNotParkedAgain)
{
    ShadowFib fib(16);
    PendingQueue queue;
    for (const bool replace : {true, false})
    {
        bool ready = false;
        Request old;
        old.seq = 1;
        old.key = "k";
        old.attempt = [&, replace]() {
            if (ready)
            {
                if (replace)
                    queue.submit(addRoute(fib, 2, "k", 9));
                else
                    EXPECT_TRUE(queue.cancel("k"));
            }
            Result r{Status::MissingDependency, {}};
            r.missing = 7;
            return r;
        };
        queue.submit(old);
        ready = true;
        EXPECT_TRUE(queue.resolved(7).empty());
        const std::map<Oid, size_t> expected = replace ? std::map<Oid, size_t>{{9, 1}}
                                                       : std::map<Oid, size_t>{};
        EXPECT_EQ(queue.parkedByDependency(), expected);
        EXPECT_EQ(queue.cancel("k"), replace);
        EXPECT_EQ(queue.parked(), 0u);
    }
}

TEST(PendingQueue, MissingDependencyZeroIsAnErrorNotParked)
{
    PendingQueue queue;
    Request r;
    r.attempt = []() { return Result{Status::MissingDependency, {}}; };
    EXPECT_EQ(queue.submit(r).status, Status::Error);
    EXPECT_EQ(queue.parked(), 0u);
}
