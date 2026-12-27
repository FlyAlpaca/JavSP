import logging
import threading

from PIL import Image

from javsp.cropper.interface import DefaultCropper, get_bound_box_by_face

logger = logging.getLogger(__name__)
_INFERENCE_LOCK = threading.Lock()


class SlimefaceCropper:
    def crop(self, fanart: Image.Image, ratio: float | None = None) -> Image.Image:
        if ratio is None:
            ratio = 1.42
        try:
            # 仅在选用该引擎时加载可选依赖。
            from slimeface import detectRGB

            with _INFERENCE_LOCK:
                bbox_confs = detectRGB(fanart.width, fanart.height, fanart.convert("RGB").tobytes())
            if bbox_confs:
                face = max(bbox_confs, key=lambda box: box[4])[:-1]
                poster_box = get_bound_box_by_face(face, fanart.size, ratio)
                return fanart.crop(poster_box)
        except Exception as error:
            logger.warning("Slimeface 人脸裁剪失败（%s），改用默认裁剪，详情见 DEBUG 日志", type(error).__name__)
            logger.debug("Slimeface 裁剪异常", exc_info=True)
        # 没有检测到人脸也使用默认裁剪；默认裁剪自身失败时交给输出事务处理。
        return DefaultCropper().crop(fanart, ratio)


if __name__ == "__main__":
    from argparse import ArgumentParser

    arg_parser = ArgumentParser(prog="slimeface crop")

    arg_parser.add_argument("-i", "--image", help="path to image to detect")

    args, _ = arg_parser.parse_known_args()

    if args.image is None:
        print("USAGE: slimeface_crop.py -i/--image [path]")
        exit(1)

    input = Image.open(args.image)
    im = SlimefaceCropper().crop(input)
    im.save("output.png")
