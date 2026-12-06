// The dependency tree of one SAI request that becomes several backend calls (NSDI '26
// MirSwitch §3.3, one-to-many; e.g. VLANIF create -> loopback + bridge domain + bind).
#pragma once

#include <cstddef>
#include <functional>
#include <string>
#include <vector>

namespace mirsw
{

struct PlanStep
{
    std::string name;
    std::vector<std::string> after; // names of the steps that must have completed first
    std::function<bool()> run;      // required; false: failed (see setJournal for its half)
    std::function<void()> undo;     // may be empty
};

// What became of one step in the last execute: "done", "undone" (done, then undone after a
// later step failed), "failed" or "not run".
struct PlanRecord
{
    std::string name;
    std::vector<std::string> after;
    std::string result;
};

class OpPlan
{
public:
    void add(PlanStep s);

    // A journal of undo actions that the steps' backend calls record as they go (SAI-VPP's
    // VppTransaction): mark() is its current position, rollbackTo(m) undoes what was recorded
    // after m, newest first. With a journal, a step that fails (or throws) is first rolled
    // back to where it started, so a half-done step leaves nothing; a completed step that is
    // undone runs its own undo (if any) and then rolls the journal back to where it started.
    // Without one, a failed step must leave nothing itself. Exceptions from either are caught
    // (one from mark() fails the step before it runs).
    void setJournal(std::function<size_t()> mark, std::function<void(size_t)> rollbackTo);

    // Runs the steps in topological order (among ready steps, the first added first). On a
    // failure the completed steps are undone in reverse order and false is returned. A plan
    // with a cycle, an unknown or duplicate name or a step without run is rejected before
    // anything runs. order_out (may be null) gets the names of the steps that completed.
    // A run that throws counts as failed; an undo that throws does not stop the others.
    // Calling execute again runs every step again.
    bool execute(std::vector<std::string>* order_out);

    // Every step of the last execute in the order it ran or would have run, with its result;
    // empty before the first execute and after a rejected plan.
    const std::vector<PlanRecord>& records() const { return m_records; }

private:
    bool sorted(std::vector<size_t>* order) const;
    void rollbackJournal(size_t mark) const;

    std::vector<PlanStep> m_steps;
    std::function<size_t()> m_mark;
    std::function<void(size_t)> m_rollbackTo;
    std::vector<PlanRecord> m_records;
};

} // namespace mirsw
