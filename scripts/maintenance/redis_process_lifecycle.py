#!/usr/bin/env python3
"""Fail-closed lifecycle control for a service-owned Redis process."""

from __future__ import annotations

import argparse
import ipaddress
import os
import pwd
import re
import select
import signal
import socket
import stat
import struct
import sys
from pathlib import Path


NOT_READY = 75
OWNERSHIP_FAILURE = 78
LISTENING = "0A"
SOCKET_RE = re.compile(r"^socket:\[(\d+)\]$")


def fail(message: str, code: int = OWNERSHIP_FAILURE) -> None:
    print(f"redis-process-lifecycle: {message}", file=sys.stderr)
    raise SystemExit(code)


def parse_stat_start_ticks(raw: str) -> int:
    close = raw.rfind(")")
    if close < 0:
        fail("process start identity is malformed")
    fields = raw[close + 1 :].split()
    if len(fields) <= 19:
        fail("process start identity is incomplete")
    try:
        return int(fields[19])
    except ValueError:
        fail("process start identity is malformed")
    raise AssertionError("unreachable")


def read_snapshot(pid: int, proc_root: Path, expected_uid: int, executable: Path):
    proc_dir = proc_root / str(pid)
    try:
        status = (proc_dir / "status").read_text(encoding="utf-8")
        uid_line = next(line for line in status.splitlines() if line.startswith("Uid:"))
        uid = int(uid_line.split()[1])
        raw_argv = (proc_dir / "cmdline").read_bytes()
        argv = tuple(os.fsdecode(item) for item in raw_argv.split(b"\0") if item)
        actual_executable = Path(os.readlink(proc_dir / "exe")).resolve(strict=True)
        cwd = Path(os.readlink(proc_dir / "cwd")).resolve(strict=True)
        start_ticks = parse_stat_start_ticks((proc_dir / "stat").read_text())
    except (FileNotFoundError, OSError, StopIteration, ValueError):
        return None
    if uid != expected_uid or actual_executable != executable:
        return None
    argv0 = argv[0].split(" ", 1)[0] if argv else ""
    if not argv or not (
        Path(argv0).name == "redis-server"
        or any(Path(argument).name == "redis-server" for argument in argv)
    ):
        return None
    return {
        "pid": pid,
        "start_ticks": start_ticks,
        "argv": argv,
        "cwd": cwd,
    }


def candidate_processes(
    proc_root: Path, expected_uid: int, executable: Path
) -> dict[int, dict]:
    candidates = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError as exc:
        fail(f"cannot inspect process table: {exc}")
    for entry in entries:
        if entry.name.isdigit():
            snapshot = read_snapshot(
                int(entry.name), proc_root, expected_uid, executable
            )
            if snapshot is not None:
                candidates[snapshot["pid"]] = snapshot
    return candidates


def decode_ipv4(raw: str) -> str:
    return socket.inet_ntoa(struct.pack("<I", int(raw, 16)))


def listeners(proc_root: Path, port: int) -> dict[str, int]:
    path = proc_root / "net" / "tcp"
    try:
        lines = path.read_text(encoding="ascii").splitlines()[1:]
    except OSError as exc:
        fail(f"cannot inspect Redis socket table: {exc}")
    result = {}
    for line in lines:
        fields = line.split()
        if len(fields) <= 9 or fields[3] != LISTENING:
            continue
        host_hex, port_hex = fields[1].rsplit(":", 1)
        if int(port_hex, 16) != port:
            continue
        try:
            result[decode_ipv4(host_hex)] = int(fields[9])
        except (ValueError, OSError):
            fail("Redis socket table is malformed")
    return result


def socket_inodes(proc_root: Path, pid: int) -> set[int]:
    result = set()
    try:
        descriptors = (proc_root / str(pid) / "fd").iterdir()
        for descriptor in descriptors:
            try:
                match = SOCKET_RE.match(os.readlink(descriptor))
            except OSError:
                continue
            if match:
                result.add(int(match.group(1)))
    except OSError:
        return result
    return result


def owned_listeners(
    proc_root: Path, candidates: dict[int, dict], port: int
) -> tuple[dict[str, int], dict[int, set[int]]]:
    bound = listeners(proc_root, port)
    owners = {inode: set() for inode in bound.values()}
    for pid in candidates:
        for inode in socket_inodes(proc_root, pid):
            if inode in owners:
                owners[inode].add(pid)
    return bound, owners


def read_settings(
    config: Path | None, bind: list[str], port: int | None
) -> tuple[set[str], int]:
    configured_binds = list(bind)
    configured_port = port or 6379
    if config is not None:
        try:
            lines = config.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            fail(f"Redis configuration cannot be read: {exc}")
        configured_binds = []
        configured_port = 6379
        for raw in lines:
            fields = raw.split("#", 1)[0].split()
            if not fields:
                continue
            directive = fields[0].lower()
            if directive == "bind":
                configured_binds.extend(value.lstrip("-") for value in fields[1:])
            elif directive == "port" and len(fields) == 2:
                try:
                    configured_port = int(fields[1])
                except ValueError:
                    fail("Redis port configuration is invalid")
    addresses = set()
    for value in configured_binds:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            continue
        if address.version == 4:
            addresses.add(str(address))
    if not addresses:
        fail("no authoritative IPv4 Redis bind address is configured")
    if not 1 <= configured_port <= 65535:
        fail("Redis port is invalid")
    return addresses, configured_port


