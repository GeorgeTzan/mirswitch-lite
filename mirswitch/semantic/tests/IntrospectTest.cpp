#include "Introspect.h"

#include <gtest/gtest.h>

#include <sys/stat.h>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <cstdlib>
#include <stdexcept>
#include <fstream>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

using namespace mirsw;
using nlohmann::json;

namespace
{

std::string tempDir()
{
    char path[] = "/tmp/mirsw-introspect-XXXXXX";
    const char* made = mkdtemp(path);
    EXPECT_NE(made, nullptr);
    return path;
}

std::vector<std::string> lines(const std::string& path)
{
    std::ifstream in(path);
    std::vector<std::string> out;
    for (std::string line; std::getline(in, line);)
        out.push_back(line);
    return out;
}

std::string slurp(std::istream& in)
{
    std::ostringstream s;
    s << in.rdbuf();
    return s.str();
}

json readJson(const std::string& path)
{
    std::ifstream in(path);
    return json::parse(slurp(in), nullptr, false);
}

bool exists(const std::string& path)
{
    struct stat st;
    return stat(path.c_str(), &st) == 0;
}

void writeFile(const std::string& path, const std::string& text)
{
    std::ofstream out(path, std::ios::trunc);
    out << text;
}

json tablesWith(int n)
{
    return json{{"prefixes", json::array({n})}};
}

void sleepMs(int ms)
{
    std::this_thread::sleep_for(std::chrono::milliseconds(ms));
}

} // namespace

TEST(Introspect, LogRotatesAtMax)
{
    const std::string dir = tempDir();
    Introspect in(dir, 10);
    for (int i = 0; i < 25; i++)
        in.logCall("create ROUTE_ENTRY", std::to_string(i), Result{});

    const auto current = lines(dir + "/sai2vpp.jsonl");
    const auto previous = lines(dir + "/sai2vpp.jsonl.1");
    ASSERT_EQ(current.size(), 5u);
    ASSERT_EQ(previous.size(), 10u);
    EXPECT_EQ(json::parse(previous.front())["sai"], "create ROUTE_ENTRY 10");
    EXPECT_EQ(json::parse(current.back())["sai"], "create ROUTE_ENTRY 24");
}

TEST(Introspect, LogCountsLinesLeftByAnEarlierRun)
{
    const std::string dir = tempDir();
    writeFile(dir + "/sai2vpp.jsonl", "{}\n{}\n{\"cut"); // killed in the middle of a line
    Introspect in(dir, 4);
    in.logCall("remove ROUTE_ENTRY", "a", Result{});
    EXPECT_EQ(lines(dir + "/sai2vpp.jsonl").size(), 4u);
    EXPECT_EQ(json::parse(lines(dir + "/sai2vpp.jsonl").back())["sai"], "remove ROUTE_ENTRY a");
    in.logCall("remove ROUTE_ENTRY", "b", Result{});
    EXPECT_EQ(lines(dir + "/sai2vpp.jsonl").size(), 1u);
    EXPECT_EQ(lines(dir + "/sai2vpp.jsonl.1").size(), 4u);
}

TEST(Introspect, LogLineCarriesTheVppOps)
{
    const std::string dir = tempDir();
    Introspect in(dir + "/not/yet/there");
    Result r;
    r.ops.push_back(VppRouteOp{OpKind::Add, Prefix{3, "192.168.12.0/24"},
                               {Path{"10.0.0.1", 0x60}, Path{"10.0.0.3", 0x61}}});
    in.logCall("create ROUTE_ENTRY", "192.168.12.0/24", r);

    const auto all = lines(dir + "/not/yet/there/sai2vpp.jsonl");
    ASSERT_EQ(all.size(), 1u);
    const json line = json::parse(all[0]);
    EXPECT_GT(line["ts"].get<int64_t>(), int64_t{1700000000000});
    EXPECT_EQ(line["sai"], "create ROUTE_ENTRY 192.168.12.0/24");
    EXPECT_EQ(line["status"], "Ok");
    EXPECT_EQ(line["vpp"], json::parse(R"([{"kind":"Add","vrf":3,"prefix":"192.168.12.0/24",
        "paths":[{"ip":"10.0.0.1","rif":"oid:0x60"},{"ip":"10.0.0.3","rif":"oid:0x61"}]}])"));
    EXPECT_EQ(line.count("missing"), 0u);
}

