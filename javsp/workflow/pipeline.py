"""逐部影片流水线：统一编排、阶段事件、任务错误和批次结果。"""

import logging
from copy import copy
from dataclasses import dataclass, replace

from javsp.concurrency import BatchCancelled, BatchResources
from javsp.crawl.dispatcher import CrawlerExecutor
from javsp.datatype import Movie
from javsp.metadata.summarizer import MetadataMerger
from javsp.publish.output import OutputExecutor, PreparedOutput
from javsp.publish.planner import OutputPlanner
from javsp.publish.source_cleanup import SourceCleanup
from javsp.publish.transaction import RecoveryError
from javsp.scan.file import Scanner
from javsp.workflow.models import BatchResult, JobError, JobResult, Stage, StageEvent

logger = logging.getLogger(__name__)


class _CrawlerProgress:
    def __init__(self, emit):
        self.emit = emit

    def set_description(self, detail):
        self.emit(Stage.CRAWL, detail)


@dataclass
class PreparedJob:
    movie: Movie
    output: PreparedOutput


class JobRunner:
    def __init__(self, cfg, on_event=None, *, translator=None, crawler=None, merger=None, planner=None,
                 executor=None, runtime=None, root=None, resources=None, task_id="", pause_requested=None, reserved=()):
        self.pause_requested = pause_requested
        self.reserved = reserved
        self.cfg, self.on_event = cfg, on_event
        self.runtime = runtime
        self.root = root
        self.resources, self.task_id = resources, task_id
        self._custom_components = any(component is not None for component in (crawler, merger, planner)) or (
            executor is not None and type(executor) is not OutputExecutor
        )
        self.translator = translator if translator is not None else (runtime.translator if runtime else None)
        self.crawler = crawler if crawler is not None else CrawlerExecutor(cfg, runtime=runtime, resources=resources)
        self.merger = merger if merger is not None else MetadataMerger(cfg, runtime=runtime)
        self.planner = planner if planner is not None else OutputPlanner(cfg, root=root or (runtime.root if runtime else None))
        self.executor = executor if executor is not None else OutputExecutor(cfg, resources=resources)

    def _event(self, event):
        if self.on_event:
            try:
                self.on_event(replace(event, task_id=self.task_id))
            except Exception:
                logger.warning("进度回调失败", exc_info=True)

    def run(self, movie) -> JobResult:
        return self._process(movie, prepare_only=False)

    def prepare(self, movie) -> PreparedJob | JobResult:
        return self._process(movie, prepare_only=True)

    def _process(self, movie, *, prepare_only):
        if self.translator is None:
            raise ValueError("翻译器未初始化，请传入翻译器或已准备的运行上下文")
        working = copy(movie)
        working.files = list(movie.files)
        stage = Stage.CRAWL
        executing = False

        def emit(next_stage, detail=""):
            nonlocal stage
            if self.resources:
                self.resources.check()
            stage = next_stage
            self._event(StageEvent(working.dvdid or working.cid or "未知番号", stage, detail))

        self.executor.on_event = self._event
        try:
            emit(Stage.CRAWL)
            result = self.crawler.crawl(working, _CrawlerProgress(emit))
            working.dvdid, working.cid, working.data_src = result.dvdid, result.cid, result.data_src
            result.require_data()
            if result.failures:
                logger.debug("数据源查询失败: " + ", ".join(sorted({name for name, _ in result.failures})))
            emit(Stage.MERGE)
            working.info = self.merger.merge(working, result)
            from javsp.translate import translate_movie_info

            emit(Stage.TRANSLATE)
            translate_movie_info(working.info, self.translator)
            emit(Stage.PLAN)
            plan = self.planner.plan(working, working.info)
            stage = Stage.PREPARE
            executing = True
            if prepare_only:
                return PreparedJob(movie, self.executor.prepare(plan))
            output = self.executor.execute(plan)
            # 只有提交成功，才对外发布影片的新路径和最终元数据。
            movie.__dict__.update(output.movie.__dict__)
            output.movie = movie
            emit(Stage.DONE)
            self._log_success(movie)
            return JobResult(movie, output)
        except BaseException as cause:
            return self._failure(movie, cause, stage, executing, working.dvdid or working.cid)

    def commit(self, prepared: PreparedJob) -> JobResult:
        try:
            output = self.executor.commit(prepared.output)
            prepared.movie.__dict__.update(output.movie.__dict__)
            output.movie = prepared.movie
            self._event(StageEvent(output.movie.dvdid or output.movie.cid or "未知番号", Stage.DONE))
            self._log_success(output.movie)
            return JobResult(prepared.movie, output)
        except BaseException as cause:
            return self._failure(prepared.movie, cause, Stage.COMMIT, True)

    def commit_in_batch(self, prepared: PreparedJob, targets: set[str], batch: BatchResult) -> JobResult:
        """批次内按实际产物路径检查冲突，仅成功提交的影片占用目标。"""
        planned = prepared.output.targets
        conflicts = targets & planned
        if conflicts:
            self.executor.stage = Stage.COMMIT
            batch.warnings.extend(self.executor.discard(prepared.output))
            error = FileExistsError("批次目标冲突: " + ", ".join(sorted(conflicts)))
            return self._failure(prepared.movie, error, Stage.COMMIT, False)
        job = self.commit(prepared)
        if job.success:
            targets.update(planned)
        return job

    @staticmethod
    def notify_result(batch, job, on_result):
        if on_result:
            try:
                on_result(job)
            except (KeyboardInterrupt, SystemExit, GeneratorExit) as cause:
                batch.aborted = True
                batch.error = JobError(job.movie.dvdid or job.movie.cid or "未知番号", Stage.DONE, cause)
            except Exception:
                logger.warning("任务结果回调失败", exc_info=True)
        if job.must_stop:
            batch.aborted = True
            batch.error = job.error or JobError(job.movie.dvdid or job.movie.cid or "未知番号", Stage.DONE, job.interruption)

    def _log_success(self, movie):
        task = f"任务 {self.task_id} " if self.task_id else ""
        logger.info("%s[%s] 整理完成: %s", task, movie.dvdid or movie.cid or "未知番号", movie.save_dir)

    def _failure(self, movie, cause, stage, executing, identity=None):
        committed = getattr(self.executor, "committed_result", None) if executing else None
        if committed is not None:
            # 提交点之后的取消或清理错误不能把已经完成的影片计为失败。
            movie.__dict__.update(committed.movie.__dict__)
            committed.movie = movie
            cancelled = isinstance(cause, (KeyboardInterrupt, SystemExit, GeneratorExit))
            if not cancelled:
                warning = f"产物已提交，后续清理或通知异常: {cause}"
                committed.warnings.append(warning)
                logger.warning(warning)
            return JobResult(movie, committed, cancelled=cancelled, interruption=cause if cancelled else None)
        if executing:
            stage = self.executor.stage
        recovered = not isinstance(cause, RecoveryError)
        original = cause.cause if not recovered else cause
        cancelled = isinstance(original, (KeyboardInterrupt, SystemExit, GeneratorExit))
        error = JobError(
            identity or movie.dvdid or movie.cid or "未知番号", stage, cause, recovered, cause.paths if not recovered else []
        )
        if isinstance(cause, BatchCancelled):
            logger.debug("任务未提交，随批次停止: %s", error)
        else:
            logger.error(f"整理失败: {error}")
        logger.debug("单片任务异常", exc_info=True)
        return JobResult(movie, error=error, cancelled=cancelled)

    def run_batch(self, movies, on_result=None) -> BatchResult:
        if self.cfg.concurrency.movies > 1 and not self._custom_components:
            from javsp.workflow.batch import ConcurrentBatch

            return ConcurrentBatch(self).run(movies, on_result)
        if self._custom_components:
            return self._run_serial(movies, on_result)
        # 串行影片仍复用受限图片池，并保留取消回收边界。
        resources = BatchResources(self.cfg)
        previous = self.resources, self.crawler.resources, self.executor.resources
        self.resources = self.crawler.resources = self.executor.resources = resources
        try:
            return self._run_serial(movies, on_result)
        finally:
            resources.stopped.set()
            try:
                resources.close()
            finally:
                self.resources, self.crawler.resources, self.executor.resources = previous

    def _run_serial(self, movies, on_result):
        movies = list(movies)
        batch = BatchResult(len(movies))
        targets = set(self.reserved)
        for index, movie in enumerate(movies):
            if self.pause_requested and self.pause_requested():
                batch.paused = True
                batch.pending = movies[index:]
                break
            # 外部注入的组件可能只实现 execute，保留其单片调用约定。
            job = self.run(movie) if self._custom_components else self.prepare(movie)
            if isinstance(job, PreparedJob):
                try:
                    job = self.commit_in_batch(job, targets, batch)
                except (KeyboardInterrupt, SystemExit, GeneratorExit) as cause:
                    if self.executor.committed_result is None:
                        batch.warnings.extend(self.executor.discard(job.output))
                        batch.aborted = True
                        batch.error = JobError(movie.dvdid or movie.cid or "未知番号", Stage.COMMIT, cause)
                        batch.pending = movies[index:]
                        break
                    job = self._failure(movie, cause, Stage.COMMIT, True)
            batch.jobs.append(job)
            self.notify_result(batch, job, on_result)
            if batch.aborted:
                batch.pending = movies[index + 1 :]
                break
        return batch


