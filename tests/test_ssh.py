"""Tests for the SSH layer (no network: connections are faked)."""
from __future__ import annotations

import asyncio

import pytest

from conftest import load
from test_timekpr_data import USERINFO_LOGGED_IN, USERINFO_LOGGED_OUT

ssh_mod = load("ssh")
TimekpraSSH = ssh_mod.TimekpraSSH


def make(**kw) -> TimekpraSSH:
    return TimekpraSSH(host="10.0.0.1", port=22, username="parents", **kw)


def run(coro):
    return asyncio.run(coro)


class Recorder:
    """Replace execute() and record the remote command lines."""

    def __init__(self, ssh: TimekpraSSH, output: str = "", exc: Exception | None = None):
        self.commands: list[tuple[str, bool]] = []
        self.output = output
        self.exc = exc
        ssh.execute = self  # type: ignore[method-assign]

    async def __call__(self, command: str, check: bool = False) -> str:
        self.commands.append((command, check))
        if self.exc is not None:
            raise self.exc
        return self.output


def test_sanitize_never_yields_an_option():
    assert ssh_mod._sanitize("--rf") == "rf"
    assert ssh_mod._sanitize("camille; rm -rf /") == "camillerm-rf"
    assert ssh_mod._sanitize("jean-paul.d") == "jean-paul.d"


def test_connect_kwargs_has_connect_timeout():
    kwargs = make(password="pw")._connect_kwargs()
    assert kwargs["connect_timeout"] == ssh_mod.CONNECT_TIMEOUT
    assert kwargs["password"] == "pw"


def test_sudo_password_never_on_the_command_line():
    cmd = make(password="it's secret")._sudo("cat /x")
    assert cmd == "sudo -S -p '' cat /x"
    assert "secret" not in cmd
    assert make(ssh_key="", sudo_password="")._sudo("ls") == "sudo -n ls"


class _Stdin:
    def __init__(self):
        self.data = ""
        self.eof = False

    def write(self, data):
        self.data += data

    def write_eof(self):
        self.eof = True


class _Done:
    async def read(self):
        return ""


def _proc_conn(exit_code=0, output=""):
    class Output(_Done):
        async def read(self):
            return output

    class Proc:
        stdin = _Stdin()
        stdout = Output()
        stderr = _Done()
        returncode = exit_code

        async def wait_closed(self):
            return None

    class Conn:
        commands: list[str] = []

        async def create_process(self, command):
            Conn.commands.append(command)
            return Proc()

    return Conn(), Proc


def test_sudo_password_is_sent_on_stdin():
    ssh = make(sudo_password="it's secret")
    conn, proc = _proc_conn()
    run(ssh._run_on_conn(conn, ssh._sudo("timekpra --userinfo 'x'"), True))
    assert conn.commands == ["sudo -S -p '' timekpra --userinfo 'x'"]
    assert proc.stdin.data == "it's secret\n"
    assert proc.stdin.eof


def test_no_stdin_password_without_sudo():
    ssh = make(sudo_password="pw")
    conn, proc = _proc_conn()
    run(ssh._run_on_conn(conn, "echo ok", False))
    assert proc.stdin.data == ""


def test_command_error_keeps_diagnostic_printed_to_stdout():
    conn, _ = _proc_conn(exit_code=1, output="Not enough time limits\n")
    with pytest.raises(ssh_mod.TimekpraCommandError, match="Not enough time limits"):
        run(make()._run_on_conn(conn, "timekpra --settimelimits", True))


def test_command_without_exit_status_is_not_confirmed():
    conn, _ = _proc_conn(exit_code=None)
    with pytest.raises(ssh_mod.asyncssh.ConnectionLost):
        run(make()._run_on_conn(conn, "timekpra --settimelimits", True))


