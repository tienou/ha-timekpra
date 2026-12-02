"""SSH connection handler for Timekpra."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import logging
import re
import shlex
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import asyncssh

from .timekpr_data import parse_userinfo, valid_hour_range

_LOGGER = logging.getLogger(__name__)

# TCP connect + SSH handshake + auth. Without it a powered-off machine makes
# asyncssh wait for the OS TCP timeout (~2 min on Linux) per host.
CONNECT_TIMEOUT = 15
# A remote command that never returns (hung D-Bus call, sudo prompt…) must
# not block the coordinator forever.
COMMAND_TIMEOUT = 30

# Prefix of a sudo call whose password is sent on stdin (see _sudo()).
_SUDO_STDIN = "sudo -S -p ''"

# Open session connection for the *current asyncio task* (see session()).
# A ContextVar (not an instance attribute) so that two overlapping sessions
# — e.g. the periodic refresh and a profile push running in a background
# task — never use or close each other's connection.
_SESSION: ContextVar[tuple[Any, Any] | None] = ContextVar(
    "timekpra_ssh_session", default=None
)

CONFIG_PATHS = [
    "/var/lib/timekpr/config/timekpr.{user}.conf",
    "/etc/timekpr/timekpra.{user}.conf",
    "/etc/timekpr/timekpr.{user}.conf",
    "/etc/timekpra/timekpra.{user}.conf",
]

TIME_PATHS = [
    "/var/lib/timekpr/work/{user}.time",
    "/var/lib/timekpr/work/timekpra.{user}.time",
    "/var/lib/timekpra/timekpra.{user}.time",
]


def _sanitize(value: str) -> str:
    """Sanitize a string for safe shell use.

    Leading dashes are stripped too, so the value can never be read as an
    option by the remote command (``timekpra``, ``find``…).
    """
    return re.sub(r"[^a-zA-Z0-9_.\-]", "", str(value)).lstrip("-")


class TimekpraCommandError(Exception):
    """A remote command was reached but exited non-zero.

    Distinct from connectivity errors (``OSError`` / ``asyncssh.Error``):
    the machine answered, but the command itself failed (e.g. wrong sudo
    password, missing NOPASSWD rule, or a ``timekpra`` CLI error). Such a
    failure must NOT be mistaken for success or for "machine offline".
    """

    def __init__(self, returncode: int, stderr: str, stdout: str = "") -> None:
        self.returncode = returncode
        self.output = stderr or stdout
        super().__init__(f"exit {returncode}: {self.output or 'no error output'}")


class TimekpraSSH:
    """Handle SSH connections to the remote machine."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str = "",
        host_vpn: str = "",
        ssh_key: str = "",
        ssh_key_passphrase: str = "",
        sudo_password: str = "",
        host_key: str = "",
    ) -> None:
        self._host = host
        self._host_vpn = host_vpn
        self._port = port
        self._username = username
        self._password = password
        self._ssh_key = ssh_key
        self._ssh_key_passphrase = ssh_key_passphrase
        # Password used for ``sudo -S``. Falls back to the SSH password so
        # existing password-based setups keep working unchanged. When empty
        # (typical with key auth) we rely on passwordless sudo (NOPASSWD).
        self._sudo_password = sudo_password or password
        self._client_keys: list | None = None
        # Pinned server host key (OpenSSH public-key line). Empty until the
        # first connection learns it (Trust On First Use). When set, the
        # server must present this exact key or the connection is refused.
        self._host_key = host_key
        # Async callback invoked with the learned key so the caller can
        # persist it. Set by the coordinator after loading its store.
        self.host_key_saver: Any = None
        self._config_path: str | None = None
        self._time_path: str | None = None
        # True after the machine refused our credentials (until a login
        # succeeds): the coordinator then starts the re-auth flow.
        self.auth_failed = False

    def set_host_key(self, host_key: str) -> None:
        """Set (or clear) the pinned host key."""
        self._host_key = host_key or ""

    def _known_hosts(self) -> Any:
        """Build the asyncssh ``known_hosts`` argument.

        Returns a single-key trust tuple when a key is pinned (asyncssh
        then rejects any other host key), or ``None`` to accept the key on
        first use (TOFU). A stored-but-unparseable key is discarded so the
        next connection re-learns it rather than failing forever.
        """
        if self._host_key:
            try:
                return ([asyncssh.import_public_key(self._host_key)], [], [])
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Stored host key unreadable (%s); will re-learn on next connect",
                    err,
                )
                self._host_key = ""
        return None

    async def _learn_host_key(self, conn: asyncssh.SSHClientConnection) -> None:
        """Capture and persist the server host key on first connect (TOFU)."""
        try:
            server_key = conn.get_server_host_key()
            if server_key is None:
                return
            key_str = server_key.export_public_key().decode().strip()
            self._host_key = key_str
            _LOGGER.info(
                "Pinned SSH host key (%s)", server_key.get_fingerprint()
            )
            if self.host_key_saver is not None:
                await self.host_key_saver(key_str)
        except Exception as err:  # noqa: BLE001 — never break a working connection
            _LOGGER.debug("Could not capture host key for pinning: %s", err)

    def _get_client_keys(self) -> list:
        """Parse the private key once and cache it.

        Raises ``asyncssh.KeyImportError`` if the key (or its passphrase)
        is invalid.
        """
        if not self._ssh_key:
            return []
        if self._client_keys is None:
            key = asyncssh.import_private_key(
                self._ssh_key,
                passphrase=self._ssh_key_passphrase or None,
            )
            self._client_keys = [key]
        return self._client_keys

    def _sudo(self, command: str) -> str:
        """Wrap a command with sudo.

        With a sudo password, ``sudo -S`` reads it from the channel's stdin,
        which ``_run_on_conn`` feeds. The password is NEVER part of the
        command line: that line is logged by asyncssh (INFO) in Home
        Assistant's log and visible in the target machine's process list.
        Without a password, non-interactive sudo (requires NOPASSWD).
        ``-p ''`` suppresses the prompt so it never leaks into stdout.
        """
        if self._sudo_password:
            return f"{_SUDO_STDIN} {command}"
        return f"sudo -n {command}"

    def _connect_kwargs(self) -> dict[str, Any]:
        """Build the asyncssh.connect kwargs (auth + host-key pinning)."""
        kwargs: dict[str, Any] = {
            "port": self._port,
            "username": self._username,
            # Pinned key once known; None accepts the key on first use (TOFU).
            "known_hosts": self._known_hosts(),
            "login_timeout": 10,
            "connect_timeout": CONNECT_TIMEOUT,
            # Detect a machine that went to sleep mid-session within ~45 s
            # instead of waiting for the TCP timeout (minutes).
            "keepalive_interval": 15,
            "keepalive_count_max": 3,
        }
        if self._ssh_key:
            # Key-based auth: never send the password to the SSH layer.
            kwargs["client_keys"] = self._get_client_keys()
        else:
            kwargs["password"] = self._password
            kwargs["client_keys"] = []
        return kwargs

    async def _run_on_conn(
        self, conn: asyncssh.SSHClientConnection, command: str, check: bool
    ) -> str:
        """Run one command on an open connection (create_process streaming).

        Uses create_process rather than conn.run(): asyncssh's
        SSHCompletedProcess is a versioned Record whose fields vary (2.17.0
        lacks .stdout / .exit_status), whereas SSHClientProcess exposes
        stdout/stderr/returncode as stable properties.
        """
        proc = None
        try:
            async with asyncio.timeout(COMMAND_TIMEOUT):
                # Opening the channel is inside the timeout too: a machine
                # that fell asleep must not block the coordinator.
                proc = await conn.create_process(command)
                if self._sudo_password and command.startswith(_SUDO_STDIN):
                    # sudo -S reads the password from stdin (kept off the
                    # command line), then EOF so nothing waits for more input.
                    proc.stdin.write(self._sudo_password + "\n")
                    proc.stdin.write_eof()
                stdout_data = await proc.stdout.read()
                stderr_data = await proc.stderr.read()
                await proc.wait_closed()
        except TimeoutError:
            # TimeoutError is an OSError: callers treat it like "unreachable"
            # (queued for later) instead of hanging the refresh forever.
            if proc is not None:
                proc.close()
            raise
        returncode = proc.returncode
        if returncode is None:
            raise asyncssh.ConnectionLost("SSH command closed without an exit status")
        if check and returncode != 0:
            raise TimekpraCommandError(
                returncode, stderr_data.strip(), stdout_data.strip()
            )
        return stdout_data or ""

    async def _execute_on_host(
        self, host: str, command: str, check: bool = False
    ) -> str:
        """Open a one-shot connection to a host and run a single command."""
        _LOGGER.debug(
            "SSH connecting to %s@%s:%s (%s auth)",
            self._username, host, self._port,
            "key" if self._ssh_key else "password",
        )
        async with asyncssh.connect(host, **self._connect_kwargs()) as conn:
            self.auth_failed = False
            if not self._host_key:
                await self._learn_host_key(conn)
            return await self._run_on_conn(conn, command, check)

    def _current_session_conn(self) -> Any:
        """Session connection opened by the current task for this host, if any."""
        current = _SESSION.get()
        if current is not None and current[0] is self:
            return current[1]
        return None

    @asynccontextmanager
    async def session(self) -> AsyncIterator[bool]:
        """Reuse ONE SSH connection for every execute() call in the block.

        Opens a single connection (trying the VPN host as fallback). If no host
        is reachable, execute() transparently falls back to per-command
        connects (which then surface the error / queue as usual) — so this is a
        pure performance optimization with no behavioural change when offline.

        Yields True when a connection is open. The connection is bound to the
        current asyncio task (ContextVar): concurrent sessions in other tasks
        get their own connection, and a nested session reuses the outer one.
        """
        if self._current_session_conn() is not None:
            yield True
            return
        conn = await self._open_session_conn()
        token = _SESSION.set((self, conn)) if conn is not None else None
        try:
            yield conn is not None
        finally:
            if token is not None:
                _SESSION.reset(token)
            if conn is not None:
                conn.close()
                try:
                    async with asyncio.timeout(5):
                        await conn.wait_closed()
                except Exception:  # noqa: BLE001
                    pass

    async def _open_session_conn(self) -> Any:
        """Open one connection for a session, or None if no host is reachable."""
        hosts = [self._host] + ([self._host_vpn] if self._host_vpn else [])
        for host in hosts:
            try:
                conn = await asyncssh.connect(host, **self._connect_kwargs())
            except (asyncssh.PermissionDenied, asyncssh.HostKeyNotVerifiable) as err:
                # Not a "machine off" situation: make it visible.
                _LOGGER.error("SSH session refused by %s: %s", host, err)
                if isinstance(err, asyncssh.PermissionDenied):
                    self.auth_failed = True
                continue
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("SSH session connect failed on %s: %s", host, err)
                continue
            if not self._host_key:
                await self._learn_host_key(conn)
            _LOGGER.debug("SSH session opened to %s", host)
            self.auth_failed = False
            return conn
        return None

    async def execute(self, command: str, check: bool = False) -> str:
        """Execute a command via SSH, trying the VPN host as fallback.

        When ``check`` is True, a non-zero exit status raises
        ``TimekpraCommandError`` instead of silently returning empty output.
        """
        # Reuse the open session connection when one is active (perf).
        session_conn = self._current_session_conn()
        if session_conn is not None:
            return await self._run_on_conn(session_conn, command, check)

        hosts = [self._host]
        if self._host_vpn:
            hosts.append(self._host_vpn)

        last_err: Exception | None = None
        for host in hosts:
            try:
                return await self._execute_on_host(host, command, check)
            except TimekpraCommandError:
                # The machine answered and the command failed; the VPN host
                # is the same machine, so don't retry — surface it.
                raise
            except asyncssh.PermissionDenied as err:
                _LOGGER.error("SSH auth failed on %s: %s", host, err)
                self.auth_failed = True
                raise
            except asyncssh.HostKeyNotVerifiable as err:
                # Fail closed: do NOT send credentials to an unverified host.
                _LOGGER.error(
                    "SSH host key mismatch on %s — refusing to connect "
                    "(possible MITM, or the machine's host key changed). "
                    "Re-add the integration to re-pin the key. %s",
                    host, err,
                )
                last_err = err
            except asyncssh.DisconnectError as err:
                _LOGGER.debug("SSH disconnect on %s: code=%s reason=%s", host, err.code, err.reason)
                last_err = err
            except OSError as err:
                _LOGGER.debug("SSH unreachable on %s: %s", host, err)
                last_err = err
            except Exception as err:
                _LOGGER.debug("SSH error on %s [%s]: %s", host, type(err).__name__, err)
                last_err = err

        # str(TimeoutError()) is empty: always name the error type.
        _LOGGER.error(
            "SSH failed on all hosts (%s): %s %s",
            ", ".join(hosts), type(last_err).__name__, last_err,
        )
        raise last_err  # type: ignore[misc]

    async def test_connection(self) -> bool:
        """Test SSH connectivity."""
        try:
            result = await self.execute("echo ok")
            return "ok" in result
        except Exception as err:
            _LOGGER.error("SSH connection test failed: %s", err)
            return False

    # ── Config reading ─────────────────────────────────────────────

    async def _find_path(self, user: str, candidates: list[str]) -> str | None:
        """Find an existing file among candidates, with filesystem search fallback."""
        safe_user = _sanitize(user)
        # Try known paths first
        for template in candidates:
            path = template.format(user=safe_user)
            # Run test directly so a sudoers rule restricted to test still
            # works. A missing file returns 1 without any output.
            try:
                await self.execute(
                    self._sudo(f"test -f {shlex.quote(path)}"), check=True
                )
            except TimekpraCommandError as err:
                if err.returncode != 1 or err.output:
                    raise
                continue
            _LOGGER.debug("Found file at known path: %s", path)
            return path
        # Fallback: search the filesystem for the right extension and USE the
        # first match (previously the result was logged but discarded).
        suffix = "conf" if candidates[0].endswith(".conf") else "time"
        _LOGGER.debug("Known paths failed, searching filesystem for %s.%s", safe_user, suffix)
        # Exact file names only ("timekpr.<user>.conf", "<user>.time"):
        # '*<user>*' also matched another child's file ("ana" → "anabelle").
        result = await self.execute(
            self._sudo(
                f"find /etc /var/lib \\( -name '{safe_user}.{suffix}' "
                f"-o -name '*.{safe_user}.{suffix}' \\) 2>/dev/null"
            )
        )
        for line in result.splitlines():
            line = line.strip()
            if line:
                _LOGGER.info("Found timekpr file via filesystem search: %s", line)
                return line
        _LOGGER.warning("No .%s file found for user %s on filesystem", suffix, safe_user)
        return None

    async def get_config(self, user: str) -> dict[str, str] | None:
        """Read and parse timekpra config for a user.

        Returns None when the file can't be read:
        a failed ``sudo cat`` used to yield an empty dict, which was then
        taken for a valid config full of defaults and saved as such.
        """
        if not self._config_path:
            self._config_path = await self._find_path(user, CONFIG_PATHS)
        if not self._config_path:
            _LOGGER.error("Config file not found for user %s", user)
            return None
        try:
            output = await self.execute(
                self._sudo(f"cat {shlex.quote(self._config_path)}"), check=True
            )
        except TimekpraCommandError as err:
            _LOGGER.error("Failed to read config %s: %s", self._config_path, err)
            self._config_path = None  # re-locate next time
            return None
        config = self._parse_ini(output)
        if not config:
            _LOGGER.warning("Config file %s is empty", self._config_path)
            return None
        return config

    async def get_time_spent(self, user: str) -> dict[str, str] | None:
        """Read time-tracking data (``<user>.time``) for a user."""
        if not self._time_path:
            self._time_path = await self._find_path(user, TIME_PATHS)
        if not self._time_path:
            return None
        try:
            output = await self.execute(
                self._sudo(f"cat {shlex.quote(self._time_path)}"), check=True
            )
        except TimekpraCommandError:
            self._time_path = None
            return None
        return self._parse_ini(output) or None

    async def get_user_info(self, user: str) -> dict[str, str] | None:
        """Ask Timekpr for live time, falling back to its saved counters."""
        safe_user = _sanitize(user)
        try:
            output = await self.execute(
                self._sudo(f"timekpra --userinfort '{safe_user}'"), check=True
            )
        except TimekpraCommandError:
            # Older versions or a restricted sudoers rule may only allow
            # --userinfo. Let SSH connection failures propagate.
            pass
        else:
            info = parse_userinfo(output)
            if "ACTUAL_TIME_LEFT_DAY" in info or "TIME_LEFT_DAY" in info:
                return info

        output = await self.execute(
            self._sudo(f"timekpra --userinfo '{safe_user}'"), check=True
        )
        return parse_userinfo(output) or None

    @staticmethod
    def _parse_ini(raw: str) -> dict[str, str]:
        """Parse an INI-style file into a flat dict (ignoring sections)."""
        config: dict[str, str] = {}
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("["):
                continue
            if "=" in line:
                key, _, value = line.partition("=")
                config[key.strip()] = value.strip()
        return config

    # ── Setters (timekpra CLI) ─────────────────────────────────────

    async def set_allowed_days(self, user: str, days: list[int]) -> None:
        """Set which week days the user is allowed to log in."""
        safe_user = _sanitize(user)
        days_str = ";".join(
            str(d) for d in sorted({int(d) for d in days}) if 1 <= d <= 7
        )
        await self.execute(
            self._sudo(f"timekpra --setalloweddays '{safe_user}' '{days_str}'"),
            check=True,
        )

    async def set_allowed_hours(
        self,
        user: str,
        hour_start: int,
        hour_end: int,
        minute_start: int = 0,
        minute_end: int = 59,
    ) -> None:
        """Set allowed login hours with optional minute precision.

        Uses timekpra bracket syntax: ``hour[mm_start-mm_end]``.
        Example: ``7[30-59];8;9;...;20[00-45]`` for 7:30→20:45.
        """
        safe_user = _sanitize(user)
        hour_start, hour_end = int(hour_start), int(hour_end)
        minute_start, minute_end = int(minute_start), int(minute_end)
        if not valid_hour_range(hour_start, hour_end, minute_start, minute_end):
            # An empty range would send '' (or "7[50-10]") to timekpra.
            raise ValueError(
                f"invalid allowed hours {hour_start}:{minute_start:02d}"
                f"-{hour_end}:{minute_end:02d}"
            )

        # When minute_end is 0, the user means "up to hour_end:00",
        # i.e. the last full allowed hour is hour_end - 1.
        if minute_end == 0 and hour_end > hour_start:
            hour_end -= 1
            minute_end = 59

        parts: list[str] = []
        for h in range(hour_start, hour_end + 1):
            if h == hour_start == hour_end:
                # Single-hour range
                if minute_start > 0 or minute_end < 59:
                    parts.append(f"{h}[{minute_start:02d}-{minute_end:02d}]")
                else:
                    parts.append(str(h))
            elif h == hour_start and minute_start > 0:
                parts.append(f"{h}[{minute_start:02d}-59]")
            elif h == hour_end and minute_end < 59:
                parts.append(f"{h}[00-{minute_end:02d}]")
            else:
                parts.append(str(h))

        hours_str = ";".join(parts)
        await self.execute(
            self._sudo(f"timekpra --setallowedhours '{safe_user}' 'ALL' '{hours_str}'"),
            check=True,
        )

    async def set_time_limits(self, user: str, limits_minutes: list[int]) -> None:
        """Set per-day time limits (7 values given in minutes).

        timekpr expects integer SECONDS per weekday, so convert minutes → s.
        (Read side parses LIMITS_PER_WEEKDAYS as seconds // 60.)
        """
        safe_user = _sanitize(user)
        limits_str = ";".join(str(int(m) * 60) for m in limits_minutes)
        await self.execute(
            self._sudo(f"timekpra --settimelimits '{safe_user}' '{limits_str}'"),
            check=True,
        )

    async def set_time_limit_week(self, user: str, hours: int) -> None:
        """Set the weekly limit (given in hours). timekpr expects SECONDS."""
        safe_user = _sanitize(user)
        await self.execute(
            self._sudo(
                f"timekpra --settimelimitweek '{safe_user}' '{int(hours) * 3600}'"
            ),
            check=True,
        )

    async def set_time_limit_month(self, user: str, hours: int) -> None:
        """Set the monthly limit (given in hours). timekpr expects SECONDS."""
        safe_user = _sanitize(user)
        await self.execute(
            self._sudo(
                f"timekpra --settimelimitmonth '{safe_user}' '{int(hours) * 3600}'"
            ),
            check=True,
        )

    async def set_track_inactive(self, user: str, track: bool) -> None:
        safe_user = _sanitize(user)
        val = "true" if track else "false"
        await self.execute(
            self._sudo(f"timekpra --settrackinactive '{safe_user}' '{val}'"),
            check=True,
        )

    async def set_time_left(self, user: str, operator: str, seconds: int) -> None:
        """Set time left for user: operator is '+', '-', or '='."""
        safe_user = _sanitize(user)
        if operator not in ("+", "-", "="):
            raise ValueError(f"invalid operator {operator!r}")
        await self.execute(
            self._sudo(
                f"timekpra --settimeleft '{safe_user}' '{operator}' '{int(seconds)}'"
            ),
            check=True,
        )

    async def set_lockout_type(self, user: str, lockout_type: str) -> None:
        safe_user = _sanitize(user)
        safe_type = _sanitize(lockout_type)
        await self.execute(
            self._sudo(f"timekpra --setlockouttype '{safe_user}' '{safe_type}'"),
            check=True,
        )
