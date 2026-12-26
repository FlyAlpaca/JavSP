"""用来组织不需要依赖任何自定义类型的功能函数"""

import os
import re
from pathlib import Path

__all__ = ["re_escape", "resource_path", "format_bytes", "strftime_to_minutes", "detect_special_attr"]


_special_chars_map = {i: "\\" + chr(i) for i in b"()[]{}?*+|^$\\."}


def re_escape(s: str) -> str:
    """用来对字符串进行转义，以将转义后的字符串用于构造正则表达式"""
    pattern = s.translate(_special_chars_map)
    return pattern


def resource_path(path: str) -> str:
    """获取随项目发布的运行时资源路径。"""
    return str(Path(__file__).parent.parent / path)


def format_bytes(size: int | float) -> str:
    """按 1024 进位，整数个字节直接显示，换算后保留两位小数。"""
    if isinstance(size, int) and abs(size) < 1024:
        return f"{size} B"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        # 按显示精度判断进位，避免出现 1024.00 KiB。
        if round(abs(size), 2) < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} EiB"


def strftime_to_minutes(s: str) -> int:
    """将HH:MM:SS或MM:SS的时长转换为分钟数返回

    Args:
        s (str): HH:MM:SS or MM:SS

    Returns:
        [int]: 取整后的分钟数
    """
    items = list(map(int, s.split(":")))
    if len(items) == 2:
        minutes = items[0] + round(items[1] / 60)
    elif len(items) == 3:
        minutes = items[0] * 60 + items[1] + round(items[2] / 60)
    else:
        raise ValueError(f"无法将字符串'{s}'转换为分钟")
    return minutes


_PATTERN = re.compile(r"(uncen(sor(ed)?)?([- _\s]*leak(ed)?)?|[无無][码碼](流出|破解))", flags=re.I)


def detect_special_attr(filepath: str, avid: str = None) -> str:
    """通过文件名检测影片是否有特殊属性（内嵌字幕、无码流出/破解）

    Returns:
        [str]: '', 'U', 'C', 'UC'
    """
    result = ""
    base = os.path.splitext(os.path.basename(filepath))[0].upper()
    # 尝试使用正则匹配
    match = _PATTERN.search(base)
    if match:
        result += "U"
    # 尝试匹配-C/-U/-UC后缀的影片
    postfix = base.split("-")[-1]
    if postfix in ("U", "C", "UC", "CH"):
        result += "C" if postfix == "CH" else postfix
    elif avid:
        pattern_str = re.sub(r"[_-]", "[_-]*", avid) + r"(UC|U|C|CH)\b"
        match = re.search(pattern_str, base, flags=re.I)
        if match:
            attr = match.group(1)
            result += "C" if attr.upper() == "CH" else attr
    # 最终格式化
    result = "".join(sorted(set(result), reverse=True))
    return result
