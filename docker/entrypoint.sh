#!/bin/sh
set -e

# 运行时传入的 PATH 可能覆盖镜像 ENV，启动前恢复应用和 llama.cpp 命令目录。
export PATH="/app/.venv/bin:/opt/llama:$PATH"

# 旧的定时任务可显式选择直接运行，保留原 CLI 参数和退出码。
if [ "${1:-}" = cli ]; then
    shift
    exec javsp "$@"
fi

# 首次启动由管理页面确认配置。仅已有用户文件时自动整理。
exec python -m javsp.panel "$@"
