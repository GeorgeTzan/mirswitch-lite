// What the semantic adaptor shows from outside (NSDI '26 MirSwitch §3.3): a snapshot of the
// shadow tables and a log of what each SAI request turned into, plus the capacity file that
// sets the TCAM limit while the switch runs. No SAI or VPP headers, C++14-clean.
#pragma once

#include "OpPlan.h"
#include "ShadowFib.h"

#include <nlohmann/json.hpp>

#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <functional>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace mirsw
{

// Files in `dir` (created if needed):
//   sai2vpp.jsonl, sai2vpp.jsonl.1  one JSON object per call; each at most max_log_lines
//   tables.json                     the last snapshot, replaced by a rename
// Introspection never fails a request: I/O errors are ignored and nothing here throws after
// construction. Thread-safe.
class Introspect
{
public:
    explicit Introspect(std::string dir, size_t max_log_lines = 5000);
    ~Introspect(); // writes a pending snapshot
    Introspect(const Introspect&) = delete;
    Introspect& operator=(const Introspect&) = delete;

    // {"ts": unix ms, "sai": "<sai_op> <sai_obj>", "status": "Ok",
    //  "vpp": [{kind, vrf, prefix, paths: [{ip, rif}]}]}, plus "missing" for MissingDependency
    void logCall(const std::string& sai_op, const std::string& sai_obj, const Result& r);

    // A request carried out as an OpPlan (one-to-many, e.g. a VLAN router interface):
    // {"ts", "sai", "status", "vpp": [], "steps": [{name, after, result}]}, the steps in the
    // order they ran (OpPlan::records). Same files and cap as logCall.
    void logPlan(const std::string& sai_op, const std::string& sai_obj, Status status,
                 const std::vector<PlanRecord>& steps);

    // tables.json = `tables` (an object) plus parked, used and capacity. Written at once, or,
    // within 200 ms of the previous write, by a background thread when that time is up (only
    // the newest pending snapshot is written). The caller builds `tables` on every call:
    // for a request path, prefer setSnapshotSource + snapshotChanged.
    void writeSnapshot(const nlohmann::json& tables, size_t parked, size_t used, size_t capacity);

    // The lazy form, for the request path. After snapshotChanged(), tables.json becomes
    // source()'s result (the whole object). The background thread calls source at most once
    // per 200 ms and only after a change, so a burst of N changes costs about one build per
    // 200 ms, not N. source runs on the background thread (and in flush() and the destructor
    // on theirs): it must lock what it reads, and those two must not be called while holding
    // such a lock. A source that throws writes nothing.
    void setSnapshotSource(std::function<nlohmann::json()> source);
    void snapshotChanged();

    void flush(); // writes a pending snapshot now (building a changed one first)

private:
    void appendLine(const std::string& line); // one log line, ending in \n; never throws
    void writePending(); // m_mutex held
    void buildAndWrite(std::unique_lock<std::mutex>& lock); // m_dirty set; unlocks while building
    void run();

    const std::string m_dir;
    const size_t m_maxLines;
    size_t m_lines = 0; // in the current log file

    std::mutex m_mutex;
    std::condition_variable m_wake;
    nlohmann::json m_pending;
    bool m_hasPending = false;
    std::function<nlohmann::json()> m_source;
    bool m_dirty = false;    // changed since source() was last called
    bool m_building = false; // source() running, m_mutex released
    bool m_stop = false;
    std::chrono::steady_clock::time_point m_nextWrite;
    std::thread m_writer; // last: it uses the members above
};

// The TCAM size in /etc/mirswitch/semantic.json, {"tcam_routes": <n >= 1>}. read() looks at
// the file again only when it changed (mtime, size or inode). While it is missing or invalid
// the last good value stays, or `fallback` if there never was one. Not thread-safe.
class CapacityFile
{
public:
    explicit CapacityFile(std::string path = "/etc/mirswitch/semantic.json", size_t fallback = 4096);
    size_t read();

private:
    const std::string m_path;
    size_t m_value;
    std::string m_seen; // identity of the file m_value was last taken from
};

} // namespace mirsw
