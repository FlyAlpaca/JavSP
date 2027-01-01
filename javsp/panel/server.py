"""本地管理接口。所有状态变更经同源 JSON 请求，静态文件目录与配置卷相互独立。"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from javsp.__version__ import __version__
from javsp.cache_lock import CacheLockError
from javsp.panel.auth import COOKIE, LIFETIME, Auth
from javsp.panel.config_store import Conflict, revision
from javsp.panel.preview import SettingsError
from javsp.panel.settings import schema, values

logger = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")
ASSETS = {"index.html", "style.css", "app.js", "fields.js", "icons.svg", "logo.svg"}
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def response(data, status=200):
    return JSONResponse(data, status_code=status, headers=HEADERS)


async def body(request):
    origin = request.headers.get("origin")
    host = request.headers.get("host")
    if (request.headers.get("x-javsp") != "1" or request.headers.get("content-type", "").split(";")[0] != "application/json"
            or (origin and origin not in (f"http://{host}", f"https://{host}"))):
        raise SettingsError("请从管理页面提交操作")
    raw = bytearray()
    async for part in request.stream():
        raw.extend(part)
        if len(raw) > 128 * 1024:
            raise SettingsError("请求内容过大")
    try:
        data = json.loads(raw, parse_constant=lambda _: None)
    except (ValueError, RecursionError) as error:
        raise SettingsError("请求格式错误") from error
    if not isinstance(data, dict):
        raise SettingsError("请求应为对象")
    return data


def create_app(manager):
    store = manager.store
    auth = Auth(Path("config"))
    fields = schema()
    fields.update(version=__version__, slimeface=find_spec("slimeface") is not None)
    lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app):
        manager.boot()

        async def monitor():
            while True:
                manager.tick()
                if manager.deadline is not None and manager.clock() >= manager.deadline and not lock.locked():
                    manager.stopping = True
                    app.state.server.should_exit = True
                    return
                await asyncio.sleep(0.2)

        task = asyncio.create_task(monitor())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            manager.stop()
            while manager.process:
                manager.tick()
                await asyncio.sleep(0.05)

    async def asset(request):
        name = request.path_params.get("name", "index.html")
        if name not in ASSETS or not (STATIC / name).is_file():
            return response({"error": "资源不存在"}, 404)
        return FileResponse(STATIC / name, headers=HEADERS)

    async def get(request):
        name = request.path_params["name"]
        logged = auth.logged_in(request.cookies.get(COOKIE))
        if name == "session":
            return response({"authenticated": logged, "first": auth.first})
        if name == "health":
            ok = manager.state not in ("blocked", "error")
            return response({"ok": ok}, 200 if ok else 503)
        if not logged:
            return response({"error": "请先登录"}, 401)
        if name == "status":
            return response(manager.status())
        if name == "settings":
            return response({**fields, **await asyncio.to_thread(store.describe)})
        if name == "history":
            return response({"items": await asyncio.to_thread(store.history)})
        return response({"error": "接口不存在"}, 404)

    async def post(request):
        name = request.path_params["name"]
        data = await body(request)
        token = request.cookies.get(COOKIE)
        async with lock:
            if manager.stopping:
                return response({"error": "容器正在退出"}, 409)
            if name == "login":
                session = await asyncio.to_thread(auth.login, data.get("password"), data.get("pairing"))
                result = response({"ok": True})
                result.set_cookie(COOKIE, session, httponly=True, samesite="strict", max_age=LIFETIME,
                                  secure=request.headers.get("origin", "").startswith("https://"))
                manager.touch()
                return result
            if not auth.logged_in(token):
                return response({"error": "请重新登录"}, 401)
            if name == "logout":
                auth.sessions.pop(token, None)
                result = response({"ok": True})
                result.delete_cookie(COOKIE)
                return result
            if name == "activity":
                manager.touch()
                return response({"ok": True})
            if name in ("save", "preview"):
                args = (data.get("revision"), data.get("changes", {}), data.get("reset", []))
                options = {"restore": data.get("restore"), "repair": data.get("repair") is True}
                if name == "preview":
                    _, _, cfg, sample = await asyncio.to_thread(store.prepare, *args, **options)
                    return response({"preview": sample, "values": values(cfg)})
                cfg = await asyncio.to_thread(store.save, *args, guard=manager.guard, **options)
                manager.touch()
                try:
                    manager.apply(cfg)
                except SettingsError as error:
                    manager.error = f"已保存，尚未应用。{error}"
                return response({"settings": await asyncio.to_thread(store.describe), "status": manager.status()})
            if name == "action":
                command = data.get("command")
                if not isinstance(command, str):
                    raise SettingsError("缺少运行操作")
                if command != "pause" and data.get("revision") != revision(store.read_file()):
                    raise Conflict("配置已修改，请重新加载后确认运行")
                manager.action(command)
                return response(manager.status())
            return response({"error": "接口不存在"}, 404)

    async def invalid(request, error):
        return response({"error": str(error), "field": error.key}, 409 if isinstance(error, Conflict) else 422)

    async def io_error(request, error):
        logger.error("管理接口读写失败（%s）", type(error).__name__)
        return response({"error": "读写失败，请检查配置卷挂载、权限及磁盘空间"}, 503)

    return Starlette(routes=[
        Route("/", asset), Route("/assets/{name}", asset),
        Route("/api/{name}", get, methods=["GET"]), Route("/api/{name}", post, methods=["POST"]),
    ], lifespan=lifespan, exception_handlers={SettingsError: invalid, OSError: io_error, CacheLockError: io_error})
