"""SSH -L 的轻量 POSIX supervisor；仅标准库，不写 SSH config、不关闭 host key 校验。"""

from __future__ import annotations

import logging
import os
import re
import signal
import stat
import subprocess
import time

from relay_runtime import RetryBackoff

logger = logging.getLogger("orca-relay.tunnel")
HOST_RE = re.compile(r"^[A-Za-z0-9_.@:%+\[\]-]+$")


def _host(value, name):
    if not isinstance(value, str) or value.startswith("-") or not HOST_RE.fullmatch(value):
        raise ValueError(f"{name} 必须是无空白的 SSH host/alias，不能以 '-' 开头")
    return value


def _port(value, name):
    if isinstance(value, bool) or not 1 <= int(value) <= 65535:
        raise ValueError(f"{name} 必须在 1..65535")
    return int(value)


def build_ssh_argv(args):
    ssh = args.ssh_command
    if not isinstance(ssh, str) or not ssh or ssh.startswith("-") or "\x00" in ssh:
        raise ValueError("--ssh-command 必须是可执行文件路径或名称（不是 shell 命令串）")
    host = _host(args.ssh_host, "--ssh-host")
    bind = args.local_host
    if bind not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("本地 forward 只允许绑定 loopback")
    remote = _host(args.remote_host, "--remote-host")
    local_port = _port(args.local_port, "--local-port")
    remote_port = _port(args.remote_port, "--remote-port")
    ssh_port = _port(args.ssh_port, "--ssh-port")
    bind = f"[{bind}]" if ":" in bind else bind
    remote = f"[{remote}]" if ":" in remote and not remote.startswith("[") else remote
    argv = [
        ssh, "-N", "-T", "-o", "BatchMode=yes",
        "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
        "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=15",
        "-p", str(ssh_port), "-L", f"{bind}:{local_port}:{remote}:{remote_port}",
    ]
    if args.jump_host:
        # -J 允许显式逗号分隔的跳板链；每一项独立验证，不经过 shell。
        argv += ["-J", ",".join(_host(p, "--jump-host") for p in args.jump_host.split(","))]
    if args.identity_file:
        argv += ["-i", os.path.abspath(os.path.expanduser(args.identity_file))]
    argv.append(host)
    return argv


def open_tunnel_log(path):
    path = os.path.abspath(os.path.expanduser(path))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(fd)
        raise ValueError(f"SSH log 不是当前用户的普通文件: {path}")
    os.fchmod(fd, 0o600)
    # 使用已安全打开的 FD，保留真实路径为 handle.name；不再次跟随/打开目标。
    return open(path, "a", encoding="utf-8", opener=lambda _path, _flags: fd)


def stop_child(child):
    """child 是 Popen 创建且尚未回收的独立 session，PID 不会在此窗口被重用。"""
    if child.poll() is None:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait(timeout=2.0)
    else:
        child.wait()


class TunnelSupervisor:
    def __init__(self, argv, stop_event, lease, log_handle, *, stable_after=60.0,
                 popen=subprocess.Popen, clock=time.monotonic, wait=None, reap=stop_child):
        self.argv = list(argv)
        self.stop_event = stop_event
        self.lease = lease
        self.log_handle = log_handle
        self.stable_after = float(stable_after)
        self.popen = popen
        self.clock = clock
        self.wait = wait or (lambda event, seconds: event.wait(seconds))
        self.reap = reap
        self.retry = RetryBackoff(clock=clock)
        self.child = None

    def _log_tail(self, offset):
        try:
            with open(self.log_handle.name, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(offset, size - 1000))
                return handle.read(1000).decode("utf-8", "replace").strip()
        except (OSError, TypeError):
            return "（详见 SSH log）"

    def run(self):
        try:
            while not self.stop_event.is_set():
                if self.retry.remaining() > 0:
                    self.wait(self.stop_event, self.retry.remaining())
                    continue
                self.log_handle.flush()
                offset = os.path.getsize(self.log_handle.name)
                try:
                    self.child = self.popen(self.argv, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=self.log_handle,
                                            start_new_session=True)
                except OSError as exc:
                    self.lease.update(phase="failed", child_pid=None, error=f"{type(exc).__name__}: {exc}")
                    raise RuntimeError(f"无法启动 SSH executable: {exc}") from exc
                started = self.clock()
                stabilized = False
                self.lease.update(phase="running", child_pid=self.child.pid,
                                  retry_failures=self.retry.failures, log=self.log_handle.name)
                (logger.info if self.retry.failures == 0 else logger.debug)(
                    "SSH child started: supervisor_pid=%s child_pid=%s log=%s",
                    os.getpid(), self.child.pid, self.log_handle.name,
                )
                while not self.stop_event.is_set():
                    code = self.child.poll()
                    if code is not None:
                        self.child.wait()
                        delay, should_log = self.retry.fail()
                        detail = self._log_tail(offset)
                        self.lease.update(phase="backoff", child_pid=None, exit_code=code,
                                          retry_in_seconds=delay, retry_failures=self.retry.failures,
                                          error=detail)
                        if should_log:
                            logger.warning("SSH child exited: code=%s; %.1fs 后重拉（第 %s 次）; %s",
                                           code, delay, self.retry.failures, detail or "SSH 未输出原因，请查看配置/端口/认证")
                        self.child = None
                        break
                    if not stabilized and self.clock() - started >= self.stable_after:
                        failures = self.retry.reset()
                        stabilized = True
                        self.lease.update(phase="running", child_pid=self.child.pid, retry_failures=0)
                        if failures:
                            logger.info("SSH child 已连续运行 %.1fs，重置重拉退避（非 hub 健康/消息交付确认）", self.stable_after)
                    self.wait(self.stop_event, 0.1)
            return 0
        finally:
            if self.child is not None:
                self.reap(self.child)
                self.child = None
            self.lease.update(phase="stopped", child_pid=None)
