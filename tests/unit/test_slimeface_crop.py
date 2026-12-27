"""使用内存图片和检测替身验证 Slimeface 的裁剪与回退。"""

import logging
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from javsp.cropper.slimeface_crop import SlimefaceCropper


@pytest.fixture
def fanart():
    image = Image.new("RGB", (100, 60), "blue")
    image.paste("red", (0, 0, 30, 60))
    return image


@pytest.mark.parametrize("failure", ["import", "inference"])
def test_slimeface_error_warns_and_preserves_traceback(monkeypatch, caplog, fanart, failure):
    detector = Mock(side_effect=RuntimeError("inference failed"))
    module = None if failure == "import" else SimpleNamespace(detectRGB=detector)
    monkeypatch.setitem(sys.modules, "slimeface", module)
    caplog.set_level(logging.DEBUG, logger="javsp.cropper.slimeface_crop")

    poster = SlimefaceCropper().crop(fanart, ratio=2)

    assert poster == fanart.crop((70, 0, 100, 60))
    expected = ModuleNotFoundError if failure == "import" else RuntimeError
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1 and "默认裁剪" in warnings[0].message
    assert expected.__name__ in warnings[0].message and not warnings[0].exc_info
    assert any(
        record.levelno == logging.DEBUG and record.exc_info and record.exc_info[0] is expected
        for record in caplog.records
    )


@pytest.mark.parametrize("found", [True, False])
def test_highest_confidence_face_or_quiet_default(monkeypatch, caplog, fanart, found):
    boxes = [(80, 0, 10, 10, 0.3), (10, 0, 10, 10, 0.9)] if found else []
    detector = Mock(return_value=boxes)
    monkeypatch.setitem(sys.modules, "slimeface", SimpleNamespace(detectRGB=detector))

    poster = SlimefaceCropper().crop(fanart, ratio=2)

    detector.assert_called_once_with(100, 60, fanart.tobytes())
    assert poster == fanart.crop((0, 0, 30, 60) if found else (70, 0, 100, 60))
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_slimeface_cancellation_propagates(monkeypatch, fanart):
    module = SimpleNamespace(detectRGB=Mock(side_effect=KeyboardInterrupt))
    monkeypatch.setitem(sys.modules, "slimeface", module)
    with pytest.raises(KeyboardInterrupt):
        SlimefaceCropper().crop(fanart)
