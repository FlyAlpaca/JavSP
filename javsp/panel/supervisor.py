"""面板进程拥有唯一整理会话。请求和定时检查都在同一事件循环串行处理。"""

import math
import multiprocessing
import time
from collections import deque
from pathlib import Path

from javsp.config import validate_config_data
from javsp.panel.config_store import Conflict, revision
from javsp.panel.preview import SettingsError, check_directories, check_paths, check_settings
from javsp.panel.runner import SAFETY_MARKER, session
from javsp.panel.settings import RESCAN, RESTART, changed, values
from javsp.workflow.control import RunControl

KEEP_ALIVE = 600


class Supervisor:
    def __init__(self, store, port, *, clock=time.monotonic):
        self.store, self.port, self.clock = store, port, clock
        self.process = self.connection = self.control = None
        self.current = self.saved = self.remaining = self.initial = None
        self.state = "setup"
        self.intent = self.deadline = None
        self.error = self.scan_error = ""
        self.blocked = self.stopping = False
        self.exit_code = 0
        self.reset_stats()

    def reset_stats(self):
        self.total = self.success = self.failed = self.warnings = 0
        self.active = {}
        self.failures = deque(maxlen=50)

    def boot(self):
        Path("config").mkdir(exist_ok=True)
        if self.unsafe():
            return
        try:
            self.initial = validate_config_data({}, overrides=self.store.overrides)
        except ValueError:
            pass  # 独立的覆盖项可能依赖用户文件。下方仍须完整加载，不能以默认值启动。
        try:
            raw = self.store.read_file()
            self.initial = self.saved = self.store.config(raw)
            if raw is None:
                return
            self.start(self.saved)
        except (SettingsError, OSError) as error:
            self.fault(error)

    def unsafe(self):
        if self.blocked or SAFETY_MARKER.exists():
            self.blocked = True
            self.state = "blocked"
            self.error = "文件恢复不完整，请人工核对恢复材料和暂停标记后重启容器"
            self.deadline = None
            self.exit_code = 1
        return self.blocked

    def fault(self, error):
        self.error = str(error) if isinstance(error, SettingsError) else "读取配置或启动进程失败，请检查挂载和权限"
        self.state, self.exit_code, self.deadline = "error", 1, None

    def touch(self):
        if self.deadline is not None:
            self.deadline = self.clock() + KEEP_ALIVE

    def start(self, cfg, *, resume=False):
        if self.process or self.stopping or self.unsafe():
            raise SettingsError("当前状态不能启动新的整理任务")
        check_directories(cfg)
        check_settings(cfg)
        self.guard(cfg)
        if resume and self.remaining and (changed(self.current, cfg) & (RESTART | RESCAN)):
            raise SettingsError("扫描或整理范围已变化，请确认重新扫描")
        previous = self.remaining if resume else None
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        control = RunControl(child, ctx.RawValue("b"), ctx.RawValue("b", cfg.other.debug))
        process = ctx.Process(target=session, args=(cfg, control, previous), name="javsp-organizer")
        try:
            with child:
                process.start()
        except BaseException:
            parent.close()
            raise
        if not previous:
            self.reset_stats()
            self.remaining = None
        self.process, self.connection, self.control = process, parent, control
        self.current = self.saved = cfg
        self.state, self.intent, self.deadline = "preparing", None, None
        self.error, self.finished = "", None
        self.scan_error = ""
        self.resuming = bool(previous)

    def _send(self, update):
        try:
            self.connection.send(update)
        except (OSError, EOFError, ValueError) as error:
            raise SettingsError("整理进程已结束，请刷新运行状态") from error

    def guard(self, cfg):
        check_paths(self.initial, cfg, running=self.current if self.process else None)
        if self.saved and self.saved != self.initial:
            check_paths(self.saved, cfg)

    def apply(self, cfg):
        self.saved = cfg
        if self.state in {"setup", "error"} and not self.process and not self.remaining:
            self.state, self.error = "ready", ""
        if not self.process or self.intent or self.unsafe():
            return
        self.control.debug.value = cfg.other.debug
        self.current = self.current.model_copy(update={"other": cfg.other})
        if self.current.service.mode == "service":
            # 根目录或模式变化时整组暂存，不能把新输出模板应用到旧扫描目录。
            if changed(self.current, cfg) & RESTART:
                cfg = self.current.model_copy(update={"service": self.current.service.model_copy(
                    update={"scan_interval": cfg.service.scan_interval})})
            self._send(cfg)

    def action(self, command, token=None):
        self.tick()
        if self.stopping or self.unsafe():
            raise SettingsError("当前禁止整理，请检查运行状态")
        if command == "pause":
            if self.intent or self.state in ("setup", "paused"):
                raise SettingsError("当前不能暂停")
            self.deadline = None
            if self.process:
                self.control.pause.value = True
                self.intent = "pausing"
                if self.current.service.mode == "service":
                    self._send(None)
            else:
                self.state = "paused"
            return
        if command not in {"start", "continue", "restart", "scan"}:
            raise SettingsError("不支持的运行操作")
        raw = self.store.read_file()
        if token != revision(raw):
            raise Conflict("配置已修改，请重新加载后确认运行")
        if raw is None:
            raise SettingsError("请先保存配置")
        cfg = self.store.config(raw)
        if command == "scan":
            if self.intent or not self.process or self.state != "idle" or self.current.service.mode != "service":
                raise SettingsError("仅常驻服务空闲时可立即扫描")
            if changed(self.current, cfg) & (RESTART | RESCAN):
                raise SettingsError("扫描范围尚未生效，请先应用配置或重启整理服务")
            check_directories(self.current)
            self._send("scan")
            self.state = "scanning"
        elif command == "restart":
            if self.intent or not self.process or self.current.service.mode != "service":
                raise SettingsError("只能在常驻服务运行时请求重启")
            check_directories(cfg)
            check_settings(cfg)
            self.guard(cfg)
            self._send(None)
            self.restart_revision = token
            self.intent = "restarting"
        else:
            if command == "continue" and self.state != "paused":
                raise SettingsError("没有可继续的暂停任务")
            self.start(cfg, resume=command == "continue")

    def _message(self, event):
        kind = event["kind"]
        if kind in ("idle", "scanning", "preparing"):
            self.state = kind
            self.active.clear()
        elif kind == "scanned":
            if self.state == "scanning":
                self.state = "idle"
            self.scan_error = event["error"]
        elif kind == "start":
            if not self.resuming:
                self.reset_stats()
                self.total = event["total"]
            self.resuming = False
            self.state = "running"
        elif kind == "stage":
            self.active[event["task"]] = {"movie": event["movie"], "stage": event["stage"]}
        elif kind == "result":
            self.active.pop(event["task"], None)
            if event["success"]:
                self.success += 1
            else:
                self.failed += 1
                self.failures.append({"movie": event["movie"], "reason": event["reason"]})
        elif kind == "remaining":
            self.remaining = event["continuation"]
        elif kind == "summary":
            self.warnings += event["warnings"]
            if not event["pending"]:
                self.remaining = None
        elif kind == "error":
            self.error = event["message"]
        elif kind == "unsafe":
            self.blocked = True
        elif kind == "interval":
            service = self.current.service.model_copy(update={"scan_interval": event["seconds"]})
            self.current = self.current.model_copy(update={"service": service})
        elif kind == "applied":
            self.current = event["cfg"].model_copy(update={"other": self.saved.other})
            self.error = ""
        elif kind == "finished":
            self.finished = event["code"]

    def _drain(self):
        try:
            while self.connection.poll():
                self._message(self.connection.recv())
        except (OSError, EOFError):
            self.connection.close()

    def tick(self):
        if self.process is None:
            return
        if not self.connection.closed:
            self._drain()
        if self.process.is_alive():
            return
        self.process.join()
        if not self.connection.closed:
            self._drain()
            self.connection.close()
        code = self.process.exitcode
        self.process.close()
        self.process = self.connection = self.control = None
        self.active.clear()
        intent, self.intent = self.intent, None
        if self.stopping or self.unsafe():
            return
        if self.finished != code:
            self.error = "整理进程意外退出，请核对日志和文件状态"
            code = 1
        self.exit_code = code
        if intent == "pausing" and not self.error:
            self.state = "paused"
            return
        if intent == "restarting" and not code:
            try:
                self.action("start", self.restart_revision)
            except (SettingsError, OSError) as error:
                self.fault(error)
            return
        self.state = "error" if self.error else "done"
        if self.current.service.mode == "batch":
            self.deadline = self.clock() + KEEP_ALIVE
        elif code:
            self.state = "error"
            self.error = self.error or "常驻服务停止，请检查输入目录、资源和运行日志"

    def status(self):
        self.tick()
        self.unsafe()
        remaining = None if self.deadline is None else max(0, math.ceil(self.deadline - self.clock()))
        pending = set()
        current = {}
        if self.current:
            current = values(self.current)
            pending = changed(self.current, self.saved) - {"web.port"}
        current["web.port"] = self.port
        if self.saved and self.saved.web.port != self.port:
            pending.add("web.port")
        return {
            "state": "blocked" if self.blocked else self.intent or self.state,
            "error": self.error or (self.scan_error if self.state == "idle" else ""),
            "total": self.total, "success": self.success, "failed": self.failed,
            "active": list(self.active.values()), "failures": list(self.failures), "warnings": self.warnings,
            "seconds": remaining, "pending": sorted(pending), "current": current,
            "desired": values(self.saved) if pending else {},
            "running": self.process is not None, "resume": bool(self.remaining),
            "rescan": bool(self.remaining and pending & (RESCAN | RESTART)),
        }

    def stop(self):
        self.stopping = True
        if self.process and self.process.is_alive():
            self.process.terminate()
