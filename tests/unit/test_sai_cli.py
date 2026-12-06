"""mlab sai: the semantic adaptor's tables, SAI->VPP log and capacity on a mir switch."""
import json
from unittest import mock

import pytest

from mlab import _sh, cli, sai
from mlab.topo import load_topology

TOPO = "lab/topo/fabric-mir.yml"
NAME = "fab-mir-leaf1"
DIR = "/var/run/mirswitch/semantic"
LOG = f"{DIR}/sai2vpp.jsonl"
CAP = "/etc/mirswitch/semantic.json"
TABLES = {"prefixes": [], "nexthops": [], "groups": [], "parked": 0, "used": 0, "capacity": 4096}


class Fake:
    def __init__(self, files=None, fail_mv=False):
        self.files = {"tables.json": json.dumps(TABLES)} if files is None else files
        self.calls, self.written, self.fail_mv = [], {}, fail_mv

    def __call__(self, argv, check=True):
        argv = list(argv[1:] if argv[0] == "sudo" else argv)
        self.calls.append(argv)
        if argv[:2] == ["docker", "cp"]:
            with open(argv[2], encoding="utf-8") as f:
                self.written[argv[3]] = json.load(f)
        elif argv[3] == "ls":
            return "".join(f"{n}\n" for n in sorted(self.files))
        elif argv[3] == "cat":
            return self.files[argv[4].rsplit("/", 1)[1]]
        elif argv[3] == "tail":
            n = int(argv[argv.index("-n") + 1])
            return "".join(line for p in argv[argv.index("-n") + 2:]
                           for line in self.files[p.rsplit("/", 1)[1]].splitlines(True)[-n:])
        elif self.fail_mv and argv[3] == "mv":
            raise _sh.ShellError(argv, 1, "", "boom")
        return ""


def lines(*numbers):
    return "".join(json.dumps({"ts": n}) + "\n" for n in numbers)


def run_cli(*argv, fake=None, topo=TOPO):
    with mock.patch("mlab._sh.run", side_effect=fake or Fake()):
        return cli.main(["sai", *argv, "--topo", topo])


def test_sai_refused_on_vs(capsys):
    with mock.patch("mlab._sh.run") as run:
        for argv in (["leaf1", "tables"], ["leaf1", "log"], ["leaf1", "capacity", "5"]):
            for platform in ("vs", "vpp"):
                rc = cli.main(["sai", *argv, "--topo", "lab/topo/fabric.yml", "--platform", platform])
                assert rc == 2
                assert capsys.readouterr().err == f"mlab: no semantic adaptor on {platform}\n"
    run.assert_not_called()


@pytest.mark.parametrize("n", [0, -1, 1.5, "8", True])
def test_capacity_validates(n):
    with mock.patch("mlab._sh.run") as run, pytest.raises(ValueError) as e:
        sai.set_capacity(load_topology(TOPO), "mir", "leaf1", n)
    assert "at least 1" in str(e.value)
    run.assert_not_called()


def test_set_capacity_writes_temp_file_then_renames():
    fake = Fake()
    with mock.patch("mlab._sh.run", side_effect=fake):
        sai.set_capacity(load_topology(TOPO), "mir", "leaf1", 1)
    cp, mv = fake.calls
    name, tmp = cp[3].split(":", 1)
    assert name == NAME and tmp != CAP and tmp.startswith(CAP)
    assert mv == ["docker", "exec", NAME, "mv", "-f", tmp, CAP]
    assert fake.written[cp[3]] == {"tcam_routes": 1}


def test_set_capacity_removes_the_temp_file_when_the_rename_fails():
    fake = Fake(fail_mv=True)
    with mock.patch("mlab._sh.run", side_effect=fake), pytest.raises(_sh.ShellError):
        sai.set_capacity(load_topology(TOPO), "mir", "leaf1", 3)
    assert fake.calls[-1][:5] == ["docker", "exec", NAME, "rm", "-f"]


