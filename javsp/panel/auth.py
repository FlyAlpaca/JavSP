"""单管理员，仅在未配对时输出一次性初始化码，登录会话随面板退出失效。"""

import hashlib
import logging
import secrets
import time
from collections import deque
from pathlib import Path

from javsp.panel.config_store import _replace
from javsp.panel.preview import SettingsError

logger = logging.getLogger(__name__)
COOKIE = "javsp_session"
LIFETIME = 7 * 86400


class Auth:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.account = directory / ".javsp-panel-auth"
        self.pairing = directory / ".javsp-panel-pair"
        self.sessions = {}
        self.failures = deque()
        if self.account.is_symlink() or self.pairing.is_symlink():
            raise OSError("管理凭据不能是符号链接")
        self.first = not self.account.exists()
        if self.first:
            code = secrets.token_urlsafe(18)
            _replace(self.pairing, code.encode(), owner_of=directory)
            logger.info("管理页面初始化码（配对成功或面板重启后失效）：%s", code)

    def logged_in(self, token):
        return self.sessions.get(token, 0) > time.monotonic()

    def login(self, password, pairing):
        now = time.monotonic()
        while self.failures and self.failures[0] < now - 60:
            self.failures.popleft()
        if len(self.failures) >= 10:
            raise SettingsError("尝试次数过多，请稍后再试")
        self.failures.append(now)
        if not isinstance(password, str) or not 8 <= len(password) <= 256:
            raise SettingsError("密码长度应为 8 至 256 个字符")
        if self.first:
            if not isinstance(pairing, str) or not secrets.compare_digest(self.pairing.read_bytes(), pairing.strip().encode()):
                raise SettingsError("初始化码无效，请查看 Docker 日志中的最新初始化码或配置目录中的 .javsp-panel-pair")
            salt = secrets.token_bytes(16)
        else:
            record = self.account.read_bytes()
            salt = record[:16]
        digest = hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024)
        if self.first:
            _replace(self.account, salt + digest)
            self.first = False
            self.pairing.unlink(missing_ok=True)
        elif not secrets.compare_digest(record[16:], digest):
            raise SettingsError("登录失败，请检查密码")
        self.failures.clear()
        token = secrets.token_urlsafe(32)
        if len(self.sessions) >= 16:
            del self.sessions[next(iter(self.sessions))]
        self.sessions[token] = now + LIFETIME
        return token
