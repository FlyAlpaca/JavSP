"""命名、扫描和清理共用的输出范围。"""

import os
from pathlib import Path
from string import Formatter


def check_output_directory(cfg):
    directory = cfg.summarizer.path.output_directory
    if not cfg.summarizer.move_files or directory is None:
        return
    if not directory.is_dir() or not os.access(directory, os.R_OK | os.W_OK | os.X_OK):
        raise ValueError("请确认输出目录已挂载且可读写")
    output = directory.resolve()
    root = cfg.scanner.input_directory
    if root and root.resolve() != output:
        if root.resolve().is_relative_to(output):
            raise ValueError("输出目录不能包含扫描目录")
        if root.samefile(output):
            raise ValueError("扫描和输出挂载指向同一目录，请将输出目录留空")
    protected = [Path("config").resolve(), cfg.translator.model_dir.resolve()]
    if cfg._config_path:
        protected.append(cfg._config_path.resolve())
    if any(output.is_relative_to(path) or path.is_relative_to(output) for path in protected):
        raise ValueError("输出目录不能与配置或模型路径重叠")


def output_scope(root, cfg):
    """独立输出目录整体保留。与扫描目录相同时仅排除模板的固定前缀。"""
    if not cfg.summarizer.move_files:
        return None
    paths = cfg.summarizer.path
    if paths.output_directory is not None:
        directory = paths.output_directory.resolve()
        if directory != Path(root).resolve():
            return directory
    return output_prefix(root, paths.output_folder_pattern)


def output_prefix(root, pattern):
    # 只保护完整的固定目录组件，不将含字段的组件误当作固定前缀。
    fixed = []
    for component in Path(pattern).parts:
        if any(field is not None for _, field, _, _ in Formatter().parse(component)):
            break
        fixed.append(component.format())
    if not fixed:
        return None
    path = Path(os.path.abspath(root / Path(*fixed)))
    return path if path != Path(path.anchor) else None
