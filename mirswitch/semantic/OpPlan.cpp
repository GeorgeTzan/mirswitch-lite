#include "OpPlan.h"

#include <set>
#include <utility>

namespace mirsw
{

void OpPlan::add(PlanStep s) { m_steps.push_back(std::move(s)); }

void OpPlan::setJournal(std::function<size_t()> mark, std::function<void(size_t)> rollbackTo)
{
    m_mark = std::move(mark);
    m_rollbackTo = std::move(rollbackTo);
}

// The plans are a handful of steps, so the quadratic search is fine.
bool OpPlan::sorted(std::vector<size_t>* order) const
{
    std::set<std::string> names;
    for (const auto& step : m_steps)
    {
        if (!step.run || !names.insert(step.name).second)
            return false;
    }

    std::set<std::string> placed;
    while (order->size() < m_steps.size())
    {
        bool found = false;
        for (size_t i = 0; i < m_steps.size() && !found; ++i)
        {
            if (placed.count(m_steps[i].name) != 0)
                continue;
            bool ready = true;
            for (const auto& dependency : m_steps[i].after)
                ready = ready && placed.count(dependency) != 0;
            if (ready)
            {
                order->push_back(i);
                placed.insert(m_steps[i].name);
                found = true;
            }
        }
        if (!found)
            return false; // a cycle, or a name that no step has
    }
    return true;
}

void OpPlan::rollbackJournal(size_t mark) const
{
    if (!m_rollbackTo)
        return;
    try
    {
        m_rollbackTo(mark);
    }
    catch (...)
    {
    }
}

bool OpPlan::execute(std::vector<std::string>* order_out)
{
    if (order_out != nullptr)
        order_out->clear();
    m_records.clear();

    std::vector<size_t> order;
    if (!sorted(&order))
        return false;

    for (size_t i : order)
        m_records.push_back(PlanRecord{m_steps[i].name, m_steps[i].after, "not run"});

    std::vector<size_t> marks; // the journal's position before each completed step
    for (size_t done = 0; done < order.size(); ++done)
    {
        const PlanStep& step = m_steps[order[done]];
        size_t mark = 0;
        bool marked = false;
        bool ok = false;
        try
        {
            if (m_mark)
                mark = m_mark();
            marked = true;
            ok = step.run();
        }
        catch (...)
        {
        }
        if (!ok)
        {
            m_records[done].result = "failed";
            if (marked && m_mark)
                rollbackJournal(mark); // what the failed step did before it failed
            while (done > 0)
            {
                --done;
                const PlanStep& completed = m_steps[order[done]];
                try
                {
                    if (completed.undo)
                        completed.undo();
                }
                catch (...)
                {
                }
                if (m_mark)
                    rollbackJournal(marks[done]);
                m_records[done].result = "undone";
            }
            return false;
        }
        marks.push_back(mark);
        m_records[done].result = "done";
        if (order_out != nullptr)
            order_out->push_back(step.name);
    }
    return true;
}

} // namespace mirsw
