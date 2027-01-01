"""与文件相关的各类功能"""

import ctypes
import logging
import os
import re
import stat
from itertools import chain
from sys import platform

__all__ = [
    "Scanner",
    "get_fmt_size",
    "get_remaining_path_len",
    "replace_illegal_chars",
    "find_subtitle_in_dir",
    "find_matching_subtitles",
]


from javsp.datatype import Movie
from javsp.lib import format_bytes, re_escape
from javsp.publish.paths import output_scope
from javsp.scan.avid import get_cid, get_id, get_id_from_name, guess_av_type, normalize_id
from javsp.workflow.models import ScanResult

logger = logging.getLogger(__name__)


_DISC_MARKER = re.compile(r"(?<![a-z])(?:cd|disc|disk|part)[ ._-]*(\d+)(?:[ ._-]|$)", re.I)


def _video_identity(path: str, cfg) -> tuple[str, bool]:
    """返回影片标识与是否依靠父目录识别，大小分片使用相同规则。"""
    folder, name = os.path.split(path)
    # CD01 既可能被解析成 CD-01，也可能只是分片名。有明确父目录番号时以后者处理。
    stem = os.path.splitext(name)[0].strip()
    cid = get_cid(name)
    # feature-CD1 等通用片名剥离分片号后只剩字母，优先沿用可识别的父目录番号。
    if (cid.isalpha() and cid != stem) or re.fullmatch(
        r"(?:cd|disc|disk|part)[ ._-]*\d+(?:[ ._-]+(?:\d{3,4}p|[248]k))?", stem, re.I
    ):
        parent_id = get_id_from_name(os.path.basename(folder), cfg)
        if parent_id:
            return parent_id, True
    identity = cid or get_id(name, cfg)
    if identity:
        return identity, False
    return get_id(path, cfg), True


def _possible_parent_slice(path: str, siblings: list[str]) -> bool:
    """仅将同目录的分片标记或与正片仅分片位不同的小文件交给整组校验。"""
    folder, name = os.path.split(path)
    stem = os.path.splitext(name)[0].strip().lower()
    for video in siblings:
        if os.path.dirname(video) != folder:
            continue
        if _DISC_MARKER.match(stem) or re.fullmatch(r"(?:(?:cd|disc|disk|part)[ ._-]*)?(?:[a-z]|\d+)", stem):
            return True
        other = os.path.splitext(os.path.basename(video))[0].strip().lower()
        offset = len(os.path.commonprefix((stem, other)))
        left, right = (re.match(r"\s*[a-z\d]\s*(.*)", value[offset:]) for value in (stem, other))
        if left and right and left[1] == right[1]:
            return True
    return False


