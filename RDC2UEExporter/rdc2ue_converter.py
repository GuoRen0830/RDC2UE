#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RDC2UE converter 统一入口。

本文件只负责按 platform 分发到具体后端：
- pc     -> rdc2ue_converter_pc.py
- mobile -> rdc2ue_converter_mobile.py
"""

from typing import Any, Dict, Optional

try:
    from .rdc2ue_module_loader import ensure_module_dir, load_sibling_module, reload_module_safely
except Exception:  # standalone / RenderDoc 顶层 reload
    from rdc2ue_module_loader import ensure_module_dir, load_sibling_module, reload_module_safely

_MODULE_DIR = ensure_module_dir(__file__)
_COMMON = load_sibling_module(
    __file__,
    "rdc2ue_converter_common",
    caller_package=__package__,
    required_names=("DEFAULT_DATA_TEXTURE_WIDTH",),
)
DEFAULT_DATA_TEXTURE_WIDTH = getattr(_COMMON, "DEFAULT_DATA_TEXTURE_WIDTH", 8192)


# =============================================================================
# 1. Backend registry / loading
# =============================================================================

_BACKEND_BY_PLATFORM = {
    "pc": "rdc2ue_converter_pc",
    "mobile": "rdc2ue_converter_mobile",
}
_BACKEND_CACHE: Dict[str, Any] = {}
_RELOAD_BACKENDS_ON_FIRST_USE = True


def _normalize_platform(platform: str) -> str:
    return str(platform or "pc").strip().lower()


def _import_backend(module_basename: str):
    """加载同目录 converter 后端，兼容包导入和普通脚本导入。"""
    return load_sibling_module(__file__, module_basename, caller_package=__package__)


def _load_backend(platform: str):
    """按平台加载后端；router 被 reload 后，首次使用会同步 reload 后端一次。"""
    global _RELOAD_BACKENDS_ON_FIRST_USE

    platform = _normalize_platform(platform)
    module_basename = _BACKEND_BY_PLATFORM.get(platform)
    if not module_basename:
        raise ValueError("Unknown converter platform: {}".format(platform))

    if platform not in _BACKEND_CACHE:
        module = _import_backend(module_basename)
        if _RELOAD_BACKENDS_ON_FIRST_USE:
            module = reload_module_safely(module)
        _BACKEND_CACHE[platform] = module

    if len(_BACKEND_CACHE) >= len(_BACKEND_BY_PLATFORM):
        _RELOAD_BACKENDS_ON_FIRST_USE = False

    return _BACKEND_CACHE[platform]


def get_backend(platform: str):
    """返回指定平台 converter 后端模块。"""
    return _load_backend(platform)


# =============================================================================
# 2. Debug helpers / pipeline inspection
# =============================================================================


def create_convert_context(
    input_path: str,
    output_dir: Optional[str],
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
    platform: str = "pc",
):
    """创建指定平台的转换上下文。主要用于 standalone 调试。"""
    converter = get_backend(platform)
    return converter.create_convert_context(input_path, output_dir, data_width)


def pipeline_passes(platform: str = "pc", include_write: bool = False):
    """返回指定平台的 converter pipeline pass 列表。"""
    converter = get_backend(platform)
    return converter.pipeline_passes(include_write=include_write)


# =============================================================================
# 3. Stable conversion entries
# =============================================================================


def convert_pc_hlsl_file(
    input_hlsl_path: str,
    output_dir: Optional[str] = None,
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
) -> Dict[str, Any]:
    """显式运行 PC converter。"""
    converter = _load_backend("pc")
    return converter.convert_pc_hlsl_file(input_hlsl_path, output_dir, data_width)


def convert_mobile_hlsl_file(
    input_hlsl_path: str,
    output_dir: Optional[str] = None,
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
) -> Dict[str, Any]:
    """显式运行 Mobile converter。"""
    converter = _load_backend("mobile")
    return converter.convert_mobile_hlsl_file(input_hlsl_path, output_dir, data_width)


def convert_shader(
    input_path: str,
    output_dir: Optional[str] = None,
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
    platform: str = "pc",
) -> Dict[str, Any]:
    """统一 converter 入口；默认仍等价于 PC converter。"""
    return convert_hlsl_file(input_path, output_dir, data_width, platform=platform)


def convert_hlsl_file(
    input_hlsl_path: str,
    output_dir: Optional[str] = None,
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
    platform: str = "pc",
) -> Dict[str, Any]:
    """Exporter 稳定入口。platform 由 settings 顶层字段显式传入。"""
    platform = _normalize_platform(platform)
    if platform == "mobile":
        return convert_mobile_hlsl_file(input_hlsl_path, output_dir, data_width)
    if platform == "pc":
        return convert_pc_hlsl_file(input_hlsl_path, output_dir, data_width)
    raise ValueError("Unknown converter platform: {}".format(platform))
