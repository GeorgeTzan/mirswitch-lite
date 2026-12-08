// The periodic port status scan (NSDI '26 MirSwitch §3.2.1, hardware status report).
// Plain C++ with no SAI or VPP headers: SAI-VPP (patches/sairedis/0004,
// SwitchVppPortScan.cpp) runs the scan under its API mutex and sends the notifications; the
// decisions (which Linux device backs a port, what its operstate means, whether SONiC must be
// told) and the 1 s ticker are here, so they are unit-tested (tests/MirswPortScanTest.cpp).
//
// Why the scan reads Linux and not VPP: a mir port is a VPP af_packet interface on a veth,
// and the veth's carrier is the emulated link. VPP's af_packet sets LINK_UP when the
// interface is created or set admin up and never follows the carrier, so VPP's
// sw_interface flags (and its link events, which upstream SAI-VPP reports) stay up when the
// peer goes down. The veth's operstate does follow it.
#pragma once

#include <chrono>
#include <condition_variable>
#include <functional>
#include <mutex>
#include <string>
#include <thread>

namespace mirsw
{

enum class LinkState
{
    Up,
    Down,
    Unknown,  // no decision: the scan leaves the port alone
};

// The Linux device of a VPP af_packet interface: "host-eth1" -> "eth1". "" for any other
// interface (DPDK, tap, bvi, loop, a sub-interface "host-eth1.10") and for an empty name.
std::string afPacketDevice(const std::string& hwif);

// /sys/class/net/<dev>/operstate text (a trailing newline allowed): "up" -> Up; "down",
// "lowerlayerdown", "notpresent", "dormant", "testing" -> Down; "unknown", "" and anything
// else -> Unknown.
LinkState parseOperstate(const std::string& text);

// Reads <sysfs>/class/net/<dev>/operstate; Unknown when it cannot be read or dev is empty.
LinkState readOperstate(const std::string& sysfs, const std::string& dev);

// Whether SONiC must be told: the link was seen (not Unknown) and it differs from what
// SONiC was last told (`reportKnown` false: never told, or not readable). `up` is the state
// to send.
bool portScanDecision(LinkState seen, bool reportKnown, bool reportedUp, bool& up);

// Calls `tick` every `period` on its own thread, from start() until stop() (or the
// destructor). stop() wakes the thread at once and joins it; a tick in progress finishes
// first. start() on a running ticker and stop() on a stopped one do nothing. An exception
// from `tick` is swallowed: the next tick still comes.
class Ticker
{
public:
    Ticker(std::chrono::milliseconds period, std::function<void()> tick);
    ~Ticker();

    Ticker(const Ticker&) = delete;
    Ticker& operator=(const Ticker&) = delete;

    void start();
    void stop();
    bool running() const;

private:
    void run();

    std::chrono::milliseconds m_period;
    std::function<void()> m_tick;
    mutable std::mutex m_mutex;
    std::condition_variable m_cv;
    bool m_stop = false;
    std::thread m_thread;
};

}  // namespace mirsw
