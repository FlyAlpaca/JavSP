"""整理进程的可选控制通道。只有调度线程写管道，不向管理端发送原始异常或配置凭据。"""

from dataclasses import dataclass

from javsp.workflow.models import Stage


def record_unsafe(path, control):
    # 先尝试创建持久保护。面板离线或管道关闭不能阻止写入；写入失败时仍通知在线面板。
    try:
        path.touch()
    finally:
        if control:
            control.send("unsafe")


@dataclass
class RunControl:
    connection: object
    pause: object
    debug: object

    def paused(self):
        return bool(self.pause.value)

    def send(self, kind, **data):
        self.connection.send({"kind": kind, **data})

    def on_event(self, event):
        if event.stage == Stage.SCAN:
            self.send("scanning")
        elif event.movie_id:
            self.send("stage", movie=event.movie_id, stage=event.stage.value, task=event.task_id or "1")

    def on_result(self, job):
        error = job.error
        reason = ""
        if error:
            # 异常可能包含请求 URL 或私有路径，只报告阶段和已知原因。
            cause = error.cause
            if isinstance(cause, FileExistsError):
                reason = "目标文件已存在"
            elif isinstance(cause, PermissionError):
                reason = "没有文件访问权限"
            elif not error.recovered:
                reason = "恢复不完整，请核对恢复材料"
            elif error.stage == Stage.CRAWL and "本地数据库未找到匹配" in str(cause):
                reason = "本地数据库未找到匹配"
            else:
                reason = f"{error.stage.value}失败，请查看容器日志"
        self.send("result", task=job.task_id or "1", movie=job.movie.dvdid or job.movie.cid or "未知番号",
                  success=job.success, reason=reason)
