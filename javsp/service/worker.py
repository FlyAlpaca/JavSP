"""业务子进程。数据源跨批次复用，首次日文翻译时启动模型，退出前统一回收。"""

import logging
import signal
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from javsp.cli import ProgressDisplay, print_summary, summarize_batch
from javsp.concurrency import BatchCancelled
from javsp.config import Cfg
from javsp.datatype import setup_filemove_log
from javsp.logging_config import configure_logging
from javsp.publish.transaction import _stamp
from javsp.service.queue import SourceChanged
from javsp.workflow.control import record_unsafe
from javsp.workflow.models import Stage

logger = logging.getLogger(__name__)


class LazyTranslator:
    def __init__(self, cfg, stack):
        self.cfg, self.stack = cfg, stack
        self.lock = threading.Lock()
        self.model = None
        self.failed = False

    def translate(self, text, field):
        from javsp.translate import LocalTranslator, TranslateError

        with self.lock:
            if self.failed:
                raise BatchCancelled("本地翻译模型未就绪")
            if self.model is None:
                translator = LocalTranslator(self.cfg.translator, proxy=self.cfg.network.proxy_server)
                try:
                    self.model = self.stack.enter_context(translator)
                except TranslateError as error:
                    self.failed = True
                    logger.error("本地翻译启动失败: %s", error)
                    raise BatchCancelled("本地翻译模型未就绪") from error
        return self.model.translate(text, field)


def run_selected(runtime, candidates, pause_path, control=None):
    from javsp.workflow.pipeline import Pipeline

    cfg, root = runtime.cfg, runtime.root
    selected, results, parents = {}, [], {}
    for key, candidate in candidates.items():
        try:
            if not Path(key).is_relative_to(root):
                raise SourceChanged(key)
            candidate.verify(cfg)
            parent = Path(key).parent
            stamp = _stamp(parent)
            if stamp is None:
                raise SourceChanged(str(parent))
            parents[parent] = stamp[:3]
        except (SourceChanged, FileNotFoundError, NotADirectoryError):
            results.append((key, "changed", {}))
        else:
            selected[key] = candidate
    if not selected:
        return results, False

    def verify(plan):
        candidate = selected[plan.movie.files[0]]
        try:
            candidate.verify(cfg)
        except (FileNotFoundError, NotADirectoryError) as error:
            raise SourceChanged(error.filename) from error
        for op in plan.operations:
            if not op.skip and op.source not in candidate.stamps:
                raise SourceChanged(op.source)

    movies = [candidate.movie for candidate in selected.values()]
    keys = {id(candidate.movie): key for key, candidate in selected.items()}
    with ProgressDisplay(control) as progress:
        pause = control.paused if control else None
        batch = Pipeline(cfg, progress.on_event, runtime=runtime, pause_requested=pause).run_selected(
            root, movies, progress.review, progress.on_result, before_commit=verify
        )
    if any(job.error and not job.error.recovered for job in batch.jobs) or (batch.error and not batch.error.recovered):
        record_unsafe(pause_path, control)
        logger.error("恢复不完整，暂停常驻整理。请核对恢复材料，处理后移除 %s", pause_path)
    print_summary(summarize_batch(batch, cfg.summarizer.filemove_log)[1])
    emptied = set()
    for job in batch.jobs:
        key = keys[id(job.movie)]
        targets = {}
        if job.success:
            status = "success"
            for source, target in job.output.moved_files:
                if source == key and not cfg.summarizer.path.hard_link:
                    emptied.add(Path(key).parent)
                if Path(source).suffix.lower() in cfg.scanner.filename_extensions:
                    targets[target] = list(job.output.moved_stamps[target][:5])
        elif job.cancelled or isinstance(job.error.cause, SourceChanged):
            status = "changed"
        elif job.error.stage == Stage.CRAWL and "本地数据库未找到匹配" in str(job.error.cause):
            status = "missing"
        else:
            status = "failed"
        results.append((key, status, targets))
    if not batch.aborted and not batch.pending and not (control and control.paused()):
        for parent in emptied:
            try:
                stamp = _stamp(parent)
                if parent != root and stamp and stamp[:3] == parents[parent] and parent.resolve() == parent:
                    parent.rmdir()  # 仅允许删除本批成功移动后留下的空目录
            except OSError as error:
                logger.debug("保留非空或无法清理的源目录 %s: %s", parent, error)
    return results, batch.aborted


def work(cfg, connection, parent, pause_path, control=None):
    parent.close()  # fork 继承的对端必须关闭，否则父进程失联时收不到 EOF。
    signal.set_wakeup_fd(-1)
    stopping = False
    can_cancel = True

    def stop(signum, _frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            if can_cancel:
                raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, stop)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    if control:
        # 进度和结果经调度进程顺序转发，避免并发写同一管道。
        control.connection.close()
        control.connection = connection
    configure_logging(cfg.other.debug, live=control.debug if control else None)
    from javsp.startup import StartupError, prepare_startup

    with connection, ExitStack() as stack:
        translator = LazyTranslator(cfg, stack)
        runtime = None
        refresh = 0
        while not stopping:
            try:
                candidates = connection.recv()
            except EOFError:
                return
            if candidates is None:
                return
            if isinstance(candidates, Cfg):
                # 只在两批之间切换配置。需重新准备数据源、模型和日志的修改由调度器回收进程。
                cfg = candidates
                translator.cfg = cfg
                if runtime:
                    runtime.cfg = cfg
                if translator.model:
                    translator.model.cfg = cfg.translator
                continue
            if runtime is None or time.monotonic() >= refresh:
                try:
                    runtime = prepare_startup(cfg)
                except StartupError as error:
                    logger.error("常驻整理资源准备失败: %s", error)
                    if control:
                        control.send("error", message="数据源准备失败，请检查数据库、网络及容器日志")
                    connection.send(([], True))
                    return
                runtime.translator = translator
                setup_filemove_log(cfg, log_dir=runtime.root)
                refresh = time.monotonic() + 86400
            results, aborted = run_selected(runtime, candidates, pause_path, control)
            # 发送帧期间只标记退出，避免信号截断消息并丢失已提交的结果。
            can_cancel = False
            connection.send((results, aborted))
            can_cancel = True
            if aborted:
                return
