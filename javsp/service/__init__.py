"""常驻入口。主进程阻塞等待文件、业务结果、停止信号或最近的计时截止。"""

import errno
import logging
import multiprocessing
import os
import signal
import threading
import time
from contextlib import ExitStack, closing
from multiprocessing.connection import wait
from pathlib import Path

from tqdm import tqdm

from javsp.func import get_scan_dir
from javsp.service.queue import Queue
from javsp.service.watch import Watcher
from javsp.service.worker import work

logger = logging.getLogger(__name__)
IDLE_TIMEOUT = 600


class Worker:
    def __init__(self, cfg, pause_path):
        self.cfg, self.pause_path = cfg, pause_path
        self.process = self.connection = self.idle_until = None
        self.active = {}

    def submit(self, candidates):
        if self.process is None:
            # Linux 调度主进程保持单线程，业务线程和模型只在子进程中启动。
            ctx = multiprocessing.get_context("fork")
            self.connection, child = ctx.Pipe()
            with child:
                process = ctx.Process(target=work, args=(self.cfg, child, self.connection, self.pause_path))
                # 子进程安装自己的停止处理器前，不能沿用主进程的唤醒回调。
                previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
                try:
                    process.start()
                    self.process = process
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, previous)
            logger.info("启动常驻整理业务进程")
        self.active = candidates
        self.idle_until = None
        self.connection.send(candidates)

    def receive(self, queue):
        results, aborted = self.connection.recv()
        active, self.active = self.active, {}
        queue.complete(active, results)
        self.idle_until = time.monotonic() + IDLE_TIMEOUT
        return aborted

    def close(self, queue):
        if self.process is None:
            return
        cancelling = bool(self.active)
        try:
            if cancelling:
                # 只发一次取消，等待执行器完成回滚、在途线程回收和结果上报。
                self.process.terminate()
                self.receive(queue)
            self.connection.send(None)
        except (EOFError, BrokenPipeError, ConnectionResetError):
            pass  # 子进程已退出或在初始化阶段收到了停止信号
        finally:
            self.connection.close()
            self.process.join()
            code = self.process.exitcode
            self.process.close()
            self.process = self.connection = self.idle_until = None
            self.active.clear()
        if code != 0 and not (cancelling and code == 128 + signal.SIGTERM):
            raise OSError(f"整理业务进程意外退出，状态码 {code}")
        logger.info("整理业务进程已退出，模型及业务资源已释放")


def _serve(cfg, root, pause_path, stack):
    if pause_path.exists():
        logger.error("上次文件恢复不完整，请处理恢复材料后移除 %s", pause_path)
        return 1
    queue = Queue(cfg, root, pause_path.with_name(".javsp-service.json"))
    watcher = stack.enter_context(closing(Watcher(cfg)))
    worker = Worker(cfg, pause_path)
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    # 唤醒无限期阻塞的 wait，信号处理器自身不打断状态写入或子进程回收。
    reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    stack.callback(os.close, reader)
    stack.callback(os.close, writer)
    stack.callback(signal.set_wakeup_fd, signal.set_wakeup_fd(writer))
    for sig in (signal.SIGTERM, signal.SIGINT):
        stack.callback(signal.signal, sig, signal.signal(sig, stop))
    stack.callback(worker.close, queue)
    logger.info("常驻监听 %s，兜底扫描间隔 %s 秒", root, cfg.service.scan_interval)
    scan_at = 0
    while not stopping:
        now = time.monotonic()
        due = min((item.due for item in queue.pending.values()), default=float("inf")) if not worker.active else float("inf")
        if now >= min(scan_at, due):
            try:
                queue.scan(watcher)
            except OSError as error:
                if error.errno == errno.ENOSPC:
                    raise
                logger.warning("常驻扫描失败，30 秒后重试: %s", error)
                queue.pending.clear()
                scan_at = time.monotonic() + 30
            else:
                now = time.monotonic()
                scan_at = now + cfg.service.scan_interval if cfg.service.scan_interval else float("inf")
                ready = {key: item for key, item in queue.pending.items() if item.due <= now}
                if ready and not worker.active and not stopping:
                    worker.submit(ready)
            continue
        if worker.idle_until is not None and now >= worker.idle_until:
            worker.close(queue)
            continue
        deadline = min(scan_at, due, worker.idle_until or float("inf"))
        streams = [reader, watcher]
        if worker.connection:
            streams.append(worker.connection)
        timeout = None if deadline == float("inf") else min(deadline - now, 86400)
        events = wait(streams, timeout)
        if reader in events:
            os.read(reader, 4096)
        if worker.connection in events:
            if worker.receive(queue):
                return 1
            scan_at = 0
        if watcher in events and watcher.changed():
            # 合并短时间的大量目录事件，不推迟已有影片的截止时间。
            scan_at = min(scan_at, time.monotonic() + 0.25)
    return 0


def run_service(cfg):
    # 进度展示只在进程内共享，避免 tqdm 创建常驻的多进程资源跟踪器。
    tqdm.set_lock(threading.RLock())
    root = get_scan_dir(cfg.scanner.input_directory)
    if not root:
        return 1
    try:
        import fcntl

        state_dir = Path.cwd() / "config"
        state_dir.mkdir(exist_ok=True)
        pause_path = state_dir / ".javsp-service.paused"
        with (state_dir / ".javsp-service.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.error("当前配置目录已有常驻服务在运行")
                return 1
            with ExitStack() as stack:
                code = _serve(cfg, Path(root).resolve(), pause_path, stack)
            return code or int(pause_path.exists())
    except EOFError:
        logger.error("整理业务进程意外退出，停止常驻服务")
        return 1
    except (OSError, ValueError, KeyError, ImportError) as error:
        logger.error("常驻服务停止: %s", error)
        return 1
