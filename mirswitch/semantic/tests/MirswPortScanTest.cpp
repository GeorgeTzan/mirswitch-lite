#include "MirswPortScan.h"

#include <gtest/gtest.h>

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <stdexcept>
#include <string>
#include <sys/stat.h>
#include <unistd.h>

using namespace mirsw;
using namespace std::chrono;

namespace
{
// A fake sysfs: <root>/class/net/<dev>/operstate files in a fresh temp dir.
struct FakeSysfs
{
    std::string root;

    FakeSysfs()
    {
        char tmpl[] = "/tmp/mirsw-sysfs-XXXXXX";
        root = mkdtemp(tmpl);
        mkdir((root + "/class").c_str(), 0700);
        mkdir((root + "/class/net").c_str(), 0700);
    }

    ~FakeSysfs()
    {
        if (std::system(("rm -rf " + root).c_str()) != 0) {}
    }

    void set(const std::string& dev, const std::string& text)
    {
        mkdir((root + "/class/net/" + dev).c_str(), 0700);
        std::ofstream(root + "/class/net/" + dev + "/operstate") << text;
    }
};
}  // namespace

TEST(PortScan, AfPacketDeviceIsTheHostSuffix)
{
    EXPECT_EQ(afPacketDevice("host-eth1"), "eth1");
    EXPECT_EQ(afPacketDevice("host-eth12"), "eth12");
    EXPECT_EQ(afPacketDevice("host-fab00b"), "fab00b");
}

TEST(PortScan, AfPacketDeviceEmptyForOtherInterfaces)
{
    EXPECT_EQ(afPacketDevice(""), "");
    EXPECT_EQ(afPacketDevice("host-"), "");
    EXPECT_EQ(afPacketDevice("eth1"), "");
    EXPECT_EQ(afPacketDevice("tap4096"), "");
    EXPECT_EQ(afPacketDevice("bvi1002"), "");
    EXPECT_EQ(afPacketDevice("GigabitEthernet0/8/0"), "");
    EXPECT_EQ(afPacketDevice("host-eth1.10"), "");  // a sub-interface: its parent's link
    EXPECT_EQ(afPacketDevice("xhost-eth1"), "");
}

TEST(PortScan, ParseOperstate)
{
    EXPECT_EQ(parseOperstate("up\n"), LinkState::Up);
    EXPECT_EQ(parseOperstate("up"), LinkState::Up);
    EXPECT_EQ(parseOperstate("down\n"), LinkState::Down);
    EXPECT_EQ(parseOperstate("lowerlayerdown\n"), LinkState::Down);
    EXPECT_EQ(parseOperstate("notpresent\n"), LinkState::Down);
    EXPECT_EQ(parseOperstate("dormant\n"), LinkState::Down);
    EXPECT_EQ(parseOperstate("testing\n"), LinkState::Down);
    EXPECT_EQ(parseOperstate("unknown\n"), LinkState::Unknown);
    EXPECT_EQ(parseOperstate(""), LinkState::Unknown);
    EXPECT_EQ(parseOperstate("upx\n"), LinkState::Unknown);
    EXPECT_EQ(parseOperstate("UP\n"), LinkState::Unknown);
}

TEST(PortScan, ReadOperstateFromSysfs)
{
    FakeSysfs fs;
    fs.set("eth1", "up\n");
    fs.set("eth2", "down\n");
    fs.set("eth3", "unknown\n");
    EXPECT_EQ(readOperstate(fs.root, "eth1"), LinkState::Up);
    EXPECT_EQ(readOperstate(fs.root, "eth2"), LinkState::Down);
    EXPECT_EQ(readOperstate(fs.root, "eth3"), LinkState::Unknown);
    EXPECT_EQ(readOperstate(fs.root, "eth9"), LinkState::Unknown);  // no such device
    EXPECT_EQ(readOperstate(fs.root, ""), LinkState::Unknown);
    fs.set("eth1", "down\n");  // the carrier went: the next read sees it
    EXPECT_EQ(readOperstate(fs.root, "eth1"), LinkState::Down);
}