def discover(
    proc_root: Path, expected_uid: int, executable: Path, port: int
) -> tuple[dict[int, dict], dict[str, int], dict[int, set[int]]]:
    candidates = candidate_processes(proc_root, expected_uid, executable)
    bound, owners = owned_listeners(proc_root, candidates, port)
    return candidates, bound, owners


def verify(
    proc_root: Path,
    expected_uid: int,
    executable: Path,
    expected_addresses: set[str],
    port: int,
) -> None:
    candidates, bound, owners = discover(proc_root, expected_uid, executable, port)
    if not candidates:
        fail("Redis process is not observable", NOT_READY)
    if len(candidates) != 1:
        fail("Redis process ownership is ambiguous", OWNERSHIP_FAILURE)
    pid = next(iter(candidates))
    if not bound:
        fail("Redis process has no listening IPv4 socket", NOT_READY)
    actual_addresses = set(bound)
    unexpected = actual_addresses - expected_addresses
    if unexpected:
        fail("Redis listens on an unexpected IPv4 endpoint", OWNERSHIP_FAILURE)
    if expected_addresses - actual_addresses:
        fail("Redis has not claimed every configured IPv4 endpoint", NOT_READY)
    for inode in bound.values():
        if owners.get(inode) != {pid}:
            fail("Redis listening socket ownership is ambiguous", OWNERSHIP_FAILURE)
    print(
        "REDIS_LIFECYCLE_READY "
        f"pid={pid} endpoints={','.join(sorted(actual_addresses))}"
    )


def remove_pidfile(pidfile: Path) -> None:
    try:
        info = pidfile.lstat()
    except FileNotFoundError:
        return
    if pidfile.is_symlink() or not stat.S_ISREG(info.st_mode):
        fail("Redis service PID file is not a regular file")
    pidfile.unlink()


def terminate_verified(
    snapshot: dict,
    proc_root: Path,
    expected_uid: int,
    executable: Path,
    port: int,
) -> None:
    pid = snapshot["pid"]
    try:
        pidfd = os.pidfd_open(pid, 0)
    except (AttributeError, OSError) as exc:
        fail(f"safe Redis pidfd termination is unavailable: {exc}")
    try:
        current = read_snapshot(pid, proc_root, expected_uid, executable)
        if current is None or current["start_ticks"] != snapshot["start_ticks"]:
            fail("Redis process identity changed before signal delivery")
        signal.pidfd_send_signal(pidfd, signal.SIGTERM, None, 0)
        poller = select.poll()
        poller.register(pidfd, select.POLLIN)
        if not poller.poll(10000):
            fail("Redis process did not terminate after verified SIGTERM")
    except (AttributeError, OSError) as exc:
        fail(f"safe Redis termination failed: {exc}")
    finally:
        os.close(pidfd)

    candidates, bound, _ = discover(proc_root, expected_uid, executable, port)
    if candidates or bound:
        fail("Redis process or listening socket survived verified stop")


def stop(
    proc_root: Path,
    expected_uid: int,
    executable: Path,
    expected_addresses: set[str],
    port: int,
    pidfile: Path,
) -> None:
    candidates, bound, owners = discover(proc_root, expected_uid, executable, port)
    if len(candidates) > 1:
        fail("Redis process ownership is ambiguous")
    if bound:
        if len(candidates) != 1:
            fail("Redis port is occupied by an unowned process")
        pid = next(iter(candidates))
        actual_addresses = set(bound)
        if actual_addresses - expected_addresses:
            fail("Redis listener is outside the configured service endpoints")
        if any(owners.get(inode) != {pid} for inode in bound.values()):
            fail("Redis listening socket ownership is ambiguous")
        terminate_verified(candidates[pid], proc_root, expected_uid, executable, port)
    elif candidates:
        fail("Redis process exists without an authoritative listening socket")
    remove_pidfile(pidfile)
    print("REDIS_LIFECYCLE_STOPPED verified=1")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("stop", "verify"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--bind", action="append", default=[])
    parser.add_argument("--port", type=int)
    parser.add_argument("--pidfile", type=Path, required=True)
    parser.add_argument("--redis-user", default="redis")
    parser.add_argument("--expected-uid", type=int)
    parser.add_argument(
        "--executable", type=Path, default=Path("/usr/bin/redis-server")
    )
    parser.add_argument("--proc-root", type=Path, default=Path("/proc"))
    args = parser.parse_args()
    if args.config is not None and args.bind:
        parser.error("--config and --bind cannot be combined")
    if args.config is None and (not args.bind or args.port is None):
        parser.error("stop/verify requires --config or --bind with --port")
    expected_uid = args.expected_uid
    if expected_uid is None:
        try:
            expected_uid = pwd.getpwnam(args.redis_user).pw_uid
        except KeyError:
            fail("Redis service user is unavailable")
    executable = args.executable.resolve(strict=True)
    expected_addresses, port = read_settings(args.config, args.bind, args.port)
    if args.action == "verify":
        verify(args.proc_root, expected_uid, executable, expected_addresses, port)
    else:
        stop(
            args.proc_root,
            expected_uid,
            executable,
            expected_addresses,
            port,
            args.pidfile,
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(1)
