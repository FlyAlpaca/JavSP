"""处理本地图片的相关功能"""

import logging
from enum import Enum

from PIL import Image, ImageOps

__all__ = ["valid_pic", "get_pic_size", "checked_pic_size", "add_label_to_poster", "LabelPosition"]

logger = logging.getLogger(__name__)


def valid_pic(pic_path):
    """检查图片文件是否完整"""
    return checked_pic_size(pic_path) is not None


def checked_pic_size(pic_path) -> tuple[int, int] | None:
    """一次解码完成图片校验和尺寸读取。"""
    try:
        return get_pic_size(pic_path)
    except Exception as e:
        logger.debug(e, exc_info=True)
        return None


# 位置枚举
class LabelPosition(Enum):
    """水印位置枚举"""

    TOP_LEFT = 1
    TOP_RIGHT = 2
    BOTTOM_LEFT = 3
    BOTTOM_RIGHT = 4


def add_label_to_poster(poster: Image.Image, mark_pic_file: Image.Image, pos: LabelPosition) -> Image.Image:
    """向poster中添加标签(水印)"""
    mark_img = mark_pic_file.convert("RGBA")
    r, g, b, a = mark_img.split()
    # 计算水印位置
    if pos == LabelPosition.TOP_LEFT:
        box = (0, 0)
    elif pos == LabelPosition.TOP_RIGHT:
        box = (poster.size[0] - mark_img.size[0], 0)
    elif pos == LabelPosition.BOTTOM_LEFT:
        box = (0, poster.size[1] - mark_img.size[1])
    elif pos == LabelPosition.BOTTOM_RIGHT:
        box = (poster.size[0] - mark_img.size[0], poster.size[1] - mark_img.size[1])
    poster.paste(mark_img, box=box, mask=a)
    return poster


def get_pic_size(pic_path):
    """获取图片文件的分辨率"""
    with Image.open(pic_path) as image:
        ImageOps.exif_transpose(image, in_place=True)
        return image.size