TEST(PortScan, DecisionReportsOnlyAChange)
{
    bool up = false;
    EXPECT_TRUE(portScanDecision(LinkState::Down, true, true, up));
    EXPECT_FALSE(up);
    EXPECT_TRUE(portScanDecision(LinkState::Up, true, false, up));
    EXPECT_TRUE(up);
    EXPECT_FALSE(portScanDecision(LinkState::Up, true, true, up));
    EXPECT_FALSE(portScanDecision(LinkState::Down, true, false, up));
}

TEST(PortScan, DecisionNeverReportsUnknown)
{
    bool up = true;
    EXPECT_FALSE(portScanDecision(LinkState::Unknown, true, true, up));
    EXPECT_FALSE(portScanDecision(LinkState::Unknown, true, false, up));
    EXPECT_FALSE(portScanDecision(LinkState::Unknown, false, false, up));
    EXPECT_TRUE(up);  // untouched
}

TEST(PortScan, DecisionReportsWhenNeverTold)
{
    bool up = true;
    EXPECT_TRUE(portScanDecision(LinkState::Down, false, true, up));
    EXPECT_FALSE(up);
    EXPECT_TRUE(portScanDecision(LinkState::Up, false, false, up));
    EXPECT_TRUE(up);
}

TEST(PortScan, TickerTicksUntilStopped)
{
    std::atomic<int> ticks{0};
    Ticker t(milliseconds(10), [&] { ++ticks; });
    EXPECT_FALSE(t.running());
    t.start();
    EXPECT_TRUE(t.running());
    auto deadline = steady_clock::now() + seconds(5);
    while (ticks < 5 && steady_clock::now() < deadline)
        std::this_thread::sleep_for(milliseconds(5));
    EXPECT_GE(ticks.load(), 5);
    t.stop();
    EXPECT_FALSE(t.running());
    int after = ticks;
    std::this_thread::sleep_for(milliseconds(50));
    EXPECT_EQ(ticks.load(), after);
}

TEST(PortScan, TickerWaitsOnePeriodBeforeTheFirstTick)
{
    std::atomic<int> ticks{0};
    Ticker t(milliseconds(300), [&] { ++ticks; });
    t.start();
    std::this_thread::sleep_for(milliseconds(100));
    EXPECT_EQ(ticks.load(), 0);
    t.stop();
}

TEST(PortScan, TickerStopDoesNotWaitForThePeriod)
{
    std::atomic<int> ticks{0};
    Ticker t(seconds(30), [&] { ++ticks; });
    t.start();
    auto t0 = steady_clock::now();
    t.stop();
    EXPECT_LT(steady_clock::now() - t0, seconds(2));
    EXPECT_EQ(ticks.load(), 0);
}

TEST(PortScan, TickerStartAndStopAreIdempotent)
{
    std::atomic<int> ticks{0};
    Ticker t(milliseconds(10), [&] { ++ticks; });
    t.stop();  // never started
    t.start();
    t.start();  // already running: still one thread
    t.stop();
    t.stop();
    EXPECT_FALSE(t.running());
    t.start();  // restart after a stop
    EXPECT_TRUE(t.running());
    auto deadline = steady_clock::now() + seconds(5);
    int base = ticks;
    while (ticks < base + 2 && steady_clock::now() < deadline)
        std::this_thread::sleep_for(milliseconds(5));
    EXPECT_GE(ticks.load(), base + 2);
}

TEST(PortScan, TickerDestructorStops)
{
    std::atomic<int> ticks{0};
    {
        Ticker t(milliseconds(10), [&] { ++ticks; });
        t.start();
        std::this_thread::sleep_for(milliseconds(30));
    }
    int after = ticks;
    std::this_thread::sleep_for(milliseconds(50));
    EXPECT_EQ(ticks.load(), after);
}

TEST(PortScan, TickerExceptionDoesNotEndTheThread)
{
    std::atomic<int> ticks{0};
    Ticker t(milliseconds(10), [&] {
        ++ticks;
        throw std::runtime_error("tick failed");
    });
    t.start();
    auto deadline = steady_clock::now() + seconds(5);
    while (ticks < 3 && steady_clock::now() < deadline)
        std::this_thread::sleep_for(milliseconds(5));
    EXPECT_GE(ticks.load(), 3);
    t.stop();
}
