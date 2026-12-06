#include "OpPlan.h"

#include <gtest/gtest.h>

#include <stdexcept>

#include <string>
#include <vector>

using namespace mirsw;

namespace
{
using Log = std::vector<std::string>;

PlanStep step(Log& log, const std::string& name, const std::vector<std::string>& after, bool ok = true)
{
    return PlanStep{name, after,
                    [&log, name, ok]() { log.push_back("run " + name); return ok; },
                    [&log, name]() { log.push_back("undo " + name); }};
}
}

TEST(OpPlan, PlanRunsInDependencyOrder)
{
    Log log;
    Log order{"stale"};
    OpPlan plan;
    plan.add(step(log, "bind", {"loopback", "bd"}));
    plan.add(step(log, "loopback", {}));
    plan.add(step(log, "bd", {}));
    EXPECT_TRUE(plan.execute(&order));
    EXPECT_EQ(order, (Log{"loopback", "bd", "bind"}));
    EXPECT_EQ(log, (Log{"run loopback", "run bd", "run bind"}));
}

TEST(OpPlan, PlanUndoesOnFailure)
{
    Log log;
    Log order;
    OpPlan plan;
    plan.add(step(log, "bind", {"loopback", "bd"}, false));
    plan.add(step(log, "loopback", {}));
    plan.add(step(log, "bd", {}));
    plan.add(step(log, "later", {"bind"}));
    EXPECT_FALSE(plan.execute(&order));
    EXPECT_EQ(order, (Log{"loopback", "bd"})); // the completed steps
    EXPECT_EQ(log, (Log{"run loopback", "run bd", "run bind", "undo bd", "undo loopback"}));
}

TEST(OpPlan, PlanRejectsCycle)
{
    Log log;
    Log order;
    OpPlan plan;
    plan.add(step(log, "free", {}));
    plan.add(step(log, "a", {"b"}));
    plan.add(step(log, "b", {"a"}));
    EXPECT_FALSE(plan.execute(&order));
    EXPECT_TRUE(log.empty());
    EXPECT_TRUE(order.empty());
}

TEST(OpPlan, PlanRejectsUnknownAndDuplicateNames)
{
    Log log;
    OpPlan unknown;
    unknown.add(step(log, "a", {"nowhere"}));
    EXPECT_FALSE(unknown.execute(nullptr));

    OpPlan duplicate;
    duplicate.add(step(log, "a", {}));
    duplicate.add(step(log, "a", {}));
    EXPECT_FALSE(duplicate.execute(nullptr));

    OpPlan noRun;
    noRun.add(step(log, "a", {}));
    noRun.add(PlanStep{"b", {}, nullptr, nullptr});
    EXPECT_FALSE(noRun.execute(nullptr));
    EXPECT_TRUE(log.empty());
}

TEST(OpPlan, StepWithoutUndoIsSkippedOnFailure)
{
    Log log;
    OpPlan plan;
    PlanStep a = step(log, "a", {});
    a.undo = nullptr;
    plan.add(a);
    plan.add(step(log, "b", {"a"}, false));
    EXPECT_FALSE(plan.execute(nullptr));
    EXPECT_EQ(log, (Log{"run a", "run b"}));
}

namespace
{
// A journal like SAI-VPP's VppTransaction: entries are undone newest first.
struct Journal
{
    Log entries;
    Log undone;

    void attach(OpPlan& plan)
    {
        plan.setJournal([this]() { return entries.size(); },
                        [this](size_t mark)
                        {
                            while (entries.size() > mark)
                            {
                                undone.push_back(entries.back());
                                entries.pop_back();
                            }
                        });
    }
};

std::vector<std::string> results(const OpPlan& plan)
{
    std::vector<std::string> out;
    for (const auto& r : plan.records())
        out.push_back(r.name + " " + r.result);
    return out;
}
} // namespace

TEST(OpPlan, RecordsListTheStepsInOrder)
{
    Log log;
    OpPlan plan;
    EXPECT_TRUE(plan.records().empty());
    plan.add(step(log, "bind", {"loopback", "bd"}));
    plan.add(step(log, "loopback", {}));
    plan.add(step(log, "bd", {}));
    EXPECT_TRUE(plan.execute(nullptr));
    EXPECT_EQ(results(plan), (Log{"loopback done", "bd done", "bind done"}));
    EXPECT_EQ(plan.records()[2].after, (Log{"loopback", "bd"}));

    OpPlan cycle;
    cycle.add(step(log, "a", {"b"}));
    cycle.add(step(log, "b", {"a"}));
    EXPECT_FALSE(cycle.execute(nullptr));
    EXPECT_TRUE(cycle.records().empty());
}