TEST(Introspect, PlanLogLineCarriesTheSteps)
{
    const std::string dir = tempDir();
    Introspect in(dir, 2);
    const std::vector<PlanRecord> steps = {
        {"create_loopback", {}, "done"},
        {"create_bridge_domain", {}, "done"},
        {"bind_bvi", {"create_loopback", "create_bridge_domain"}, "done"}};
    in.logPlan("create ROUTER_INTERFACE", "Vlan1002 oid:0x6000000000abc", Status::Ok, steps);

    const auto all = lines(dir + "/sai2vpp.jsonl");
    ASSERT_EQ(all.size(), 1u);
    const json line = json::parse(all[0]);
    EXPECT_GT(line["ts"].get<int64_t>(), int64_t{1700000000000});
    EXPECT_EQ(line["sai"], "create ROUTER_INTERFACE Vlan1002 oid:0x6000000000abc");
    EXPECT_EQ(line["status"], "Ok");
    EXPECT_EQ(line["vpp"], json::array());
    EXPECT_EQ(line["steps"], json::parse(R"([
        {"name":"create_loopback","after":[],"result":"done"},
        {"name":"create_bridge_domain","after":[],"result":"done"},
        {"name":"bind_bvi","after":["create_loopback","create_bridge_domain"],"result":"done"}])"));

    // a failed plan, and the same line cap as logCall
    in.logPlan("create VLAN_MEMBER", "Vlan1003 oid:0x2700000000def", Status::Error,
               {{"add_bd_member", {}, "failed"}});
    in.logCall("remove ROUTE_ENTRY", "a", Result{});
    EXPECT_EQ(lines(dir + "/sai2vpp.jsonl").size(), 1u);
    const auto rotated = lines(dir + "/sai2vpp.jsonl.1");
    ASSERT_EQ(rotated.size(), 2u);
    const json failed = json::parse(rotated[1]);
    EXPECT_EQ(failed["status"], "Error");
    EXPECT_EQ(failed["steps"][0]["result"], "failed");
}

TEST(Introspect, LogRendersEveryStatus)
{
    const std::string dir = tempDir();
    Introspect in(dir);
    const std::vector<std::pair<Status, std::string>> all = {
        {Status::Ok, "Ok"},         {Status::TableFull, "TableFull"},
        {Status::InUse, "InUse"},   {Status::NotFound, "NotFound"},
        {Status::MissingDependency, "MissingDependency"},
        {Status::Exists, "Exists"}, {Status::Error, "Error"}};
    for (const auto& s : all)
    {
        Result r;
        r.status = s.first;
        r.missing = s.first == Status::MissingDependency ? 0x2a : 0;
        in.logCall("set NEXT_HOP", "x", r);
    }
    const auto got = lines(dir + "/sai2vpp.jsonl");
    ASSERT_EQ(got.size(), all.size());
    for (size_t i = 0; i < all.size(); i++)
        EXPECT_EQ(json::parse(got[i])["status"], all[i].second);
    EXPECT_EQ(json::parse(got[4])["missing"], "oid:0x2a");
    EXPECT_EQ(json::parse(got[0])["vpp"], json::array());
}

TEST(Introspect, UnwritableDirectoryAndBadTextDoNotThrow)
{
    const std::string dir = tempDir();
    writeFile(dir + "/file", "");
    Introspect blocked(dir + "/file/sub");
    EXPECT_NO_THROW(blocked.logCall("create", "x", Result{}));
    EXPECT_NO_THROW(blocked.writeSnapshot(tablesWith(1), 0, 0, 1));
    EXPECT_NO_THROW(blocked.flush());

    Introspect in(dir);
    EXPECT_NO_THROW(in.logCall("create", "\xff\xfe", Result{}));
    EXPECT_EQ(lines(dir + "/sai2vpp.jsonl").size(), 1u);
}

TEST(Introspect, SnapshotIsAtomic)
{
    const std::string dir = tempDir();
    const std::string path = dir + "/tables.json";
    Introspect in(dir);
    in.writeSnapshot(tablesWith(1), 2, 3, 4);
    EXPECT_EQ(readJson(path), json::parse(R"({"prefixes":[1],"parked":2,"used":3,"capacity":4})"));

    // A reader holding the old file keeps a whole old snapshot: the new one is another file,
    // renamed over it.
    struct stat before;
    ASSERT_EQ(stat(path.c_str(), &before), 0);
    std::ifstream held(path);
    in.writeSnapshot(tablesWith(2), 0, 0, 4);
    in.flush();
    struct stat after;
    ASSERT_EQ(stat(path.c_str(), &after), 0);
    EXPECT_NE(before.st_ino, after.st_ino);
    EXPECT_EQ(json::parse(slurp(held))["prefixes"], json::array({1}));
    EXPECT_EQ(readJson(path)["prefixes"], json::array({2}));
    EXPECT_FALSE(exists(path + ".tmp"));

    // If the temporary file cannot be written, the old snapshot stays.
    ASSERT_EQ(mkdir((path + ".tmp").c_str(), 0755), 0);
    in.writeSnapshot(tablesWith(3), 0, 0, 4);
    in.flush();
    EXPECT_EQ(readJson(path)["prefixes"], json::array({2}));
}

TEST(Introspect, SnapshotIsThrottledAndTheLastOneIsWritten)
{
    const std::string dir = tempDir();
    const std::string path = dir + "/tables.json";
    Introspect in(dir);
    const auto start = std::chrono::steady_clock::now();
    in.writeSnapshot(tablesWith(1), 0, 0, 4);
    in.writeSnapshot(tablesWith(2), 0, 0, 4);
    in.writeSnapshot(tablesWith(3), 0, 0, 4);
    const json early = readJson(path);
    if (std::chrono::steady_clock::now() - start < std::chrono::milliseconds(200))
    {
        EXPECT_EQ(early["prefixes"], json::array({1}));
    }
    // no further call: the pending snapshot still reaches the file
    for (int i = 0; i < 100 && readJson(path)["prefixes"] != json::array({3}); i++)
        sleepMs(20);
    EXPECT_EQ(readJson(path)["prefixes"], json::array({3}));
}

