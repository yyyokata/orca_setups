"""Relay 的可中断退避与本机进程租约（Python 3.9+ / POSIX 标准库）。

租约以 flock 为存活依据，stop 使用带实例身份的文件请求，不向 PID 发信号。
因此 stale PID 或 PID 重用不会让 stop 误杀无关进程；只有 supervisor 回收自身 child。
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import stat
import tempfile
import threading
import time
import uuid


class RetryBackoff:
    """记录下一次尝试时间；调用者决定等待方式，不能阻塞其本地消息采集。"""

    def __init__(self, *, clock=time.monotonic, initial=1.0, maximum=30.0, log_interval=10.0):
        self.clock = clock
        self.initial = float(initial)
        self.maximum = float(maximum)
        self.log_interval = float(log_interval)
        self.reset()

    def reset(self):
        failures = getattr(self, "failures", 0)
        self.failures = 0
        self.next_delay = self.initial
        self.retry_at = 0.0
        self.last_log_at = None
        return failures

    def fail(self):
        now = self.clock()
        delay = self.next_delay
        self.failures += 1
        self.retry_at = now + delay
        self.next_delay = min(delay * 2.0, self.maximum)
        should_log = self.last_log_at is None or now - self.last_log_at >= self.log_interval
        if should_log:
            self.last_log_at = now
        return delay, should_log

    def remaining(self):
        return max(0.0, self.retry_at - self.clock()) if self.failures else 0.0


def _read_record(path):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"进程记录不是当前用户的普通文件: {path}")
        data = json.load(handle)
    if not isinstance(data, dict):
        raise RuntimeError(f"进程记录不是 JSON 对象: {path}")
    return data


def _write_record(path, data):
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    if os.path.lexists(path):
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"拒绝替换非当前用户普通文件: {path}")
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".relay-process-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class ProcessLease:
    """一个 pid-file 对应一个活跃 supervisor；记录 PID 只用于展示，不用于 kill。"""

    def __init__(self, path, stop_event, *, kind, log=None):
        self.path = os.path.abspath(os.path.expanduser(path))
        self.lock_path = self.path + ".lock"
        self.stop_path = self.path + ".stop"
        self.stop_event = stop_event
        self.kind = kind
        self.log = log or logging.getLogger("orca-relay.process")
        self.instance_id = str(uuid.uuid4())
        self._fd = None
        self._watcher = None
        self._record_lock = threading.Lock()
        self._last_fields = None
        self.record = {
            "version": 1,
            "kind": kind,
            "instance_id": self.instance_id,
            "supervisor_pid": os.getpid(),
            "child_pid": None,
            "started_at": time.time(),
            "phase": "starting",
        }

    @staticmethod
    def _open_lock(path, create=False):
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        if create:
            flags |= os.O_CREAT
        fd = os.open(path, flags, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            os.close(fd)
            raise RuntimeError(f"进程锁不是当前用户的普通文件: {path}")
        return fd

    @classmethod
    def status(cls, path):
        path = os.path.abspath(os.path.expanduser(path))
        data = _read_record(path)
        try:
            fd = cls._open_lock(path + ".lock")
        except FileNotFoundError:
            active = False
        else:
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    active = True
                else:
                    active = False
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        result = dict(data or {})
        result["state"] = "running" if active else ("stale" if data else "stopped")
        result["pid_file"] = path
        return result

    @classmethod
    def request_stop(cls, path, *, timeout=5.0):
        state = cls.status(path)
        if state["state"] != "running":
            return state
        instance = state.get("instance_id")
        if not isinstance(instance, str) or not instance:
            raise RuntimeError("活跃进程尚未写完实例记录，请稍后重试 stop（未向任何 PID 发信号）")
        path = os.path.abspath(os.path.expanduser(path))
        # 短暂持有同一数据文件的锁，stop 退出即释放；两个并发 stop 不覆盖彼此请求。
        request_fd = cls._open_lock(path + ".request.lock", create=True)
        try:
            fcntl.flock(request_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(request_fd)
            raise RuntimeError("已有 stop 请求正在等待该实例退出") from None
        try:
            _write_record(path + ".stop", {"instance_id": instance})
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                current = cls.status(path)
                if current.get("instance_id") not in (None, instance):
                    raise RuntimeError("进程已换为新实例，旧实例 stop 请求不会停止新实例")
                if current["state"] != "running":
                    return current
                threading.Event().wait(0.05)
            raise RuntimeError(f"停止请求已提交，但 supervisor 尚未退出: {path}")
        finally:
            try:
                request = _read_record(path + ".stop")
                if request and request.get("instance_id") == instance:
                    try:
                        os.unlink(path + ".stop")
                    except FileNotFoundError:
                        pass
            finally:
                fcntl.flock(request_fd, fcntl.LOCK_UN)
                os.close(request_fd)

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._fd = self._open_lock(self.lock_path, create=True)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._fd)
            self._fd = None
            raise RuntimeError(f"已有 supervisor 占用进程租约，拒绝重复启动: {self.path}") from None
        try:
            # 先看旧记录；损坏/外部软链不被静默覆盖。
            previous = _read_record(self.path)
            if previous:
                self.log.warning("替换已释放锁的 stale PID 记录: %s", self.path)
            self.update()
            self._watcher = threading.Thread(target=self._watch_stop, name=f"relay-stop-{self.kind}", daemon=True)
            self._watcher.start()
            return self
        except BaseException:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None
            raise

    def update(self, **fields):
        with self._record_lock:
            signature = json.dumps(fields, sort_keys=True)
            if self._last_fields == signature:
                return
            self.record.update(fields)
            self.record["updated_at"] = time.time()
            _write_record(self.path, self.record)
            self._last_fields = signature

    def _watch_stop(self):
        warned = False
        while not self.stop_event.wait(0.1):
            try:
                request = _read_record(self.stop_path)
                if request and request.get("instance_id") == self.instance_id:
                    self.stop_event.set()
                    return
            except (OSError, ValueError, RuntimeError) as exc:
                if not warned:
                    self.log.warning("无法读取停止请求（不会 kill PID）: %s", exc)
                    warned = True

    def __exit__(self, exc_type, exc, tb):
        self.stop_event.set()
        if self._watcher is not None:
            self._watcher.join(timeout=1.0)
        try:
            for path in (self.path, self.stop_path):
                data = _read_record(path)
                if data and data.get("instance_id") == self.instance_id:
                    try:
                        os.unlink(path)
                    except FileNotFoundError:
                        pass
        finally:
            if self._fd is not None:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                os.close(self._fd)
                self._fd = None


def install_stop_signals(stop_event):
    """只在主线程安装，调用方退出时恢复原 handler。"""
    previous = {}
    import signal
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[signum] = signal.signal(signum, lambda _signum, _frame: stop_event.set())
        except ValueError:
            pass
    return previous


def restore_signals(previous):
    import signal
    for signum, handler in previous.items():
        signal.signal(signum, handler)
