"""只编辑启动时选中的 YAML。先在内存中合并、校验，再备份并替换。"""

import hashlib
import io
import logging
import os
import re
import tempfile
import time
from copy import deepcopy
from pathlib import Path

import yaml
from pydantic import ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from javsp.cache_lock import cache_lock
from javsp.config import DEFAULT_WEB_PORT, USER_CONFIG_FILE, ConfigLoadError, Web, config_arguments, validate_config_data
from javsp.panel.preview import SettingsError, check_directories, check_settings
from javsp.panel.settings import ENGINE, LABELS, changed, read, values
from javsp.translate import MODELS

logger = logging.getLogger(__name__)
_MISSING = object()


class Conflict(SettingsError):
    """其他客户端或外部编辑器已经修改了文件。"""


def revision(raw):
    return hashlib.sha256(raw).hexdigest() if raw is not None else "new"


def _parse(raw):
    try:
        data = yaml.safe_load(raw.decode("utf-8")) if raw else None
    except (UnicodeError, yaml.YAMLError, RecursionError) as error:
        raise SettingsError("无法解析配置，请恢复历史版本或在备份后重新配置") from error
    if data is not None and not isinstance(data, dict):
        raise SettingsError("配置文件最外层必须是键值映射")
    return data if data is not None else {}


def _replace(path, raw, *, before_replace=None, owner_of=None):
    temp = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".javsp-panel-", delete=False)
    try:
        with temp:
            temp.write(raw)
            temp.flush()
            if owner_of is not None and os.geteuid() == 0:
                owner = owner_of.stat()
                os.fchown(temp.fileno(), owner.st_uid, owner.st_gid)
            os.fsync(temp.fileno())
        if Path(temp.name).read_bytes() != raw:
            raise OSError("配置暂存校验失败")
        if before_replace:
            before_replace()
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _edit(data, key, value, *, detach=False):
    *parents, name = key.split(".")
    target = data
    for part in parents:
        if value is _MISSING and part not in target:
            return
        child = target.setdefault(part, {})
        if not isinstance(child, dict):
            raise SettingsError("配置层级冲突，请先修复原文件", key)
        if detach:
            # PyYAML 对别名返回共享映射。预期结果只修改点分键指定的分支。
            child = target[part] = child.copy()
        target = child
    if value is _MISSING:
        target.pop(name, None)
    else:
        target[name] = value


def _quoted(value):
    if isinstance(value, str):
        return DoubleQuotedScalarString(value)
    if isinstance(value, list):
        return [_quoted(item) for item in value]
    return value


def _patched(raw, changes, reset):
    original = _parse(raw)
    editor = YAML()
    editor.preserve_quotes = True
    editor.width = 120
    try:
        text = raw.decode("utf-8") if raw else ""
        doc = editor.load(text)
        if doc is None:
            doc = {}
        for key in [*changes, *reset]:
            value = changes.get(key, _MISSING)
            if key == ENGINE and value is not None and value is not _MISSING:
                value = {"name": value}
            _edit(original, key, value, detach=True)
            _edit(doc, key, _quoted(value))
        result = io.StringIO()
        editor.dump(doc, result)
        output = result.getvalue().encode()
    except (YAMLError, TypeError, RecursionError) as error:
        raise SettingsError("无法保留文件结构，请检查重复键及 YAML 语法") from error
    # ruamel 与 CLI 的 PyYAML 对部分标量解析规则不同，禁止静默改写其他字段。
    if _parse(output) != original:
        raise SettingsError("重新读取的配置与修改内容不一致，未写入文件")
    return output


def _validated(data, path, overrides):
    try:
        return validate_config_data(deepcopy(data), path=path, overrides=overrides)
    except ValidationError as error:
        issue = error.errors(include_input=False, include_context=False)[0]
        key = ".".join(map(str, issue["loc"]))
        field = next((k for k in LABELS if key == k or key.startswith(k + ".")), "")
        if field == "summarizer.path.output_directory":
            raise SettingsError("请填写容器内绝对路径，不能使用根目录或上级目录", field) from error
        if field == "summarizer.path.output_folder_pattern" and issue["type"] == "value_error":
            raise SettingsError("指定输出目录后须使用不含上级目录的相对模板", field) from error
        title = LABELS.get(field, "配置字段")
        raise SettingsError(f"{title}无效，请检查选项、类型和数值范围", field) from error
    except ConfigLoadError as error:
        raise SettingsError("配置覆盖路径与已有字段类型冲突") from error


