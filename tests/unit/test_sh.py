import pytest

from mlab import _sh


def test_failing_command_error_shows_stderr_and_rc():
    with pytest.raises(_sh.ShellError) as e:
        _sh.run(["sh", "-c", "echo boom >&2; exit 3"])
    assert "boom" in str(e.value) and "3" in str(e.value)


def test_check_false_returns_stdout():
    assert _sh.run(["sh", "-c", "echo hi; exit 1"], check=False).strip() == "hi"


def test_run_times_out():
    with pytest.raises(_sh.ShellError) as e:
        _sh.run(["sleep", "5"], timeout=0.2)
    assert e.value.returncode == -9