def test_set_allowed_hours_command_and_validation():
    ssh = make()
    rec = Recorder(ssh)
    run(ssh.set_allowed_hours("camille", 8, 20, 30, 45))
    assert rec.commands == [(
        "sudo -n timekpra --setallowedhours 'camille' 'ALL' "
        "'8[30-59];9;10;11;12;13;14;15;16;17;18;19;20[00-45]'",
        True,
    )]
    with pytest.raises(ValueError):
        run(ssh.set_allowed_hours("camille", 21, 20, 0, 59))
    with pytest.raises(ValueError):
        run(ssh.set_allowed_hours("camille", 8, 8, 0, 0))
    assert len(rec.commands) == 1  # nothing sent for the invalid ranges


def test_set_time_left_rejects_unknown_operator():
    ssh = make()
    rec = Recorder(ssh)
    run(ssh.set_time_left("camille", "-", 3600))
    assert rec.commands[0][0] == "sudo -n timekpra --settimeleft 'camille' '-' '3600'"
    with pytest.raises(ValueError):
        run(ssh.set_time_left("camille", "'; reboot; '", 1))


def test_set_allowed_days_filters_values():
    ssh = make()
    rec = Recorder(ssh)
    run(ssh.set_allowed_days("camille", [7, 1, 1, 9, 0]))
    assert rec.commands[0][0] == "sudo -n timekpra --setalloweddays 'camille' '1;7'"


def test_get_user_info_prefers_live_time():
    ssh = make()
    rec = Recorder(ssh, output=USERINFO_LOGGED_IN)
    info = run(ssh.get_user_info("camille"))
    assert rec.commands == [("sudo -n timekpra --userinfort 'camille'", True)]
    assert info["ACTUAL_TIME_LEFT_DAY"] == "9000"


@pytest.mark.parametrize("unsupported", [False, True])
def test_get_user_info_falls_back_to_saved_time(unsupported):
    ssh = make()
    commands = []

    async def execute(command, check=False):
        commands.append((command, check))
        if "--userinfort" in command:
            if unsupported:
                raise ssh_mod.TimekpraCommandError(1, "Unknown option")
            return ""
        return USERINFO_LOGGED_OUT

    ssh.execute = execute
    info = run(ssh.get_user_info("camille"))
    assert commands == [
        ("sudo -n timekpra --userinfort 'camille'", True),
        ("sudo -n timekpra --userinfo 'camille'", True),
    ]
    assert info["TIME_LEFT_DAY"] == "9600"
    Recorder(ssh, output="")
    assert run(ssh.get_user_info("camille")) is None


def test_get_config_failed_or_empty_read_is_not_a_config():
    ssh = make()
    ssh._config_path = "/var/lib/timekpr/config/timekpr.camille.conf"
    Recorder(ssh, exc=ssh_mod.TimekpraCommandError(1, "sudo: a password is required"))
    assert run(ssh.get_config("camille")) is None
    assert ssh._config_path is None  # re-located next time

    ssh._config_path = "/var/lib/timekpr/config/timekpr.camille.conf"
    rec = Recorder(ssh, output="")
    assert run(ssh.get_config("camille")) is None
    assert rec.commands[0] == (
        "sudo -n cat /var/lib/timekpr/config/timekpr.camille.conf", True
    )

    Recorder(ssh, output="[DOCUMENTATION]\n#x\n[camille]\nLIMITS_PER_WEEKDAYS = 3600\n")
    assert run(ssh.get_config("camille")) == {"LIMITS_PER_WEEKDAYS": "3600"}


def test_found_path_is_shell_quoted():
    ssh = make()
    ssh._time_path = "/var/lib/odd dir/camille.time"
    rec = Recorder(ssh, output="TIME_SPENT_DAY = 5\n")
    assert run(ssh.get_time_spent("camille")) == {"TIME_SPENT_DAY": "5"}
    assert rec.commands[0][0] == "sudo -n cat '/var/lib/odd dir/camille.time'"


