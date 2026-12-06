#include "Introspect.h"

#include <sys/stat.h>
#include <sys/types.h>

#include <cstdint>
#include <cstdio>
#include <fstream>
#include <sstream>
#include <utility>

namespace mirsw
{

namespace
{

using nlohmann::json;

const std::chrono::milliseconds SNAPSHOT_INTERVAL(200);

// -Wswitch (with -Werror) makes a new Status or OpKind fail the build until it is named here.
const char* statusName(Status status)
{
    switch (status)
    {
    case Status::Ok: return "Ok";
    case Status::TableFull: return "TableFull";
    case Status::InUse: return "InUse";
    case Status::NotFound: return "NotFound";
    case Status::MissingDependency: return "MissingDependency";
    case Status::Exists: return "Exists";
    case Status::Error: return "Error";
    }
    return "Unknown";
}

const char* kindName(OpKind kind)
{
    switch (kind)
    {
    case OpKind::Add: return "Add";
    case OpKind::Replace: return "Replace";
    case OpKind::Del: return "Del";
    }
    return "Unknown";
}

std::string oidText(Oid id)
{
    std::ostringstream s;
    s << "oid:0x" << std::hex << id;
    return s.str();
}

// bytes that are not UTF-8 are replaced instead of thrown on
std::string text(const json& j)
{
    return j.dump(-1, ' ', false, json::error_handler_t::replace);
}

void makeDirs(const std::string& dir)
{
    for (size_t at = dir.find('/', 1); at != std::string::npos; at = dir.find('/', at + 1))
        (void)mkdir(dir.substr(0, at).c_str(), 0755); // existing ones fail, which is fine
    (void)mkdir(dir.c_str(), 0755);
}

} // namespace

Introspect::Introspect(std::string dir, size_t max_log_lines)
    : m_dir(std::move(dir)), m_maxLines(max_log_lines)
{
    makeDirs(m_dir);
    // an earlier run's lines count against the cap; a line it left unfinished is ended
    const std::string path = m_dir + "/sai2vpp.jsonl";
    std::ifstream in(path);
    bool unfinished = false;
    for (std::string line; std::getline(in, line);)
    {
        m_lines++;
        unfinished = in.eof();
    }
    if (unfinished)
        std::ofstream(path, std::ios::app) << '\n';
    m_writer = std::thread(&Introspect::run, this);
}

Introspect::~Introspect()
{
    {
        std::lock_guard<std::mutex> lock(m_mutex);
        m_stop = true;
    }
    m_wake.notify_all();
    m_writer.join();
    flush();
}

void Introspect::logCall(const std::string& sai_op, const std::string& sai_obj, const Result& r)
{
    try
    {
        json ops = json::array();
        for (const auto& op : r.ops)
        {
            json paths = json::array();
            for (const auto& path : op.paths)
                paths.push_back({{"ip", path.ip}, {"rif", oidText(path.rif)}});
            ops.push_back({{"kind", kindName(op.kind)},
                           {"vrf", op.prefix.vrf},
                           {"prefix", op.prefix.cidr},
                           {"paths", std::move(paths)}});
        }
        const auto now = std::chrono::system_clock::now().time_since_epoch();
        json line = {
            {"ts", static_cast<int64_t>(
                       std::chrono::duration_cast<std::chrono::milliseconds>(now).count())},
            {"sai", sai_op + " " + sai_obj},
            {"status", statusName(r.status)},
            {"vpp", std::move(ops)}};
        if (r.status == Status::MissingDependency)
            line["missing"] = oidText(r.missing);
        appendLine(text(line) + "\n");
    }
    catch (...)
    {
    }
}

void Introspect::logPlan(const std::string& sai_op, const std::string& sai_obj, Status status,
                         const std::vector<PlanRecord>& steps)
{
    try
    {
        json planned = json::array();
        for (const auto& step : steps)
            planned.push_back({{"name", step.name}, {"after", step.after}, {"result", step.result}});
        const auto now = std::chrono::system_clock::now().time_since_epoch();
        json line = {
            {"ts", static_cast<int64_t>(
                       std::chrono::duration_cast<std::chrono::milliseconds>(now).count())},
            {"sai", sai_op + " " + sai_obj},
            {"status", statusName(status)},
            {"vpp", json::array()},
            {"steps", std::move(planned)}};
        appendLine(text(line) + "\n");
    }
    catch (...)
    {
    }
}

void Introspect::appendLine(const std::string& out)
{
    try
    {
        std::lock_guard<std::mutex> lock(m_mutex);
        const std::string path = m_dir + "/sai2vpp.jsonl";
        if (m_lines >= m_maxLines)
        {
            if (std::rename(path.c_str(), (path + ".1").c_str()) != 0)
                std::remove(path.c_str()); // the cap holds even then
            m_lines = 0;
        }
        std::ofstream file(path, std::ios::app);
        file << out;
        file.close(); // the stream is buffered: a full disk shows only here
        if (file)
            m_lines++;
    }
    catch (...)
    {
    }
}

void Introspect::writeSnapshot(const json& tables, size_t parked, size_t used, size_t capacity)
{
    try
    {
        json snapshot = tables;
        snapshot["parked"] = parked;
        snapshot["used"] = used;
        snapshot["capacity"] = capacity;

        std::lock_guard<std::mutex> lock(m_mutex);
        m_pending = std::move(snapshot);
        m_hasPending = true;
        if (std::chrono::steady_clock::now() >= m_nextWrite)
            writePending();
        else
            m_wake.notify_all();
    }
    catch (...)
    {
    }
}

void Introspect::setSnapshotSource(std::function<json()> source)
{
    std::lock_guard<std::mutex> lock(m_mutex);
    m_source = std::move(source);
}

void Introspect::snapshotChanged()
{
    {
        std::lock_guard<std::mutex> lock(m_mutex);
        m_dirty = true;
    }
    m_wake.notify_all();
}

void Introspect::flush()
{
    std::unique_lock<std::mutex> lock(m_mutex);
    // a build already running would finish after this one and overwrite it with older state
    while (m_building)
        m_wake.wait(lock);
    if (m_dirty)
        buildAndWrite(lock);
    else
        writePending();
}

void Introspect::buildAndWrite(std::unique_lock<std::mutex>& lock)
{
    m_dirty = false;
    m_nextWrite = std::chrono::steady_clock::now() + SNAPSHOT_INTERVAL;
    std::function<json()> source = m_source;
    m_building = true;
    lock.unlock(); // source may wait for the caller's lock; a change meanwhile sets m_dirty
    json snapshot;
    bool built = false;
    try
    {
        if (source)
        {
            snapshot = source();
            built = true;
        }
    }
    catch (...)
    {
    }
    lock.lock();
    m_building = false;
    if (built)
    {
        m_pending = std::move(snapshot);
        m_hasPending = true;
        writePending();
    }
    m_wake.notify_all(); // a flush() waiting for this build
}

void Introspect::writePending()
{
    if (!m_hasPending)
        return;
    m_hasPending = false;
    m_nextWrite = std::chrono::steady_clock::now() + SNAPSHOT_INTERVAL;
    try
    {
        const std::string path = m_dir + "/tables.json";
        const std::string tmp = path + ".tmp";
        std::ofstream file(tmp, std::ios::trunc);
        file << text(m_pending) << '\n';
        file.close();
        if (!file || std::rename(tmp.c_str(), path.c_str()) != 0)
            std::remove(tmp.c_str());
    }
    catch (...)
    {
    }
}

// the trailing write of a burst: nobody may call again to push it out
void Introspect::run()
{
    std::unique_lock<std::mutex> lock(m_mutex);
    while (!m_stop)
    {
        if (!m_hasPending && !m_dirty)
            m_wake.wait(lock);
        else if (std::chrono::steady_clock::now() < m_nextWrite)
            m_wake.wait_for(lock, m_nextWrite - std::chrono::steady_clock::now());
        else if (m_dirty)
            buildAndWrite(lock);
        else
            writePending();
    }
}

CapacityFile::CapacityFile(std::string path, size_t fallback)
    : m_path(std::move(path)), m_value(fallback)
{
}

size_t CapacityFile::read()
{
    struct stat st;
    if (stat(m_path.c_str(), &st) != 0)
        return m_value;
    std::ostringstream identity;
    identity << st.st_ino << ' ' << st.st_size << ' ' << st.st_mtim.tv_sec << ' '
             << st.st_mtim.tv_nsec;
    if (identity.str() == m_seen)
        return m_value;

    std::ifstream file(m_path);
    std::ostringstream content;
    content << file.rdbuf();
    const json j = json::parse(content.str(), nullptr, false); // no exceptions
    if (!j.is_object())
        return m_value;
    const auto n = j.find("tcam_routes");
    if (n == j.end() || !n->is_number_unsigned() || n->get<uint64_t>() == 0)
        return m_value;
    m_value = static_cast<size_t>(n->get<uint64_t>());
    m_seen = identity.str();
    return m_value;
}

} // namespace mirsw
