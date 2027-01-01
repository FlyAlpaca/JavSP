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
from javsp.publish.paths import check_output_directory
from javsp.service.queue import Queue
from javsp.service.watch import Watcher
from javsp.service.worker import work

logger = logging.getLogger(__name__)
IDLE_TIMEOUT = 600


class Worker:
    def __init__(self, cfg, pause_path, control=None):
        self.cfg, self.pause_path = cfg, pause_path
        self.control = control
        self.process = self.connection = self.idle_until = None
        self.active = {}

    def submit(self, candidates):
        if self.process is None:
            # Linux 调度主进程保持单线程，业务线程和模型只在子进程中启动。
            ctx = multiprocessing.get_context("fork")
            self.connection, child = ctx.Pipe()
            with child:
                process = ctx.Process(target=work, args=(self.cfg, child, self.connection, self.pause_path, self.control))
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
        if self.control:
            self.control.send("preparing")
        self.connection.send(candidates)

    def receive(self, queue):
        message = self.connection.recv()
        if isinstance(message, dict):
            self.control.connection.send(message)
            return None
        results, aborted = message
        active, self.active = self.active, {}
        queue.complete(active, results)
        self.idle_until = time.monotonic() + IDLE_TIMEOUT
        if self.control and not aborted:
            self.control.send("idle")
        return aborted

    def configure(self, cfg, queue):
        old = self.cfg
        self.cfg = cfg
        if not self.process:
            return
        # 生成参数随请求更新。只有长期持有的资源发生变化时才回收空闲子进程。
        def resources(c):
            return (c.network.proxy_server, c.r18dev.update_interval, c.summarizer.filemove_log,
                    c.translator.model, c.translator.model_dir,
                    c.translator.runtime.model_dump(exclude={"startup_timeout"}))

        if resources(old) != resources(cfg):
            self.close(queue)
        else:
            self.connection.send(cfg)

    def close(self, queue):
        if self.process is None:
            return
        cancelling = bool(self.active)
        try:
            if cancelling:
                # 只发一次取消，等待执行器完成回滚、在途线程回收和结果上报。
                self.process.terminate()
                while self.active:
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


def _serve(cfg, root, pause_path, stack, control=None):
    if pause_path.exists():
        logger.error("上次文件恢复不完整，请处理恢复材料后移除 %s", pause_path)
        return 1
    queue = Queue(cfg, root, pause_path.with_name(".javsp-service.json"))
    watcher = stack.enter_context(closing(Watcher(cfg)))
    worker = Worker(cfg, pause_path, control)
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
    draining = report_scan = False
    pending = None
    if control:
        control.send("idle")
    while not stopping:
        if control and control.connection.poll():
            incoming = control.connection.recv()
            if incoming is None:  # 网页面板请求暂停或本批结束后重启。
                draining = True
            elif incoming == "scan":
                report_scan = True
                scan_at = 0
            else:
                if watcher.limited and not incoming.service.scan_interval:
                    control.send("error", message="部分目录依赖周期扫描，不能关闭定时扫描，请恢复非零间隔")
                    continue
                if incoming.service.scan_interval != cfg.service.scan_interval:
                    cfg = cfg.model_copy(update={"service": incoming.service})
                    watcher.configure(cfg)
                    scan_at = 0
                    control.send("interval", seconds=cfg.service.scan_interval)
                pending = incoming
        if draining or (control and control.paused()):
            if not worker.active:
                break
            # 单独等待在途业务上报，不能进入 close() 的取消路径。
            events = wait([reader, worker.connection])
            if reader in events:
                os.read(reader, 4096)
            if worker.connection in events and worker.receive(queue):
                return 1
            continue
        if pending is not None and not worker.active:
            worker.configure(pending, queue)
            queue.configure(pending)
            watcher.configure(pending)
            cfg, pending = pending, None
            scan_at = 0
            control.send("applied", cfg=cfg)
        now = time.monotonic()
        due = min((item.due for item in queue.pending.values()), default=float("inf")) if not worker.active else float("inf")
        if now >= min(scan_at, due):
            try:
                queue.scan(watcher)
            except OSError as error:
                if error.errno == errno.ENOSPC:
                    raise
                logger.warning("常驻扫描失败，30 秒后重试: %s", error)
                if control:
                    control.send("scanned", error="扫描失败，30 秒后重试，请检查目录和容器日志")
                    report_scan = True  # 重试成功后清除页面上的扫描错误。
                queue.pending.clear()
                scan_at = time.monotonic() + 30
            else:
                if report_scan:
                    control.send("scanned", error="")
                    report_scan = False
                now = time.monotonic()
                scan_at = now + cfg.service.scan_interval if cfg.service.scan_interval else float("inf")
                ready = {key: item for key, item in queue.pending.items() if item.due <= now}
                if control and (control.paused() or control.connection.poll()):
                    continue
                if ready and not worker.active and not stopping:
                    worker.submit(ready)
            continue
        if worker.idle_until is not None and now >= worker.idle_until:
            worker.close(queue)
            continue
        deadline = min(scan_at, due, worker.idle_until or float("inf"))
        streams = [reader, watcher]
        if control:
            streams.append(control.connection)
        if worker.connection:
            streams.append(worker.connection)
        timeout = None if deadline == float("inf") else min(deadline - now, 86400)
        events = wait(streams, timeout)
        if reader in events:
            os.read(reader, 4096)
        if worker.connection in events:
            result = worker.receive(queue)
            if result:
                return 1
            if result is not None:
                scan_at = 0
        if watcher in events and watcher.changed():
            # 合并短时间的大量目录事件，不推迟已有影片的截止时间。
            scan_at = min(scan_at, time.monotonic() + 0.25)
    return 0


def run_service(cfg, control=None):
    # 进度展示只在进程内共享，避免 tqdm 创建常驻的多进程资源跟踪器。
    tqdm.set_lock(threading.RLock())
    root = get_scan_dir(cfg.scanner.input_directory)
    if not root:
        return 1
    try:
        check_output_directory(cfg)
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
                code = _serve(cfg, Path(root).resolve(), pause_path, stack, control)
            return code or int(pause_path.exists())
    except EOFError:
        logger.error("整理业务进程意外退出，停止常驻服务")
        return 1
    except (OSError, ValueError, KeyError, ImportError) as error:
        logger.error("常驻服务停止: %s", error)
        return 1
