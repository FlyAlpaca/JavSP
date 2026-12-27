"""数据汇总：本地元数据整理、女优别名解析"""

import logging

from javsp.datatype import Movie, MovieInfo
from javsp.func import remove_trail_actor_in_title
from javsp.metadata.actors import ActorMapping
from javsp.workflow.models import CrawlResult

logger = logging.getLogger(__name__)

def resolve_alias(name, aliases, *, normalize_aliases=True):
    """统一展示格式，并按开关解析别名；兼容显式传入的旧字典。"""
    mapping = aliases
    if isinstance(mapping, ActorMapping):
        return mapping.resolve(name, normalize_aliases=normalize_aliases)
    if mapping is None:
        raise ValueError("演员映射未初始化，请先完成启动准备")
    if not normalize_aliases:
        return name
    for fixedName, names in mapping.items():
        if name in names:
            return fixedName
    return name  # 如果找不到别名对应的固定名字，则返回原名


def _has_value(value) -> bool:
    """False 与 0 是有效值，空白文本和空集合仍需补齐。"""
    if isinstance(value, str):
        return bool(value.strip())
    return isinstance(value, (bool, int, float)) or bool(value)


def _merge_info(movie: Movie, all_info: dict[str, MovieInfo], cfg, aliases) -> MovieInfo:
    """整理已复制的本地元数据并记录字段来源。"""
    final_info = MovieInfo(movie)
    field_sources = {}
    attrs = MovieInfo.get_merge_fields()
    candidates = {"cover": [], "big_cover": []}
    for name, data in all_info.items():
        if cfg.summarizer.title.remove_trailing_actor_name:
            data.title = remove_trail_actor_in_title(data.title, data.actress)
        absorbed = []
        for attr in attrs:
            incoming = getattr(data, attr)
            if not _has_value(incoming):
                continue
            # 封面保留全部候选及 URL 来源，字段本身仍取首个有效值。
            if attr in candidates:
                if incoming in candidates[attr]:
                    continue
                candidates[attr].append(incoming)
                final_info._cover_sources.setdefault(incoming, name)
            elif attr in field_sources:
                continue
            if attr not in field_sources:
                setattr(final_info, attr, incoming)
                field_sources[attr] = name
            absorbed.append(attr)
        if absorbed:
            logger.debug(f"从'{name}'中获取了字段: " + " ".join(absorbed))
    # 始终补齐缺少的另一种标识；仅允许在开关开启时更改扫描已有的值。
    source = all_info.get("r18dev")
    if source is not None:
        for attr in ("dvdid", "cid"):
            current, incoming = getattr(movie, attr), getattr(source, attr)
            if _has_value(incoming) and (not _has_value(current) or (cfg.r18dev.respect_source_id and incoming != current)):
                setattr(final_info, attr, incoming)
                field_sources[attr] = "r18dev"

    final_info.covers = candidates["cover"]
    final_info.big_covers = candidates["big_cover"]
    if final_info.genre is None:
        final_info.genre = []
    if movie.hard_sub:
        final_info.genre.append("内嵌字幕")
    if movie.uncensored:
        final_info.genre.append("无码流出/破解")

    # 名称格式始终统一；旧开关仅控制是否将 keyword 别名归到主名。
    if final_info.actress or final_info.actress_pics:
        if aliases is None:
            raise ValueError("演员映射未初始化，请显式传入演员映射")

        def actress_name(name):
            return resolve_alias(name, aliases, normalize_aliases=cfg.r18dev.normalize_actress_name)

        if final_info.actress:
            final_info.actress = list(dict.fromkeys(actress_name(name) for name in final_info.actress))
        if final_info.actress_pics:
            pictures = {}
            for name, url in final_info.actress_pics.items():
                key = actress_name(name)
                if key not in pictures or not pictures[key]:
                    pictures[key] = url
            final_info.actress_pics = pictures

    # 检查是否所有必需的字段都已经获得了值
    missing_keys = [attr for attr in cfg.r18dev.required_keys if not _has_value(getattr(final_info, attr, None))]
    if missing_keys:
        raise ValueError(f"汇总数据失败：必需字段缺失 ({missing_keys})")
    final_info.field_sources = field_sources
    return final_info


class MetadataMerger:
    def __init__(self, cfg, aliases=None, *, runtime=None):
        self.cfg = cfg
        self.aliases = aliases if aliases is not None else (runtime.actor_mapping if runtime else None)

    def merge(self, movie: Movie, result: CrawlResult) -> MovieInfo:
        result.require_data()
        data = {name: info.model_copy(deep=True) for name, info in result.data.items()}
        return _merge_info(movie, data, self.cfg, self.aliases)