TEST(Introspect, DestructorFlushesThePendingSnapshot)
{
    const std::string dir = tempDir();
    {
        Introspect in(dir);
        in.writeSnapshot(tablesWith(1), 0, 0, 4);
        in.writeSnapshot(tablesWith(2), 0, 0, 4);
    }
    EXPECT_EQ(readJson(dir + "/tables.json")["prefixes"], json::array({2}));
}

// The request path only marks the tables changed; the snapshot is built at most once per
// 200 ms, on the writer thread, so filling a table of N routes costs O(N) builds per 200 ms
// instead of one O(N) build per request.
TEST(Introspect, ChangedSnapshotIsBuiltOnlyWhenWritten)
{
    const std::string dir = tempDir();
    const std::string path = dir + "/tables.json";
    std::atomic<int> state(0);
    std::atomic<int> builds(0);
    std::atomic<bool> onCaller(false);
    const auto caller = std::this_thread::get_id();
    Introspect in(dir);
    in.setSnapshotSource([&]() {
        builds++;
        if (std::this_thread::get_id() == caller)
            onCaller = true;
        return json{{"state", state.load()}};
    });

    sleepMs(300);
    EXPECT_EQ(builds.load(), 0) << "nothing changed, nothing to build";
    EXPECT_FALSE(exists(path));

    const auto start = std::chrono::steady_clock::now();
    const int n = 2000;
    for (int i = 1; i <= n; i++)
    {
        state = i;
        in.snapshotChanged();
    }
    const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
                             std::chrono::steady_clock::now() - start).count();
    for (int i = 0; i < 100 && readJson(path)["state"] != n; i++)
        sleepMs(20);
    EXPECT_EQ(readJson(path)["state"], n);
    // one at once, then one per 200 ms of the burst, then the trailing one
    EXPECT_LE(builds.load(), 2 + static_cast<int>(elapsed / 200) + 1) << elapsed << " ms";
    EXPECT_FALSE(onCaller.load());

    sleepMs(300);
    const int settled = builds.load();
    sleepMs(300);
    EXPECT_EQ(builds.load(), settled) << "no build without a change";
}

TEST(Introspect, DestructorBuildsAPendingChange)
{
    const std::string dir = tempDir();
    std::atomic<int> state(0);
    {
        Introspect in(dir);
        in.setSnapshotSource([&]() { return json{{"state", state.load()}}; });
        state = 1;
        in.snapshotChanged();
        state = 2;
        in.snapshotChanged(); // within 200 ms of the first write: left to the trailing write
        state = 3;
        in.snapshotChanged();
    }
    EXPECT_EQ(readJson(dir + "/tables.json")["state"], 3);
}

TEST(Introspect, ThrowingSourceDoesNotStopTheWriter)
{
    const std::string dir = tempDir();
    std::atomic<bool> fail(true);
    Introspect in(dir);
    in.setSnapshotSource([&]() -> json {
        if (fail)
            throw std::runtime_error("boom");
        return json{{"ok", true}};
    });
    EXPECT_NO_THROW(in.snapshotChanged());
    sleepMs(300);
    EXPECT_FALSE(exists(dir + "/tables.json"));
    fail = false;
    in.snapshotChanged();
    for (int i = 0; i < 100 && !exists(dir + "/tables.json"); i++)
        sleepMs(20);
    EXPECT_EQ(readJson(dir + "/tables.json")["ok"], true);
}

TEST(CapacityFile, ReadsAtStartAndAfterAChange)
{
    const std::string path = tempDir() + "/semantic.json";
    writeFile(path, "{\"tcam_routes\": 10}");
    CapacityFile file(path);
    EXPECT_EQ(file.read(), 10u);

    writeFile(path + ".new", "{\"tcam_routes\": 7}");
    ASSERT_EQ(rename((path + ".new").c_str(), path.c_str()), 0);
    EXPECT_EQ(file.read(), 7u);
}

TEST(CapacityFile, MissingOrBadContentKeepsTheLastGoodValue)
{
    const std::string path = tempDir() + "/semantic.json";
    CapacityFile file(path);
    EXPECT_EQ(file.read(), 4096u);
    for (const char* bad : {"", "{", "[]", "{}", "{\"tcam_routes\": 0}", "{\"tcam_routes\": -3}",
                            "{\"tcam_routes\": 1.5}", "{\"tcam_routes\": \"8\"}"})
    {
        writeFile(path, bad);
        EXPECT_EQ(file.read(), 4096u) << bad;
    }
    writeFile(path, "{\"tcam_routes\": 12}");
    EXPECT_EQ(file.read(), 12u);
    writeFile(path, "{\"tcam_routes\": 0}");
    EXPECT_EQ(file.read(), 12u);
    ASSERT_EQ(unlink(path.c_str()), 0);
    EXPECT_EQ(file.read(), 12u);
}