class Pipeline:
    def __init__(self, cfg, on_event=None, translator=None, *, runtime=None, pause_requested=None):
        self.pause_requested = pause_requested
        self.cfg, self.on_event = cfg, on_event
        self.runtime = runtime
        self.translator = translator if translator is not None else (runtime.translator if runtime else None)

    def scan(self, root):
        if self.on_event:
            try:
                self.on_event(StageEvent("", Stage.SCAN, str(root)))
            except Exception:
                logger.warning("进度回调失败", exc_info=True)
        return Scanner(self.cfg).scan(root)

    def run(self, root, review=None, on_result=None) -> BatchResult:
        scan = self.scan(root)
        base = getattr(self.runtime, "base_dir", None)
        resources = (base / "config" if base else None, getattr(self.runtime, "database_path", None))
        cleanup = SourceCleanup(root, self.cfg, scan, protected_paths=resources)
        batch = self.run_selected(root, scan.movies, review, on_result)
        batch.scan = scan
        # 也要覆盖空扫描和最后一部影片提交期间收到的暂停。
        if not batch.aborted and self.pause_requested and self.pause_requested():
            batch.paused = True
        if not batch.paused:
            cleanup.run(batch)
        return batch

    def run_selected(self, root, movies, review=None, on_result=None, *, before_commit=None, reserved=()) -> BatchResult:
        """复用单片及批次执行器，仅处理已选影片，不清理扫描目录中的其他文件。"""
        if review:
            review(movies, root)
        runner = JobRunner(
            self.cfg, self.on_event, translator=self.translator, runtime=self.runtime, root=root,
            executor=OutputExecutor(self.cfg, cleanup_empty_dirs=False),
            pause_requested=self.pause_requested, reserved=reserved,
        )
        runner.executor.before_commit = before_commit
        return runner.run_batch(movies, on_result)
