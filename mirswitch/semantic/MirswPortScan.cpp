#include "MirswPortScan.h"

#include <fstream>
#include <iterator>
#include <utility>

namespace mirsw
{

std::string afPacketDevice(const std::string& hwif)
{
    const std::string prefix = "host-";
    if (hwif.size() <= prefix.size() || hwif.compare(0, prefix.size(), prefix) != 0)
        return "";
    std::string dev = hwif.substr(prefix.size());
    if (dev.find('.') != std::string::npos)
        return "";  // a sub-interface
    return dev;
}

LinkState parseOperstate(const std::string& text)
{
    std::string s = text;
    while (!s.empty() && (s.back() == '\n' || s.back() == '\r' || s.back() == ' '))
        s.pop_back();
    if (s == "up")
        return LinkState::Up;
    if (s == "down" || s == "lowerlayerdown" || s == "notpresent" || s == "dormant" ||
        s == "testing")
        return LinkState::Down;
    return LinkState::Unknown;
}

LinkState readOperstate(const std::string& sysfs, const std::string& dev)
{
    if (dev.empty())
        return LinkState::Unknown;
    std::ifstream in(sysfs + "/class/net/" + dev + "/operstate");
    if (!in)
        return LinkState::Unknown;
    std::string text((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
    return parseOperstate(text);
}

bool portScanDecision(LinkState seen, bool reportKnown, bool reportedUp, bool& up)
{
    if (seen == LinkState::Unknown)
        return false;
    const bool seenUp = seen == LinkState::Up;
    if (reportKnown && reportedUp == seenUp)
        return false;
    up = seenUp;
    return true;
}

Ticker::Ticker(std::chrono::milliseconds period, std::function<void()> tick)
    : m_period(period), m_tick(std::move(tick))
{
}

Ticker::~Ticker()
{
    stop();
}

void Ticker::start()
{
    std::lock_guard<std::mutex> lock(m_mutex);
    if (m_thread.joinable())
        return;
    m_stop = false;
    m_thread = std::thread(&Ticker::run, this);
}

void Ticker::stop()
{
    std::thread t;
    {
        std::lock_guard<std::mutex> lock(m_mutex);
        if (!m_thread.joinable())
            return;
        m_stop = true;
        t = std::move(m_thread);
    }
    m_cv.notify_all();
    t.join();
}

bool Ticker::running() const
{
    std::lock_guard<std::mutex> lock(m_mutex);
    return m_thread.joinable();
}

void Ticker::run()
{
    std::unique_lock<std::mutex> lock(m_mutex);
    while (!m_cv.wait_for(lock, m_period, [this] { return m_stop; }))
    {
        lock.unlock();
        try
        {
            m_tick();
        }
        catch (...)
        {
        }
        lock.lock();
    }
}

}  // namespace mirsw