def test_tables():
    with mock.patch("mlab._sh.run", side_effect=Fake()):
        assert sai.tables(load_topology(TOPO), "mir", "leaf1") == TABLES


@pytest.mark.parametrize("text", ["", "[1]", "{"])
def test_tables_that_are_not_an_object(text):
    with mock.patch("mlab._sh.run", side_effect=Fake({"tables.json": text})), \
            pytest.raises(sai.SaiError):
        sai.tables(load_topology(TOPO), "mir", "leaf1")


def test_log_joins_the_previous_file_and_the_current_one():
    # the current file ends in a line still being written
    fake = Fake({"sai2vpp.jsonl.1": lines(1, 2, 3), "sai2vpp.jsonl": lines(4, 5) + '{"ts": '})
    with mock.patch("mlab._sh.run", side_effect=fake):
        got = sai.log(load_topology(TOPO), "mir", "leaf1", tail=4)
    assert [e["ts"] for e in got] == [2, 3, 4, 5]
    assert fake.calls[-1] == ["docker", "exec", NAME, "tail", "-q", "-n", "4", f"{LOG}.1", LOG]


def test_log_default_tail_and_no_previous_file():
    fake = Fake({"sai2vpp.jsonl": lines(*range(80))})
    with mock.patch("mlab._sh.run", side_effect=fake):
        got = sai.log(load_topology(TOPO), "mir", "leaf1")
    assert [e["ts"] for e in got] == list(range(30, 80))
    assert fake.calls[-1] == ["docker", "exec", NAME, "tail", "-q", "-n", "50", LOG]


def test_log_empty():
    with mock.patch("mlab._sh.run", side_effect=Fake({})):
        assert sai.log(load_topology(TOPO), "mir", "leaf1") == []


def test_cli(capsys):
    assert run_cli("leaf1", "tables") == 0  # --platform defaults to mir
    assert json.loads(capsys.readouterr().out) == TABLES
    assert run_cli("leaf1", "log", "--tail", "2", fake=Fake({"sai2vpp.jsonl": lines(1, 2, 3)})) == 0
    assert [json.loads(x) for x in capsys.readouterr().out.splitlines()] == [{"ts": 2}, {"ts": 3}]
    fake = Fake()
    assert run_cli("leaf1", "capacity", "128", fake=fake) == 0
    assert list(fake.written.values()) == [{"tcam_routes": 128}]


@pytest.mark.parametrize("argv,expected", [
    (["leaf1", "capacity", "0"], "at least 1"),
    (["leaf1", "capacity", "-4"], "at least 1"),
    (["leaf1", "capacity", "many"], "at least 1"),
    (["leaf1", "capacity"], "needs <n>"),
    (["leaf1", "tables", "5"], "takes no value"),
    (["leaf1", "tables", "--tail", "5"], "--tail is for log"),
    (["leaf1", "log", "--tail", "0"], "at least 1"),
    (["nosuch", "tables"], "no switch 'nosuch'"),
])
def test_cli_errors_are_one_line(capsys, argv, expected):
    assert run_cli(*argv) == 2
    err = capsys.readouterr().err
    assert expected in err and err.startswith("mlab: ") and err.count("\n") == 1


def test_missing_tables_file_is_one_line(capsys):
    def fail(argv, check=True):
        raise _sh.ShellError(argv, 1, "", "cat: no such file\n")

    assert run_cli("leaf1", "tables", fake=fail) == 2
    err = capsys.readouterr().err
    assert err.startswith("mlab: ") and err.count("\n") == 1


def test_image_ships_the_capacity_file():
    with open("lab/images/mirswitch/semantic.json", encoding="utf-8") as f:
        assert json.load(f) == {"tcam_routes": 4096}
    with open("lab/images/mirswitch/Dockerfile", encoding="utf-8") as f:
        assert f"COPY semantic.json {CAP}" in f.read()
    with open("lab/images/mirswitch/build.sh", encoding="utf-8") as f:
        assert '"$HERE"/semantic.json' in f.read()
