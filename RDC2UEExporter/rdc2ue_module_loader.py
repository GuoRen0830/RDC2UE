#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RDC2UE 同目录模块加载工具。"""

import importlib
import importlib.util
import os
import sys
from typing import Iterable, List, Optional


def ensure_module_dir(module_file: str) -> str:
    """把 module_file 所在目录加入 sys.path，并返回该目录。"""
    module_dir = os.path.dirname(os.path.abspath(module_file))
    if module_dir and module_dir not in sys.path:
        sys.path.insert(0, module_dir)
    return module_dir


def sibling_module_path(module_file: str, module_basename: str) -> str:
    """返回与 module_file 同目录的目标模块路径。"""
    return os.path.join(ensure_module_dir(module_file), module_basename + ".py")


def _candidate_module_names(module_basename: str, caller_package: Optional[str]) -> List[str]:
    names: List[str] = []
    if caller_package:
        names.append(caller_package + "." + module_basename)
    names.append(module_basename)
    return names


def _module_matches(module, module_path: str, required_names: Optional[Iterable[str]]) -> bool:
    module_file = getattr(module, "__file__", None)
    if not module_file or os.path.abspath(module_file) != os.path.abspath(module_path):
        return False
    if required_names and not all(hasattr(module, name) for name in required_names):
        return False
    return True


def load_sibling_module(
    module_file: str,
    module_basename: str,
    caller_package: Optional[str] = None,
    required_names: Optional[Iterable[str]] = None,
):
    """稳定加载同目录模块。"""
    module_path = sibling_module_path(module_file, module_basename)
    candidates = _candidate_module_names(module_basename, caller_package)

    for name in candidates:
        try:
            module = importlib.import_module(name)
            if _module_matches(module, module_path, required_names):
                sys.modules[module_basename] = module
                return module
        except Exception:
            pass

    spec_name = candidates[0] if candidates else module_basename
    spec = importlib.util.spec_from_file_location(spec_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError("无法加载同目录模块: {}".format(module_path))

    module = importlib.util.module_from_spec(spec)
    sys.modules[spec_name] = module
    sys.modules[module_basename] = module
    spec.loader.exec_module(module)
    return module


def reload_module_safely(module):
    """尽量 reload 模块；RenderDoc 缓存状态异常时按文件路径重载。"""
    try:
        return importlib.reload(module)
    except Exception:
        module_file = getattr(module, "__file__", None)
        module_name = getattr(module, "__name__", None)
        if not module_file or not module_name or not os.path.isfile(module_file):
            return module

        spec = importlib.util.spec_from_file_location(module_name, module_file)
        if spec is None or spec.loader is None:
            return module

        fresh = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = fresh
        sys.modules[os.path.splitext(os.path.basename(module_file))[0]] = fresh
        spec.loader.exec_module(fresh)
        return fresh
