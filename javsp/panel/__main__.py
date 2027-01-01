"""容器管理入口。先确认监听端口可用，再启动整理。"""

import logging
import sys
from pathlib import Path

import uvicorn

from javsp.config import DEFAULT_WEB_PORT, ConfigLoadError
from javsp.panel.config_store import ConfigStore
from javsp.panel.preview import SettingsError
from javsp.panel.server import create_app
from javsp.panel.supervisor import Supervisor

logger = logging.getLogger(__name__)


def entry():
    import fcntl

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s:%(name)s: %(message)s")
    try:
        store = ConfigStore(sys.argv[1:])
        Path("config").mkdir(exist_ok=True)
        with Path("config/.javsp-panel-owner.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.error("此配置目录已有管理面板在运行")
                return 1
            try:
                port = store.port()
            except SettingsError:
                port = DEFAULT_WEB_PORT
                logger.error("配置异常，使用默认管理端口 %s 等待修复", port)
            manager = Supervisor(store, port)
            app = create_app(manager)
            config = uvicorn.Config(app, host="0.0.0.0", port=port, access_log=False, proxy_headers=False,
                                    server_header=False, ws="none", lifespan="on")
            app.state.server = uvicorn.Server(config)
            with config.bind_socket() as sock:
                app.state.server.run(sockets=[sock])
            return manager.exit_code if app.state.server.started else 1
    except (SettingsError, ConfigLoadError) as error:
        logger.error("管理面板启动失败：%s", error)
    except OSError as error:
        logger.error("请检查配置卷及监听端口（%s）", type(error).__name__)
    return 1


if __name__ == "__main__":
    sys.exit(entry())
