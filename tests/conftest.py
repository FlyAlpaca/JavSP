"""测试仅使用临时数据、本地 HTTP 服务和本地查询替身。"""

import sys

import pytest


@pytest.fixture(autouse=True)
def isolate_cli_arguments(monkeypatch):
    """应用配置只解析测试显式提供的参数，不继承 pytest 自身的参数。"""
    monkeypatch.setattr(sys, "argv", ["javsp"])