def _scan_movies(root: str, cfg, result: ScanResult, *, visit=None) -> list[Movie]:
    """获取文件夹内的所有影片的列表（自动探测同一文件夹内的分片）"""
    # 由于实现的限制:
    # 1. 以数字编号最多支持10个分片，字母编号最多支持26个分片
    # 2. 允许分片间的编号有公共的前导符（如编号01, 02, 03），因为求prefix时前导符也会算进去

    # 扫描所有影片文件并获取它们的番号
    dic = {}  # avid: [abspath1, abspath2...]
    small_videos = []
    video_names = {}
    patterns = cfg.scanner.ignored_folder_name_pattern
    ignore_folder_name_pattern = re.compile("|".join(patterns)) if patterns else None
    skip_nfo = cfg.scanner.skip_nfo_dir
    output = output_scope(root, cfg)
    excluded = str(output) if output else None

    def scan_error(error):
        if visit is not None and isinstance(error, (FileNotFoundError, NotADirectoryError)) and error.filename != root:
            return  # 常驻扫描期间，子目录可能被移走或被文件替换。
        logger.debug("无法访问文件夹，终止扫描: %s", error)
        raise error

    for dirpath, dirnames, filenames in os.walk(root, onerror=scan_error):
        # 直接复用本次遍历的目录条目。根目录即使已有 NFO 也照常扫描。
        if skip_nfo and dirpath != root and any(name.lower().endswith(".nfo") for name in chain(filenames, dirnames)):
            dirnames.clear()
            result.skipped.append(dirpath)
            logger.debug("跳过已有NFO的文件夹: %s", dirpath)
            continue

        filtered_dirs = []
        for name in dirnames:
            folder = os.path.join(dirpath, name)
            if folder == excluded or (ignore_folder_name_pattern and ignore_folder_name_pattern.match(name)):
                result.skipped.append(folder)
                continue

            filtered_dirs.append(name)

        dirnames[:] = filtered_dirs

        if visit is not None:
            visit(dirpath, dirnames, filenames)

        videos = []
        for file in filenames:
            ext = os.path.splitext(file)[1].lower()
            if ext in cfg.scanner.filename_extensions:
                fullpath = os.path.join(dirpath, file)
                # 忽略小于指定大小的文件
                if visit is None:
                    filesize = os.path.getsize(fullpath)
                else:
                    try:
                        entry = os.lstat(fullpath)
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    if not stat.S_ISREG(entry.st_mode):
                        continue
                    filesize = entry.st_size
                videos.append(file)
                if filesize < cfg.scanner.minimum_size:
                    small_videos.append(fullpath)
                    continue
                avid, _ = _video_identity(fullpath, cfg)
                if avid:
                    dic.setdefault(avid, []).append(fullpath)
                else:
                    fail = Movie("无法识别番号")
                    fail.files = [fullpath]
                    result.unrecognized.append(fail)
                    logger.error(f"无法提取影片番号: '{fullpath}'")
        if videos:
            video_names[dirpath] = tuple(videos)
    # 多分片影片容易有文件大小低于阈值的子片，进行特殊处理
    has_avid, skipped_files = set(), []
    for path in sorted(small_videos):
        avid, from_parent = _video_identity(path, cfg)
        if avid in dic and (not from_parent or _possible_parent_slice(path, dic[avid])):
            dic[avid].append(path)
            continue
        if avid and not from_parent:
            has_avid.add(os.path.basename(path))
        stem = os.path.splitext(os.path.basename(path))[0].strip()
        part = re.fullmatch(r"(.+)[ ._-](?:[a-z]|\d{1,2})", stem, re.I)
        if (_DISC_MARKER.search(stem) or re.fullmatch(r"[a-z]|\d{1,2}", stem, re.I)
                or (part and (get_cid(part[1]) or get_id(part[1] + ".mp4", cfg)))):
            result.protected_files.append(path)
        skipped_files.append(path)
    # 对于前面忽略的视频生成一个简单的提示
    result.skipped.extend(skipped_files)
    skipped_cnt = len(skipped_files)
    if skipped_cnt > 0:
        if len(has_avid) > 0:
            logger.info(f"跳过了 {', '.join(sorted(has_avid))} 等{skipped_cnt}个小于指定大小的视频文件")
        else:
            logger.info(f"跳过了{skipped_cnt}个小于指定大小的视频文件")
        logger.debug("跳过的视频文件如下:\n" + "\n".join(skipped_files))
    # 检查是否有多部影片对应同一个番号
    non_slice_dup = {}  # avid: [abspath1, abspath2...]
    for avid, files in dic.copy().items():
        # 一一对应的直接略过
        if len(files) == 1:
            continue
        dirs = {os.path.dirname(path) for path in files}
        # 不同位置的多部影片有相同番号时，略过并报错
        if len(dirs) > 1:
            non_slice_dup[avid] = files
            del dic[avid]
            continue
        # 提取分片信息（如果正则替换成功，只会剩下单个小写字符）。相关变量都要使用同样的列表生成顺序
        basenames = [os.path.basename(i) for i in files]
        prefix = os.path.commonprefix(basenames)
        try:
            pattern_expr = re_escape(prefix) + r"\s*([a-z\d])\s*"
            pattern = re.compile(pattern_expr, flags=re.I)
        except re.error:
            logger.debug(f"正则识别影片分片信息时出错: '{pattern_expr}'")
            non_slice_dup[avid] = files
            del dic[avid]
            continue
        remaining = [pattern.sub(r"\1", i).lower() for i in basenames]
        by_slice = {item[0]: path for item, path in zip(remaining, files, strict=True)}
        # 分片号必须唯一，其余后缀必须相同。
        if len(by_slice) != len(files) or len({item[1:] for item in remaining}) != 1:
            logger.debug(f"无法识别分片信息: {prefix=}, {remaining=}")
            non_slice_dup[avid] = files
            del dic[avid]
            continue
        # 影片编号必须从 0/1/a 开始且编号连续
        sorted_slices = sorted(by_slice)
        first, last = sorted_slices[0], sorted_slices[-1]
        if (first not in ("0", "1", "a")) or (ord(last) != (ord(first) + len(sorted_slices) - 1)):
            logger.debug(f"无效的分片起始编号或分片编号不连续: {sorted_slices=}")
            non_slice_dup[avid] = files
            del dic[avid]
            continue
        # 生成最终的分片信息
        dic[avid] = [by_slice[part] for part in sorted_slices]

    # 汇总输出错误提示信息
    msg = ""
    for avid, files in non_slice_dup.items():
        msg += f"{avid}: \n"
        for f in files:
            msg += "  " + os.path.relpath(f, root) + "\n"
    if msg:
        logger.error("下列番号对应多部影片文件且不符合分片规则，已略过整理，请手动处理后重新运行脚本: \n" + msg)
    result.duplicates.update(non_slice_dup)
    # 转换数据的组织格式
    movies: list[Movie] = []
    for avid, files in dic.items():
        src = guess_av_type(avid)
        if src != "cid":
            mov = Movie(avid)
        else:
            mov = Movie(cid=avid)
            # 辅助番号仅从 CID 本体推断，避免将 CD-01 或父目录写成影片的 DVD 编号。
            mov.dvdid = get_id(avid, cfg)
        mov.files = files
        # 一轮内先提交的影片可能已经移走，仍需保留它对原同名字幕的归属。
        mov.subtitle_peers = video_names[os.path.dirname(files[0])]
        mov.data_src = src
        logger.debug(f"影片数据源类型: {avid}: {src}")
        movies.append(mov)
    return movies


