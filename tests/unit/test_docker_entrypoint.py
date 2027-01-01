"""在临时目录模拟容器的命令查找，避免真实启动整理或下载。"""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(os.name != "posix", reason="Docker 入口使用 POSIX shell")
@pytest.mark.parametrize(("arguments", "expected"), [
    ([], ["python", "-m", "javsp.panel"]),
    (["-c", "/custom/my config.yaml", "--oweb.port", "8081"],
     ["python", "-m", "javsp.panel", "-c", "/custom/my config.yaml", "--oweb.port", "8081"]),
    (["cli", "--oservice.mode", "batch"], ["javsp", "--oservice.mode", "batch"]),
])
def test_entrypoint_selects_frontend_preserves_arguments_and_exit_code(tmp_path, arguments, expected):
    app = tmp_path / "app"
    scripts = app / ".venv/bin"
    scripts.mkdir(parents=True)
    (app / "config").mkdir()
    (app / "config_default.yml").write_text("{}", encoding="utf-8")
    for name in ("python", "javsp"):
        command = scripts / name
        command.write_text('#!/bin/sh\nprintf "%s\\n" "${0##*/}" "$@"\nexit 17\n', encoding="utf-8")
        command.chmod(0o700)
    entry = (ROOT / "docker/entrypoint.sh").read_text(encoding="utf-8")
    # 将镜像绝对路径映射到临时目录，检查脚本确实恢复了被覆盖的 PATH。
    result = subprocess.run(["/bin/sh", "-c", entry.replace("/app/", str(app) + "/"), "entrypoint", *arguments],
                            cwd=app, env={"PATH": "/usr/bin:/bin"}, text=True, capture_output=True, timeout=5)
    assert result.returncode == 17, result.stderr
    assert result.stdout.splitlines() == expected
    assert not (app / "config/config.yml").exists()
