"""独立整理进程。普通批次暂停只在内存中保存未派发来源及已占用的目标。"""

import logging
import signal
from dataclasses import dataclass
from pathlib import Path

from javsp.cli import ProgressDisplay, print_summary, summarize_batch
from javsp.datatype import setup_filemove_log
from javsp.logging_config import configure_logging
from javsp.publish.transaction import _key
from javsp.scan.file import SUB_EXTENSIONS
from javsp.service import run_service
from javsp.service.queue import Candidate, SourceChanged, signature
from javsp.startup import StartupError, startup_context
from javsp.translate import TranslateError
from javsp.workflow.control import record_unsafe
from javsp.workflow.pipeline import Pipeline

logger = logging.getLogger(__name__)
SAFETY_MARKER = Path("config/.javsp-service.paused")


@dataclass
class Continuation:
    pending: dict[str, Candidate]
    reserved: set[str]
    failed: bool


def _snapshot_sources(movies, cfg):
    candidates, subtitle_dirs = {}, {}
    for movie in movies:
        key = movie.files[0]
        parent = Path(key).parent
        try:
            if cfg.summarizer.match_subtitles and parent not in subtitle_dirs:
                subtitle_dirs[parent] = any(path.suffix.lower() in SUB_EXTENSIONS for path in parent.iterdir())
            stamps = signature(movie, cfg, subtitles=subtitle_dirs.get(parent, False))
        except (OSError, SourceChanged):
            # 正常批次仍由现有执行器报告来源错误。不能用暂停后的新文件补建快照。
            stamps = {}
        candidates[key] = Candidate(movie, stamps, 0)
    return candidates


def _remaining(batch, sources, previous):
    targets = set(previous.reserved) if previous else set()
    for job in batch.jobs:
        if job.success:
            targets.update(_key(path) for path in job.output.artifacts)
            targets.update(_key(target) for _, target in job.output.moved_files)
    pending = {movie.files[0]: sources[movie.files[0]] for movie in batch.pending}
    return Continuation(pending, targets, bool(batch.exit_code or (previous and previous.failed)))


def run_batch(runtime, control, previous=None):
    cfg, root = runtime.cfg, runtime.root
    setup_filemove_log(cfg, log_dir=root)
    with ProgressDisplay(control) as progress:
        pipeline = Pipeline(cfg, progress.on_event, runtime=runtime, pause_requested=control.paused)
        if previous is None:
            sources = {}

            def review(movies, root):
                sources.update(_snapshot_sources(movies, cfg))
                progress.review(movies, root)

            batch = pipeline.run(root, review, progress.on_result)
        else:
            # 继续只处理同一批的剩余来源，绝不重新扫描、重复处理硬链接或清理整个目录。
            sources = previous.pending
            for item in sources.values():
                item.verify(cfg)

            def verify(plan):
                candidate = sources[plan.movie.files[0]]
                candidate.verify(cfg)
                for op in plan.operations:
                    if not op.skip and op.source not in candidate.stamps:
                        raise SourceChanged(op.source)

            movies = [item.movie for item in sources.values()]
            batch = pipeline.run_selected(root, movies, progress.review, progress.on_result,
                                          before_commit=verify, reserved=previous.reserved)
    if (batch.error and not batch.error.recovered) or any(job.error and not job.error.recovered for job in batch.jobs):
        record_unsafe(SAFETY_MARKER, control)
    print_summary(summarize_batch(batch, cfg.summarizer.filemove_log)[1])
    if batch.aborted:
        control.send("error", message="本批整理中止，请检查日志和未处理影片")
    elif batch.paused and batch.pending:
        control.send("remaining", continuation=_remaining(batch, sources, previous))
    control.send("summary", warnings=len(batch.warnings), pending=len(batch.pending))
    return int(batch.exit_code or (previous and previous.failed) or 0)


def _batch(cfg, control, previous):
    import fcntl

    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    # 与常驻实例共用互斥锁，不能同时整理同一配置目录。
    with Path("config/.javsp-service.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            control.send("error", message="另一整理实例正在使用该配置目录")
            return 1
        if SAFETY_MARKER.exists():
            control.send("unsafe")
            return 1
        if control.paused():
            return 0
        control.send("preparing")
        with startup_context(cfg) as runtime:
            if control.paused():
                return 0
            return run_batch(runtime, control, previous)


def session(cfg, control, previous):
    """由 spawn 启动，常驻调度器仍在无 Web 线程的独立进程中 fork。"""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    configure_logging(cfg.other.debug, live=control.debug)
    code = 1
    with control.connection:
        try:
            if cfg.service.mode == "service":
                code = run_service(cfg, control)
            else:
                code = _batch(cfg, control, previous)
        except (StartupError, TranslateError, OSError, SourceChanged) as error:
            if isinstance(error, SourceChanged) or (previous and isinstance(error, FileNotFoundError)):
                message = "暂停期间来源、字幕或分片已变化，请重新扫描"
            elif isinstance(error, TranslateError):
                message = "翻译模型准备失败，请检查模型目录、下载和运行参数"
            elif isinstance(error, StartupError):
                message = "启动检查失败，请检查扫描目录、数据库、演员映射和网络"
            else:
                message = "无法访问文件，请检查挂载、权限及可用空间"
            logger.error("%s（%s）", message, type(error).__name__)
            control.send("error", message=message)
        except Exception as error:
            logger.error("整理进程异常终止（%s）", type(error).__name__)
            control.send("error", message="整理进程异常终止，请核对容器日志")
        control.send("finished", code=code)
    raise SystemExit(code)