def test_find_fallback_uses_exact_names():
    ssh = make()
    commands = []

    async def execute(command, check=False):
        commands.append(command)
        if command.startswith("sudo -n test"):
            raise ssh_mod.TimekpraCommandError(1, "")
        return ""

    ssh.execute = execute
    run(ssh._find_path("ana", ssh_mod.TIME_PATHS))
    find_cmd = commands[-1]
    assert "-name 'ana.time'" in find_cmd
    assert "-name '*.ana.time'" in find_cmd
    assert "*ana*" not in find_cmd  # would also match "anabelle"


class FakeConn:
    def __init__(self, name: str):
        self.name = name
        self.closed = False

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


def test_sessions_in_concurrent_tasks_do_not_share_connections():
    """Two overlapping sessions (refresh + profile push) keep their own conn."""

    async def scenario():
        ssh = make()
        conns = iter([FakeConn("A"), FakeConn("B")])
        used: list[tuple[str, str]] = []

        async def fake_open():
            return next(conns)

        async def fake_run(conn, command, check):
            assert not conn.closed, f"{command} ran on a closed connection"
            used.append((command, conn.name))
            return ""

        async def fake_one_shot(host, command, check=False):
            used.append((command, "one-shot"))
            return ""

        ssh._open_session_conn = fake_open
        ssh._run_on_conn = fake_run
        ssh._execute_on_host = fake_one_shot

        a_opened = asyncio.Event()
        b_done = asyncio.Event()

        async def task_a():
            async with ssh.session() as ok:
                assert ok
                await ssh.execute("a1")
                a_opened.set()
                await b_done.wait()
                await ssh.execute("a2")  # B's session is closed by now

        async def task_b():
            await a_opened.wait()
            async with ssh.session():
                await ssh.execute("b1")
                async with ssh.session():  # nested: reuses B
                    await ssh.execute("b2")
            b_done.set()

        await asyncio.gather(task_a(), task_b())
        await ssh.execute("outside")
        return used

    used = run(scenario())
    assert used == [
        ("a1", "A"), ("b1", "B"), ("b2", "B"), ("a2", "A"), ("outside", "one-shot")
    ]


def test_session_without_connection_yields_false():
    async def scenario():
        ssh = make()

        async def fake_open():
            return None

        ssh._open_session_conn = fake_open
        async with ssh.session() as ok:
            return ok

    assert run(scenario()) is False


def test_hung_remote_command_times_out(monkeypatch):
    monkeypatch.setattr(ssh_mod, "COMMAND_TIMEOUT", 0.05)

    class Stream:
        async def read(self):
            await asyncio.sleep(10)

    class Proc:
        stdout = Stream()
        stderr = Stream()
        returncode = None
        closed = False

        def close(self):
            Proc.closed = True

        async def wait_closed(self):
            return None

    class Conn:
        async def create_process(self, command):
            return Proc()

    with pytest.raises(TimeoutError):
        run(make()._run_on_conn(Conn(), "timekpra --userinfo 'x'", False))
    assert Proc.closed
    assert issubclass(TimeoutError, OSError)  # → queued as "offline"


def test_refused_sudo_is_not_file_not_found():
    """A wrong sudo password used to look like 'file missing' (machine shown
    offline + filesystem search every 5 minutes)."""
    ssh = make()
    rec = Recorder(ssh, exc=ssh_mod.TimekpraCommandError(1, "sudo: incorrect password"))
    with pytest.raises(ssh_mod.TimekpraCommandError):
        run(ssh._find_path("camille", ssh_mod.CONFIG_PATHS))
    assert len(rec.commands) == 1 and rec.commands[0][1] is True


def test_find_path_uses_sudo_test_directly():
    ssh = make()
    rec = Recorder(ssh)
    path = run(ssh._find_path("camille", ssh_mod.CONFIG_PATHS))
    assert path == "/var/lib/timekpr/config/timekpr.camille.conf"
    assert rec.commands == [(f"sudo -n test -f {path}", True)]


def test_connect_kwargs_keepalive():
    kwargs = make(password="pw")._connect_kwargs()
    assert kwargs["keepalive_interval"] > 0 and kwargs["keepalive_count_max"] > 0