class Scanner:
    """扫描结果由每次调用独立持有。"""

    def __init__(self, cfg):
        self.cfg = cfg

    def scan(self, root: str, *, visit=None) -> ScanResult:
        result = ScanResult()
        result.movies = _scan_movies(os.path.abspath(root), self.cfg, result, visit=visit)
        return result


_PARDIR_REPLACE = re.compile(r"\.{2,}")


def replace_illegal_chars(name):
    """将不能用于文件名的字符替换为形近的字符"""
    # 非法字符列表 https://stackoverflow.com/a/31976060/6415337
    if platform == "win32":
        # http://www.unicode.org/Public/security/latest/confusables.txt
        charmap = {
            "<": "❮",
            ">": "❯",
            ":": "：",
            '"': "″",
            "/": "／",
            "\\": "＼",
            "|": "｜",
            "?": "？",
            "*": "꘎",
        }
        for c, rep in charmap.items():
            name = name.replace(c, rep)
    elif platform == "darwin":
        name = name.replace("/", "／")
        name = name.replace(":", "：")
    else:  # 其余都当做Linux处理
        name = name.replace("/", "／")
    # 处理连续多个英文句点.
    if os.pardir in name:
        name = _PARDIR_REPLACE.sub("…", name)
    return name


def is_remote_drive(path: str):
    """判断一个路径是否为远程映射到本地"""
    # TODO: 当前仅支持Windows平台
    if platform != "win32":
        return False
    DRIVE_REMOTE = 0x4
    drive = os.path.splitdrive(os.path.abspath(path))[0] + os.sep
    result = ctypes.windll.kernel32.GetDriveTypeW(drive)
    return result == DRIVE_REMOTE


def get_remaining_path_len(path, cfg):
    """计算当前系统支持的最大路径长度与给定路径长度的差值"""
    # TODO: 支持不同的操作系统
    fullpath = os.path.abspath(path)
    # Windows: If the length exceeds ~256 characters, you will be able to see the path/files
    # via Windows/File Explorer, but may not be able to delete/move/rename these paths/files
    length = len(fullpath.encode("utf-8")) if cfg.summarizer.path.length_by_byte else len(fullpath)
    remaining = cfg.summarizer.path.length_maximum - length
    return remaining


def get_fmt_size(file_or_size) -> str:
    """获取格式化后的文件大小

    Args:
        file_or_size (str or int): 文件路径或者文件大小

    Returns:
        str: e.g. 20.21 MiB
    """
    if isinstance(file_or_size, (int, float)):
        size = file_or_size
    else:
        size = os.path.getsize(file_or_size)
    # 图片日志中的文件大小和速率即使不足 1 KiB 也保留两位小数。
    return format_bytes(float(size))


SUB_EXTENSIONS = (".srt", ".ass")


def find_subtitle_in_dir(folder: str, dvdid: str, *, cfg):
    """在folder内寻找是否有匹配dvdid的字幕（使用归一化匹配，IPZ-380 == ipz380 == ipz00380）"""
    norm_target = normalize_id(dvdid)
    if not norm_target:
        return None
    for dirpath, _, filenames in os.walk(folder):
        for file in filenames:
            basename, ext = os.path.splitext(file)
            if ext in SUB_EXTENSIONS:
                match_id = get_id(basename, cfg)
                if match_id and normalize_id(match_id) == norm_target:
                    return os.path.join(dirpath, file)
    return None


def find_matching_subtitles(video_path: str) -> list[str]:
    """在视频文件同目录下查找与视频文件同名的字幕文件"""
    dir = os.path.dirname(video_path)
    basename = os.path.splitext(os.path.basename(video_path))[0]
    subtitles = []
    for ext in SUB_EXTENSIONS:
        sub_path = os.path.join(dir, basename + ext)
        if os.path.exists(sub_path):
            subtitles.append(sub_path)
    return subtitles
