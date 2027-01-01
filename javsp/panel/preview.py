"""使用虚构影片和正式命名器检查配置，不扫描目录或创建产物。"""

import os
import re
from pathlib import Path
from string import Formatter

from javsp.datatype import Movie, MovieInfo
from javsp.panel.settings import PROXY, read
from javsp.publish.naming import generate_names
from javsp.publish.nfo import nfo_tags
from javsp.publish.paths import check_output_directory, output_scope


class SettingsError(ValueError):
    """可向用户展示的字段错误；不要在错误中拼接敏感输入。"""

    def __init__(self, message, key=""):
        super().__init__(message)
        self.key = key


def _templates(cfg, variables):
    data = cfg.model_dump(mode="json")
    keys = (
        "path.output_folder_pattern", "path.basename_pattern", "nfo.basename_pattern", "nfo.title_pattern",
        "cover.basename_pattern", "fanart.basename_pattern", "nfo.custom_genres_fields", "nfo.custom_tags_fields",
    )
    for suffix in keys:
        key = "summarizer." + suffix
        field = read(data, key)
        for text in field if isinstance(field, list) else [field]:
            if not text.strip() or "\0" in text:
                raise SettingsError("模板不能为空或包含空字符", key)
            try:
                parts = list(Formatter().parse(text))
            except ValueError as error:
                raise SettingsError("模板花括号不匹配", key) from error
            for _, name, spec, conversion in parts:
                if name is not None and (name not in variables or spec or conversion):
                    raise SettingsError("请使用下方列出的变量，例如 {num}、{title}", key)
            if suffix.endswith("basename_pattern") and ("/" in text or "\\" in text or text.strip() in {".", ".."}):
                raise SettingsError("文件名不能包含目录", key)
            if suffix == "path.output_folder_pattern" and ".." in Path(text).parts:
                raise SettingsError("请直接指定输出目录，不能包含上级目录 ..", key)


def preview(cfg):
    movie = Movie("ABC-123")
    root = cfg.scanner.input_directory or Path("/media")
    movie.files = [str(root / "示例" / "ABC-123.mp4")]
    movie.info = MovieInfo(movie, title="午后列车", actress=["示例演员"], serial="城市漫游", director="示例导演",
                           producer="示例制作商", publisher="示例发行商", publish_date="2025-06-01",
                           genre=["旅行"], uncensored=False)
    variables = movie.info.get_info_dic(cfg)
    _templates(cfg, variables)
    try:
        generate_names(movie, cfg, base_dir=root)
        genres, tags = nfo_tags(movie.info, cfg)
    except (ValueError, OSError, KeyError) as error:
        raise SettingsError("示例路径无法生成，请检查模板和长度上限", "summarizer.path.output_folder_pattern") from error
    files = [movie.basename + ".mp4", Path(movie.nfo_file).name, Path(movie.poster_file).name, Path(movie.fanart_file).name]
    if len(set(files)) != len(files):
        raise SettingsError("海报和横版封面的文件名冲突", "summarizer.cover.basename_pattern")
    if cfg.summarizer.move_files and cfg.summarizer.match_subtitles:
        files.insert(1, movie.basename + ".srt")
    if "folder.jpg" not in files:
        files.append("folder.jpg")
    if cfg.summarizer.extra_fanarts.enabled:
        files.append("extrafanart/")
    return {"directory": movie.save_dir, "files": files, "title": movie.info.nfo_title, "genres": genres,
            "tags": tags, "variables": list(variables)}


def check_settings(cfg):
    for key, rules in (
        ("scanner.ignored_id_pattern", ["|".join(cfg.scanner.ignored_id_pattern)]),
        ("scanner.ignored_folder_name_pattern", ["|".join(cfg.scanner.ignored_folder_name_pattern)]),
        ("summarizer.cover.crop.on_id_pattern", cfg.summarizer.cover.crop.on_id_pattern),
    ):
        for pattern in rules:
            try:
                re.compile(pattern)
            except (re.error, OverflowError, RecursionError) as error:
                raise SettingsError("正则表达式无法编译，请检查括号、转义及重复次数", key) from error
    if len(cfg.summarizer.censor_options_representation) != 3:
        raise SettingsError("请分别填写无码、有码、未知三项", "summarizer.censor_options_representation")
    proxy = cfg.network.proxy_server
    if proxy and (proxy.scheme not in {"http", "https", "socks5", "socks5h"} or not proxy.host):
        raise SettingsError("请输入完整的 HTTP、HTTPS、SOCKS5 或 SOCKS5H 代理地址", PROXY)
    if cfg.network.timeout.total_seconds() <= 0:
        raise SettingsError("请求超时必须大于 0", "network.timeout")
    if cfg.summarizer.extra_fanarts.scrap_interval.total_seconds() < 0:
        raise SettingsError("下载间隔不能为负数", "summarizer.extra_fanarts.scrap_interval")
    return preview(cfg)