class ConfigStore:
    def __init__(self, argv):
        path, self.overrides = config_arguments(argv)
        self.path = path or Path(USER_CONFIG_FILE).absolute()
        self.explicit = path is not None
        if self.path.suffix not in (".yml", ".yaml"):
            raise SettingsError("Web 管理仅支持 .yml 或 .yaml 文件")
        self.directory = self.path.parent / ".javsp-panel-history" / self.path.name
        self.locks = {}
        self._env_port = None
        for name, value in os.environ.items():
            if name.startswith("JAVSP_"):
                key = name[6:].replace("__", ".").replace("-", "_").lower()
                self.locks[key.removesuffix(".name") if key == ENGINE + ".name" else key] = "环境变量"
                if key == "web.port":
                    self._env_port = value
        for key in LABELS:
            if read(self.overrides, key, _MISSING) is not _MISSING:
                self.locks[key] = "命令行参数"

    def read_file(self):
        if self.path.is_symlink():
            raise SettingsError("请指定配置文件的真实路径，不要使用符号链接")
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def port(self):
        """其他字段损坏时仍优先使用部署中已经映射的端口。"""
        value = read(self.overrides, "web.port", self._env_port)
        if value is None:
            value = read(_parse(self.read_file()), "web.port", DEFAULT_WEB_PORT)
        try:
            return Web(port=value).port
        except ValidationError as error:
            raise SettingsError("管理端口无效", "web.port") from error

    def config(self, raw):
        if raw is None and self.explicit:
            raise SettingsError("指定的配置文件不存在，请恢复或确认重新创建")
        return _validated(_parse(raw), self.path, self.overrides)

    def describe(self):
        raw = self.read_file()
        result = {"revision": revision(raw), "locks": {k: v for k, v in self.locks.items() if k in LABELS},
                  "first": raw is None and not self.explicit, "custom": []}
        try:
            data = _parse(raw)
            cfg = self.config(raw)
            result["custom"] = [k for k in LABELS if read(data, k, _MISSING) is not _MISSING]
        except SettingsError as error:
            result.update(error=str(error), field=error.key)
            # 重建时仍会应用部署覆盖，页面必须显示实际锁定的扫描目录等值。
            try:
                cfg = _validated({}, self.path, self.overrides)
            except SettingsError:
                cfg = validate_config_data({})
        result["values"] = values(cfg)
        result["models"] = {}
        for key, spec in MODELS.items():
            path = cfg.translator.model_dir / spec.filename
            try:
                cached = path.is_file() and path.stat().st_size == spec.size
            except OSError:
                cached = False
            result["models"][key] = {"size": spec.size, "cached": cached}
        return result

    def prepare(self, token, changes, reset, *, restore=None, repair=False):
        raw = self.read_file()
        if token != revision(raw):
            raise Conflict("配置已被其他页面或外部程序修改，请重新加载后再保存")
        if restore is not None:
            output = self._backup_file(restore).read_bytes()
        else:
            if not isinstance(changes, dict) or not isinstance(reset, list) or not all(isinstance(k, str) for k in reset):
                raise SettingsError("配置修改格式错误")
            keys = set(changes) | set(reset)
            if keys - LABELS.keys() or set(changes).intersection(reset):
                raise SettingsError("包含未知或重复的配置项")
            if keys.intersection(self.locks):
                raise SettingsError("该项由环境变量或命令行覆盖，无法在这里修改")
            if repair:
                try:
                    self.config(raw)
                except SettingsError:
                    pass
                else:
                    raise SettingsError("仅在原配置加载失败时允许重建")
            output = _patched(None if repair else raw, changes, reset)
        data = _parse(output)
        _validated(data, self.path, None)
        cfg = _validated(data, self.path, self.overrides)
        sample = check_settings(cfg)
        return raw, output, cfg, sample

    def save(self, token, changes, reset, *, guard=None, **options):
        with cache_lock(self.path):
            raw, output, cfg, _ = self.prepare(token, changes, reset, **options)
            check_directories(cfg)
            if guard:
                guard(cfg)
            if raw == output:
                return cfg
            if raw is not None:
                self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                _replace(self.directory / f"{time.time_ns()}.yml", raw)

            def verify():
                if self.read_file() != raw:
                    raise Conflict("保存期间文件发生变化，请重新加载")

            owner_of = self.path if raw is not None else self.path.parent
            _replace(self.path, output, before_replace=verify, owner_of=owner_of)
            try:
                for path in self._backups()[10:]:
                    path.unlink()
            except OSError:
                logger.warning("配置已保存，历史备份轮换失败")
            return cfg

    def _backups(self):
        return sorted((p for p in self.directory.glob("*.yml") if re.fullmatch(r"[0-9]{19}\.yml", p.name)
                       and not p.is_symlink() and p.is_file()), reverse=True)

    def _backup_file(self, name):
        for path in self._backups()[:10]:
            if path.name == name:
                return path
        raise SettingsError("历史版本不存在或已过期")

    def history(self):
        result = []
        newer = self.read_file()
        for path in self._backups()[:10]:
            raw = path.read_bytes()
            item = {"name": path.name, "time": int(path.stem) // 1_000_000, "changes": []}
            try:
                old = _validated(_parse(raw), self.path, None)
                item["values"] = values(old)
            except SettingsError:
                item["invalid"] = True
            else:
                try:
                    new = _validated(_parse(newer), self.path, None)
                except SettingsError:
                    pass
                else:
                    item["changes"] = sorted(changed(old, new))
                    item["after"] = {k: v for k, v in values(new).items() if k in item["changes"]}
            result.append(item)
            newer = raw
        return result