TEST(OpPlan, JournalUndoesTheHalfDoneStepThenTheCompletedOnes)
{
    // a VLANIF create whose bind fails half-way: the loopback and bridge domain were made
    // (two journal entries, one entry) and the bind had recorded one entry before failing
    Log log;
    Journal journal;
    OpPlan plan;
    journal.attach(plan);
    plan.add(PlanStep{"loopback", {},
                      [&]() { journal.entries.push_back("bvi"); journal.entries.push_back("mtu"); return true; },
                      [&]() { log.push_back("undo loopback"); }});
    plan.add(PlanStep{"bd", {}, [&]() { journal.entries.push_back("bd"); return true; }, nullptr});
    plan.add(PlanStep{"bind", {"loopback", "bd"},
                      [&]() { journal.entries.push_back("bridge port"); return false; },
                      [&]() { log.push_back("undo bind"); }});
    plan.add(step(log, "later", {"bind"}));

    EXPECT_FALSE(plan.execute(nullptr));
    EXPECT_EQ(journal.undone, (Log{"bridge port", "bd", "mtu", "bvi"}));
    EXPECT_TRUE(journal.entries.empty());
    EXPECT_EQ(log, (Log{"undo loopback"})); // the failed step's own undo is not run
    EXPECT_EQ(results(plan), (Log{"loopback undone", "bd undone", "bind failed", "later not run"}));
}

TEST(OpPlan, JournalStepUndoRunsBeforeItsEntries)
{
    Log log;
    Journal journal;
    OpPlan plan;
    journal.attach(plan);
    plan.add(PlanStep{"a", {}, [&]() { journal.entries.push_back("a1"); return true; },
                      [&]() { log.push_back("undo a, entries " + std::to_string(journal.entries.size())); }});
    plan.add(PlanStep{"b", {"a"}, []() -> bool { throw std::runtime_error("b"); }, nullptr});
    EXPECT_FALSE(plan.execute(nullptr));
    EXPECT_EQ(log, (Log{"undo a, entries 1"}));
    EXPECT_EQ(journal.undone, (Log{"a1"}));
}

TEST(OpPlan, JournalKeptOnSuccess)
{
    Journal journal;
    OpPlan plan;
    journal.attach(plan);
    plan.add(PlanStep{"a", {}, [&]() { journal.entries.push_back("a1"); return true; }, nullptr});
    plan.add(PlanStep{"b", {"a"}, [&]() { journal.entries.push_back("b1"); return true; }, nullptr});
    std::vector<std::string> order;
    EXPECT_TRUE(plan.execute(&order));
    EXPECT_EQ(order, (Log{"a", "b"}));
    EXPECT_EQ(journal.entries, (Log{"a1", "b1"})); // left for the enclosing scope to commit
    EXPECT_TRUE(journal.undone.empty());
}

TEST(OpPlan, ThrowingJournalCallsDoNotEscape)
{
    Log log;
    OpPlan plan;
    plan.setJournal([]() -> size_t { throw std::runtime_error("mark"); },
                    [](size_t) { throw std::runtime_error("rollback"); });
    plan.add(step(log, "a", {}));
    EXPECT_FALSE(plan.execute(nullptr)); // no mark: the step does not run
    EXPECT_TRUE(log.empty());
    EXPECT_EQ(results(plan), (Log{"a failed"}));

    OpPlan second;
    size_t calls = 0;
    second.setJournal([&calls]() -> size_t { return calls++; },
                      [](size_t) { throw std::runtime_error("rollback"); });
    second.add(step(log, "a", {}));
    second.add(step(log, "b", {"a"}, false));
    EXPECT_FALSE(second.execute(nullptr));
    EXPECT_EQ(log, (Log{"run a", "run b", "undo a"}));
}

TEST(OpPlan, ThrowingRunAndUndoStillUndoEverything)
{
    Log log;
    OpPlan plan;
    plan.add(step(log, "a", {}));
    PlanStep b = step(log, "b", {"a"});
    b.undo = []() { throw std::runtime_error("undo failed"); };
    plan.add(b);
    PlanStep c = step(log, "c", {"b"});
    c.run = []() -> bool { throw std::runtime_error("run failed"); };
    plan.add(c);
    EXPECT_FALSE(plan.execute(nullptr));
    EXPECT_EQ(log, (Log{"run a", "run b", "undo a"}));
}
