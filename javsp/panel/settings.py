"""管理页面、写入白名单与运行时配置切换共用同一份字段定义。"""

from javsp.config import Cfg, MovieInfoField, validate_config_data

# 分组决定表单中的顺序。可选的裁剪引擎在界面中表现为单个选择框。
GROUPS = {
    "运行与扫描": {
        "service.mode": "运行方式",
        "service.scan_interval": "定时扫描间隔",
        "scanner.input_directory": "扫描目录",
        "summarizer.path.output_directory": "输出目录",
        "scanner.minimum_size": "最小影片大小",
        "scanner.skip_nfo_dir": "跳过已有 NFO 的目录",
        "scanner.filename_extensions": "影片格式",
        "scanner.ignored_folder_name_pattern": "忽略目录的正则表达式",
        "scanner.ignored_id_pattern": "识别番号前忽略的正则表达式",
    },
    "整理与命名": {
        "summarizer.move_files": "整理方式",
        "summarizer.path.hard_link": "硬链接",
        "summarizer.match_subtitles": "匹配本地字幕",
        "summarizer.path.output_folder_pattern": "输出目录模板",
        "summarizer.path.basename_pattern": "影片文件名",
        "summarizer.path.max_actress_count": "路径中最多显示的演员数",
        "summarizer.path.length_maximum": "完整路径长度上限",
        "summarizer.path.length_by_byte": "按字节计算路径长度",
        "summarizer.filemove_log": "记录文件移动详情",
    },
    "元数据与 NFO": {
        "r18dev.update_interval": "数据库更新周期",
        "r18dev.required_keys": "必要元数据字段",
        "r18dev.normalize_actress_name": "将演员别名归到主名",
        "r18dev.respect_source_id": "使用数据库正式番号",
        "summarizer.title.remove_trailing_actor_name": "移除标题末尾的演员名",
        "summarizer.nfo.basename_pattern": "NFO 文件名",
        "summarizer.nfo.title_pattern": "媒体库标题",
        "summarizer.nfo.custom_genres_fields": "自定义分类",
        "summarizer.nfo.custom_tags_fields": "自定义标签",
    },
    "图片处理": {
        "summarizer.cover.highres": "优先下载高清封面",
        "summarizer.cover.add_label": "海报添加字幕等标记",
        "summarizer.cover.basename_pattern": "海报文件名",
        "summarizer.fanart.basename_pattern": "横版封面文件名",
        "summarizer.extra_fanarts.enabled": "下载剧照",
        "summarizer.extra_fanarts.scrap_interval": "剧照下载间隔",
        "summarizer.cover.crop.engine": "智能裁剪引擎",
        "summarizer.cover.crop.on_id_pattern": "智能裁剪匹配规则",
    },
    "本地翻译": {
        "translator.model": "翻译模型",
        "translator.model_dir": "模型目录",
        "translator.auto_download": "自动下载模型",
    },
    "网络与性能": {
        "concurrency.movies": "影片并发数",
        "concurrency.images": "图片下载并发数",
        "network.proxy_server": "代理服务器",
        "network.timeout": "图片请求超时",
        "network.retry": "封面最大尝试次数",
    },
    "缺省文本": {
        "summarizer.default.title": "未知标题",
        "summarizer.default.actress": "未知演员",
        "summarizer.default.series": "未知系列",
        "summarizer.default.director": "未知导演",
        "summarizer.default.producer": "未知制作商",
        "summarizer.default.publisher": "未知发行商",
        "summarizer.censor_options_representation": "打码情况",
    },
    "模型运行参数": {
        "translator.runtime.threads": "推理线程数",
        "translator.runtime.threads_batch": "批处理线程数",
        "translator.runtime.ctx_size": "上下文长度",
        "translator.runtime.batch_size": "批处理大小",
        "translator.runtime.ubatch_size": "微批处理大小",
        "translator.runtime.parallel": "并行翻译数",
        "translator.runtime.n_gpu_layers": "GPU 卸载层数",
        "translator.runtime.startup_timeout": "模型启动超时（秒）",
    },
    "翻译生成参数": {
        "translator.generation.temperature": "随机性",
        "translator.generation.top_p": "核采样概率",
        "translator.generation.top_k": "候选数量",
        "translator.generation.repeat_penalty": "重复惩罚",
        "translator.generation.max_tokens": "最大生成长度",
        "translator.generation.timeout": "单次翻译超时（秒）",
    },
    "系统": {
        "web.port": "Web 端口",
        "other.debug": "调试日志",
    },
}
LABELS = {k: v for section in GROUPS.values() for k, v in section.items()}
PROXY = "network.proxy_server"
ENGINE = "summarizer.cover.crop.engine"
LIVE = {"other.debug", "service.scan_interval"}
RESTART = {"service.mode", "scanner.input_directory"}
RESCAN = {k for k in LABELS if k.startswith("scanner.") and k not in RESTART} | {
    "summarizer.path.output_directory", "summarizer.move_files", "summarizer.path.hard_link",
    "summarizer.match_subtitles", "summarizer.path.output_folder_pattern",
}
RESOURCES = {k for k in LABELS if k.startswith("translator.runtime.")} | {
    PROXY, "r18dev.update_interval", "translator.model", "translator.model_dir", "translator.auto_download",
}


def timing(key):
    if key == "web.port":
        return "重启容器"
    if key in RESTART:
        return "重启整理服务"
    if key in LIVE:
        return "立即生效"
    if key in RESCAN:
        return "下次扫描"
    if key in RESOURCES:
        return "下次准备资源"
    return "下一批次"


def read(data, key, missing=None):
    for part in key.split("."):
        if not isinstance(data, dict) or part not in data:
            return missing
        data = data[part]
    return data


def values(cfg: Cfg, *, public=True):
    data = cfg.model_dump(mode="json")
    result = {key: read(data, key) for key in LABELS}
    result[ENGINE] = read(data, ENGINE + ".name")
    if public:
        result[PROXY] = bool(cfg.network.proxy_server)
    return result


def changed(before, after):
    left, right = values(before, public=False), values(after, public=False)
    return {key for key in LABELS if left[key] != right[key]}


def schema():
    defaults = values(validate_config_data({}))
    return {
        "groups": GROUPS,
        "defaults": defaults,
        "timing": {key: timing(key) for key in LABELS},
        "metadata": list(MovieInfoField),
    }