def check_directories(cfg):
    root = cfg.scanner.input_directory
    if not root or not root.is_dir() or not os.access(root, os.R_OK | os.W_OK | os.X_OK):
        raise SettingsError("请确认扫描目录已挂载且可读写", "scanner.input_directory")
    try:
        check_output_directory(cfg)
    except ValueError as error:
        raise SettingsError(str(error), "summarizer.path.output_directory") from error
    if not cfg.translator.auto_download:
        if not cfg.translator.model_dir.is_dir() or not os.access(cfg.translator.model_dir, os.R_OK | os.X_OK):
            raise SettingsError("关闭自动下载时必须提供可读的模型目录", "translator.model_dir")
    else:
        path = cfg.translator.model_dir
        while not path.exists() and path.parent != path:
            path = path.parent
        if not path.is_dir() or not os.access(path, os.W_OK | os.X_OK):
            raise SettingsError("模型目录不可写或无法创建", "translator.model_dir")


def check_paths(previous, cfg, *, running=None):
    """Web 只能在已有挂载范围内改路径，避免误把系统、配置卷或旧产物当成输入。"""
    root = cfg.scanner.input_directory.resolve()
    models = cfg.translator.model_dir.resolve()
    protected = (Path("config").resolve(), models)
    if root == Path(root.anchor) or any(root.is_relative_to(path) or path.is_relative_to(root) for path in protected):
        raise SettingsError("扫描目录不能与配置或模型目录重叠", "scanner.input_directory")
    old_root = previous.scanner.input_directory if previous else None
    media_roots = [Path("/media")]
    model_roots = [Path("/app/models")]
    if old_root:
        media_roots.append(old_root.resolve())
    if previous:
        model_roots.append(previous.translator.model_dir.resolve())
    if not any(root.is_relative_to(path) for path in media_roots):
        raise SettingsError("扫描目录须在 /media 或原扫描目录内，请检查挂载", "scanner.input_directory")
    if not any(models.is_relative_to(path) for path in model_roots):
        raise SettingsError("模型目录须在 /app/models 或原模型目录内", "translator.model_dir")

    key = "summarizer.path.output_folder_pattern"

    def output(c):
        if c and c.summarizer.move_files and c.scanner.input_directory:
            pattern = c.summarizer.path.output_folder_pattern
            try:
                prefix = output_scope(c.scanner.input_directory.resolve(), c)
            except ValueError as error:
                if c is previous and c is not cfg:
                    return None  # 允许修复原文件中不能解析的模板。
                raise SettingsError("请检查输出目录模板中的花括号", key) from error
            if prefix:
                return prefix.resolve()
            if c is cfg and Path(pattern).is_absolute():
                raise SettingsError("绝对输出路径必须包含固定的媒体目录", key)
        return None

    old, new = output(previous), output(cfg)
    allowed = [*media_roots, old]
    if cfg.summarizer.path.output_directory:
        allowed.append(Path("/output"))
    if new and (root.is_relative_to(new) or any(new.is_relative_to(path) or path.is_relative_to(new) for path in protected)
                or not any(new.is_relative_to(path) for path in allowed if path)):
        field = "summarizer.path.output_directory" if cfg.summarizer.path.output_directory else key
        raise SettingsError("输出目录须在 /output 或媒体挂载内，不能包含输入、配置或模型目录", field)
    for old_cfg, prefix, may_create in ((previous, old, False), (running, output(running), True)):
        if not prefix or prefix == new:
            continue
        if root.is_relative_to(prefix) and root != old_cfg.scanner.input_directory.resolve():
            raise SettingsError("扫描目录不能改到原输出目录内", "scanner.input_directory")
        if prefix.is_relative_to(root) and (may_create or prefix.is_dir()) and not (new and prefix.is_relative_to(new)):
            ignored = [r for r in cfg.scanner.ignored_folder_name_pattern if r != r"^\."]
            if not any(re.match(rule, part) for rule in ignored for part in prefix.relative_to(root).parts):
                raise SettingsError("原输出目录仍在扫描范围内，请先将它加入忽略目录，防止重复整理或清理", key)
