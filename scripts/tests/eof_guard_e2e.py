#!/usr/bin/env python3
"""End-to-end check of the Pegasus EOF guard against a real Zellij.

Usage: eof_guard_e2e.py WASM SCRATCH_DIR [--zellij PATH] [--settle SECONDS]

It builds nothing. It starts its own Zellij sessions in pseudo-terminals, fully
isolated from any other session of the machine: the configuration, cache and
socket directories are created under SCRATCH_DIR and every Zellij process gets
them through ZELLIJ_CONFIG_DIR, XDG_CACHE_HOME and ZELLIJ_SOCKET_DIR, with the
variables of a surrounding Zellij or Guake session removed.

Scenarios:
  guarded, two panes   Ctrl+D closes the focused pane, then detaches on the last
                       one; the session survives a re-attach and CloseFocus
                       (Alt+w) still ends it.
  guarded, two tabs    panes are counted across tabs.
  control, no plugin   Ctrl+D on the last pane ends the session.

Every step prints one line. The exit status is 0 only when every step matched.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import pty
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

GRANTER = Path(__file__).resolve().parents[1] / "grant-pegasus-eof-guard-permission.py"
CTRL_D = b"\x04"
ALT_W = b"\x1bw"
# A Unix socket path is limited to about 108 bytes and Zellij appends its own
# sub-directory and the session name to the socket directory.
MAX_SOCKET_DIR_LENGTH = 80
ISOLATED_AWAY = ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID", "GUAKE_TAB_UUID")


class StepFailed(Exception):
    pass


class Client:
    """A Zellij client running in its own pseudo-terminal."""

    def __init__(self, argv: list[str], env: dict[str, str]):
        self.exit_status: int | None = None
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 140, 0, 0))
        self.readable = True

    def alive(self) -> bool:
        if self.exit_status is not None:
            return False
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self.exit_status = -1
            return False
        if pid == 0:
            return True
        self.exit_status = status
        return False

    def pump(self, seconds: float) -> None:
        """Discard what the client draws, so it never blocks on a full pty."""
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if not self.readable:
                time.sleep(remaining)
                return
            ready, _, _ = select.select([self.fd], [], [], min(remaining, 0.1))
            if ready:
                try:
                    if not os.read(self.fd, 65536):
                        self.readable = False
                except OSError:
                    self.readable = False

    def send(self, data: bytes) -> None:
        os.write(self.fd, data)

    def destroy(self) -> None:
        if self.alive():
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
            self.exit_status = -1
        try:
            os.close(self.fd)
        except OSError:
            pass


class Harness:
    def __init__(self, wasm: Path, scratch: Path, zellij: str, settle: float):
        self.wasm = wasm
        self.zellij = zellij
        self.settle = settle
        self.cache_dir = scratch / "cache"
        self.socket_dir = scratch / "s"
        self.guard_config_dir = scratch / "guard"
        self.control_config_dir = scratch / "control"
        self.shell = scratch / "plain-bash"
        self.clients: list[Client] = []
        self.failures: list[str] = []

    # -- environment -------------------------------------------------------

    def env(self, config_dir: Path) -> dict[str, str]:
        env = {key: value for key, value in os.environ.items() if key not in ISOLATED_AWAY}
        env["XDG_CACHE_HOME"] = str(self.cache_dir)
        env["ZELLIJ_SOCKET_DIR"] = str(self.socket_dir)
        env["ZELLIJ_CONFIG_DIR"] = str(config_dir)
        env["TERM"] = "xterm-256color"
        return env

    def prepare(self) -> None:
        if len(str(self.socket_dir)) > MAX_SOCKET_DIR_LENGTH:
            raise SystemExit(
                f"Socket directory path is {len(str(self.socket_dir))} characters, "
                f"over the limit of {MAX_SOCKET_DIR_LENGTH}: {self.socket_dir}\n"
                "Pass a shorter scratch directory."
            )
        for directory in (self.guard_config_dir, self.control_config_dir, self.socket_dir):
            directory.mkdir(parents=True, exist_ok=True)

        # A shell that reads no personal start-up files, so the outcome does not
        # depend on the account that runs the check (IGNOREEOF, prompts, hooks).
        self.shell.write_text("#!/bin/sh\nexec bash --norc --noprofile\n", encoding="utf-8")
        self.shell.chmod(0o755)

        common = (
            "show_startup_tips false\n"
            "show_release_notes false\n"
            "session_serialization false\n"
            f'default_shell "{self.shell}"\n'
        )
        plugin_url = f"file:{self.wasm}"
        guarded = (
            common
            + "keybinds {\n"
            + '    shared_except "locked" {\n'
            + '        bind "Ctrl d" {\n'
            + f'            MessagePlugin "{plugin_url}" {{\n'
            + '                name "guarded_eof"\n'
            + "            }\n"
            + "        }\n"
            + '        bind "Alt w" { CloseFocus; }\n'
            + "    }\n"
            + "}\n"
            + "load_plugins {\n"
            + f'    "{plugin_url}"\n'
            + "}\n"
        )
        (self.guard_config_dir / "config.kdl").write_text(guarded, encoding="utf-8")
        (self.control_config_dir / "config.kdl").write_text(common, encoding="utf-8")

        # A background plugin cannot show the permission prompt: grant up front,
        # with the same script the installer uses.
        permissions = self.cache_dir / "zellij" / "permissions.kdl"
        if permissions.exists():
            permissions.unlink()
        subprocess.run(
            [sys.executable, str(GRANTER), "--cache", str(permissions), "--plugin-path", str(self.wasm)],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    # -- observation -------------------------------------------------------

    def zellij_run(self, config_dir: Path, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [self.zellij, *arguments],
            env=self.env(config_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def session_lines(self) -> list[str]:
        result = self.zellij_run(self.control_config_dir, "list-sessions", "-n")
        if result.returncode != 0:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def session_active(self, name: str) -> bool:
        return any(
            line.split()[0] == name and "EXITED" not in line for line in self.session_lines()
        )

    def server_pids(self) -> list[int]:
        """Zellij servers listening under the scratch socket directory.

        Zellij names the socket after a hash, not after the session, so servers
        are told apart only by the socket directory. The scenarios run one
        session at a time, which makes that enough.
        """
        prefix = f"{self.socket_dir}/"
        found = []
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                arguments = Path("/proc", entry, "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            texts = [argument.decode("utf-8", "replace") for argument in arguments]
            if "--server" not in texts:
                continue
            if any(text.startswith(prefix) for text in texts):
                found.append(int(entry))
        return sorted(found)

    def server_pid(self, name: str) -> int | None:
        servers = self.server_pids()
        if len(servers) > 1:
            raise StepFailed(f"{name}: expected one isolated server, found {servers}")
        return servers[0] if servers else None

    def shells(self, name: str) -> list[int]:
        """Pids of the shells the session server runs, in start order."""
        server = self.server_pid(name)
        if server is None:
            return []
        found = []
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                stat = Path("/proc", entry, "stat").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            command = stat[stat.index("(") + 1 : stat.rindex(")")]
            parent = int(stat[stat.rindex(")") + 2 :].split()[1])
            if parent == server and command == "bash":
                found.append(int(entry))
        return sorted(found)

    def describe(self, name: str, client: Client) -> str:
        return (
            f"client_alive={client.alive()} shells={self.shells(name)} "
            f"server={'up' if self.server_pid(name) else 'gone'} sessions={self.session_lines()}"
        )

    # -- steps -------------------------------------------------------------

    def pump_all(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for client in self.clients:
                client.pump(0.05)

    def expect(self, label, name, client, condition, timeout=15.0, hold=1.5) -> None:
        """Wait for the condition, then require it to still hold after a pause."""
        deadline = time.monotonic() + timeout
        reached = condition()
        while not reached and time.monotonic() < deadline:
            self.pump_all(0.2)
            reached = condition()
        if reached:
            self.pump_all(hold)
            reached = condition()
        state = self.describe(name, client)
        if reached:
            print(f"ok    {label}: {state}", flush=True)
            return
        print(f"FAIL  {label}: {state}", flush=True)
        raise StepFailed(label)

    def start(self, name: str, config_dir: Path, *arguments: str) -> Client:
        client = Client([self.zellij, *arguments], self.env(config_dir))
        self.clients.append(client)
        return client

    def action(self, name: str, config_dir: Path, *arguments: str) -> None:
        result = self.zellij_run(config_dir, "-s", name, "action", *arguments)
        if result.returncode != 0:
            print(f"FAIL  zellij action {' '.join(arguments)}: {result.stderr.strip()}", flush=True)
            raise StepFailed(f"action {arguments}")

    def start_session(self, label: str, name: str, config_dir: Path) -> tuple[Client, int]:
        client = self.start(name, config_dir, "-s", name)
        self.expect(
            f"{label}: start, client attached with 1 shell",
            name,
            client,
            lambda: client.alive() and len(self.shells(name)) == 1,
            hold=self.settle,  # also the time the background plugin gets to load
        )
        return client, self.shells(name)[0]

    def guarded_eof_with_a_second_terminal(self, label: str, name: str, opener: str) -> int:
        """Shared part of the guarded scenarios; opener is new-pane or new-tab."""
        config = self.guard_config_dir
        client, first_shell = self.start_session(label, name, config)

        self.action(name, config, opener)
        self.expect(
            f"{label}: {opener} gives 2 shells",
            name,
            client,
            lambda: client.alive()
            and len(self.shells(name)) == 2
            and first_shell in self.shells(name),
        )

        client.send(CTRL_D)
        self.expect(
            f"{label}: Ctrl+D with 2 terminal panes closes the focused one, client stays attached",
            name,
            client,
            lambda: client.alive() and self.shells(name) == [first_shell],
        )

        client.send(CTRL_D)
        self.expect(
            f"{label}: Ctrl+D with 1 terminal pane detaches, session and shell survive",
            name,
            client,
            lambda: not client.alive()
            and self.session_active(name)
            and self.shells(name) == [first_shell],
        )
        return first_shell

    def scenario_guarded_panes(self) -> None:
        label, name, config = "guarded/panes", "eg1", self.guard_config_dir
        first_shell = self.guarded_eof_with_a_second_terminal(label, name, "new-pane")

        client = self.start(name, config, "attach", name)
        self.expect(
            f"{label}: re-attach finds the same shell",
            name,
            client,
            lambda: client.alive() and self.shells(name) == [first_shell],
        )

        client.send(ALT_W)
        self.expect(
            f"{label}: Alt+w (CloseFocus) on the last pane ends the session",
            name,
            client,
            lambda: not client.alive()
            and not self.session_active(name)
            and self.server_pid(name) is None,
        )

    def scenario_guarded_tabs(self) -> None:
        self.guarded_eof_with_a_second_terminal("guarded/tabs", "eg2", "new-tab")

    def scenario_binding_added_to_an_open_session(self) -> None:
        """The key is bound while a session is already open, as when the
        configuration is updated under a running Zellij. The plugin was not
        loaded when the session started, so Zellij launches it, in a pane, on
        the first Ctrl+D; it must not stay on the screen."""
        label, name = "late-binding", "el"
        config = self.guard_config_dir.parent / "late"
        config.mkdir(parents=True, exist_ok=True)
        guarded = (self.guard_config_dir / "config.kdl").read_text(encoding="utf-8")
        control = (self.control_config_dir / "config.kdl").read_text(encoding="utf-8")
        (config / "config.kdl").write_text(control, encoding="utf-8")
        client, first_shell = self.start_session(label, name, config)

        (config / "config.kdl").write_text(guarded, encoding="utf-8")
        self.pump_all(self.settle)
        self.action(name, config, "new-pane")
        self.expect(
            f"{label}: new-pane gives 2 shells",
            name,
            client,
            lambda: client.alive() and len(self.shells(name)) == 2,
        )
        both = self.shells(name)

        client.send(CTRL_D)
        self.expect(
            f"{label}: first Ctrl+D launches the plugin and detaches, both shells survive",
            name,
            client,
            lambda: not client.alive() and self.session_active(name) and self.shells(name) == both,
        )

        client = self.start(name, config, "attach", name)

        def plugin_has_no_pane() -> bool:
            layout = self.zellij_run(config, "-s", name, "action", "dump-layout").stdout
            return client.alive() and "plugin location" in layout and self.wasm.name not in layout

        self.expect(
            f"{label}: after re-attach the plugin has no pane in the layout",
            name,
            client,
            plugin_has_no_pane,
        )

        client.send(CTRL_D)
        self.expect(
            f"{label}: next Ctrl+D with 2 terminal panes closes the focused one",
            name,
            client,
            lambda: client.alive() and self.shells(name) == [first_shell],
        )

    def scenario_control(self) -> None:
        label, name = "control", "ec"
        client, _ = self.start_session(label, name, self.control_config_dir)
        client.send(CTRL_D)
        self.expect(
            f"{label}: without the plugin Ctrl+D on the last pane ends the session",
            name,
            client,
            lambda: not client.alive()
            and not self.session_active(name)
            and self.server_pid(name) is None,
        )

    # -- driver ------------------------------------------------------------

    def cleanup(self) -> None:
        for client in self.clients:
            client.destroy()
        self.clients.clear()
        # Only ever under the isolated socket directory: env() always sets it.
        self.zellij_run(self.control_config_dir, "kill-all-sessions", "-y")
        self.zellij_run(self.control_config_dir, "delete-all-sessions", "-y", "-f")
        deadline = time.monotonic() + 10
        while self.server_pids() and time.monotonic() < deadline:
            time.sleep(0.2)

    def run(self) -> int:
        self.prepare()
        self.cleanup()
        scenarios = (
            self.scenario_guarded_panes,
            self.scenario_guarded_tabs,
            self.scenario_binding_added_to_an_open_session,
            self.scenario_control,
        )
        try:
            for scenario in scenarios:
                try:
                    scenario()
                except StepFailed as failure:
                    self.failures.append(str(failure))
                finally:
                    self.cleanup()
        finally:
            self.cleanup()
        leftovers = self.session_lines() + [f"server pid {pid}" for pid in self.server_pids()]
        if leftovers:
            print(f"FAIL  cleanup left sessions behind: {leftovers}", flush=True)
            self.failures.append("cleanup")
        if self.failures:
            print(f"FAILED: {len(self.failures)} scenario(s) did not match", flush=True)
            return 1
        print(f"PASSED: {len(scenarios)} scenarios", flush=True)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("wasm", type=Path, help="path to the built pegasus-eof-guard.wasm")
    parser.add_argument("scratch", type=Path, help="directory for the scratch config, cache and sockets")
    parser.add_argument("--zellij", default="zellij", help="zellij executable (default: from PATH)")
    parser.add_argument(
        "--settle",
        type=float,
        default=5.0,
        help="seconds a new session gets to load the background plugin (default: 5)",
    )
    args = parser.parse_args()

    wasm = Path(os.path.abspath(args.wasm))
    if not wasm.is_file():
        print(f"FAIL  plugin artifact not found: {wasm}", file=sys.stderr)
        return 2
    scratch = Path(os.path.abspath(args.scratch))
    for path in (wasm, scratch):
        if any(character in str(path) for character in '"\\\n'):
            print(f"FAIL  path cannot be written into a KDL string: {path}", file=sys.stderr)
            return 2
    zellij = shutil.which(args.zellij)
    if zellij is None:
        print(f"FAIL  zellij executable not found: {args.zellij}", file=sys.stderr)
        return 2

    scratch.mkdir(parents=True, exist_ok=True)
    return Harness(wasm, scratch, zellij, args.settle).run()


if __name__ == "__main__":
    sys.exit(main())
