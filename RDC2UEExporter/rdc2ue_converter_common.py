#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RDC2UE converter 公共工具。"""

import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

try:
    from .rdc2ue_module_loader import ensure_module_dir as _ensure_module_dir
    from .rdc2ue_module_loader import load_sibling_module as _load_sibling_module
except Exception:  # standalone / RenderDoc 顶层 reload
    from rdc2ue_module_loader import ensure_module_dir as _ensure_module_dir
    from rdc2ue_module_loader import load_sibling_module as _load_sibling_module

LAYOUT_LIST_KEYS = (
    "cb",
    "buffers",
    "textures",
    "samplers",
    "varyings",
    "systems",
    "fallbacks",
)

LAYOUT_DICT_KEYS = (
    "flags",
)


OUTPUT_HLSL_FILENAME = "ue_custom_shader.hlsl"
LAYOUT_JSON_FILENAME = "ue_custom_layout.json"
DEFAULT_DATA_TEXTURE_WIDTH = 8192



# =============================================================================
# 基础文件与文本工具
# =============================================================================


def read_text(path: Union[str, os.PathLike]) -> str:
    """读取 UTF-8/UTF-8-BOM 文本。"""
    return Path(path).read_text(encoding="utf-8-sig")


def write_text(path: Union[str, os.PathLike], text: str) -> None:
    """写 UTF-8 文本，兼容 RenderDoc 内置 Python。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), "w", encoding="utf-8", newline="\n") as file:
        file.write(text)


def write_json(path: Union[str, os.PathLike], payload: Any) -> None:
    """稳定写 JSON 文件。"""
    write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def make_converter_output_paths(output_dir: Union[str, os.PathLike]) -> tuple:
    """返回 converter 统一输出路径：ue_custom_shader.hlsl / ue_custom_layout.json。"""
    output_path = Path(output_dir)
    return output_path / OUTPUT_HLSL_FILENAME, output_path / LAYOUT_JSON_FILENAME


def ensure_local_module_dir(module_file: str) -> str:
    """把当前模块目录加入 sys.path，兼容 RenderDoc 单模块 reload。"""
    return _ensure_module_dir(module_file)


def load_sibling_module(module_file: str, module_basename: str):
    """稳定加载同目录模块；保留旧函数名，实际走统一 loader。"""
    return _load_sibling_module(
        module_file,
        module_basename,
        caller_package=__package__,
    )


def resolve_output_dir(
    input_path: Union[str, os.PathLike],
    output_dir: Optional[Union[str, os.PathLike]],
    default_suffix: str,
) -> Tuple[Path, Path]:
    """统一解析 converter 输入文件和输出目录。"""
    input_file = Path(os.path.abspath(os.path.normpath(os.fspath(input_path))))
    output_path = (
        Path(os.path.abspath(os.path.normpath(os.fspath(output_dir))))
        if output_dir
        else input_file.with_name(input_file.stem + default_suffix)
    )
    output_path.mkdir(parents=True, exist_ok=True)
    return input_file, output_path


def write_converter_outputs(
    output_dir: Union[str, os.PathLike],
    final_hlsl: str,
    layout: Dict[str, Any],
    layout_filter: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Tuple[Path, Path]:
    """统一写 converter 输出的 HLSL 和 layout。"""
    hlsl_path, layout_path = make_converter_output_paths(output_dir)
    write_text(hlsl_path, final_hlsl)
    write_json(layout_path, layout_filter(layout) if layout_filter else layout)
    return hlsl_path, layout_path


def merge_warnings(*groups: Optional[Iterable[Any]]) -> List[Any]:
    """按传入顺序合并 warnings，忽略 None。"""
    result: List[Any] = []
    for group in groups:
        if not group:
            continue
        result.extend(list(group))
    return result


def make_converter_result(
    hlsl_path: Union[str, os.PathLike],
    layout_path: Union[str, os.PathLike],
    layout: Dict[str, Any],
    warnings: Optional[Iterable[Any]] = None,
) -> Dict[str, Any]:
    """统一 converter 返回结构。"""
    return {
        "hlslPath": str(hlsl_path),
        "layoutPath": str(layout_path),
        "layout": layout,
        "warnings": list(warnings or []),
    }



# =============================================================================
# Converter pipeline 公共骨架
# =============================================================================

class ConverterContextBase(object):
    """PC/Mobile converter 共用上下文基类。"""

    def __init__(
        self,
        input_path: Union[str, os.PathLike],
        output_dir: Optional[Union[str, os.PathLike]],
        data_width: int,
        default_output_suffix: str,
    ) -> None:
        if int(data_width) <= 0:
            raise ValueError("data_width must be greater than zero")

        self.input_file, self.output_path = resolve_output_dir(
            input_path,
            output_dir,
            default_output_suffix,
        )
        self.data_width = int(data_width)

        self.source: str = ""
        self.final_hlsl: str = ""
        self.layout: Dict[str, Any] = {}
        self.hlsl_path: Optional[Path] = None
        self.layout_path: Optional[Path] = None


def _normalize_pipeline_item(item: Any) -> Tuple[str, Callable[[Any], None]]:
    """把 pass 描述统一为 (name, func)。"""
    if isinstance(item, tuple):
        if len(item) != 2:
            raise ValueError("pipeline pass tuple must be (name, func)")
        name, func = item
        return str(name), func
    name = getattr(item, "__name__", item.__class__.__name__)
    return str(name), item


def run_converter_pipeline(ctx: Any, passes: Sequence[Any]) -> Any:
    """按顺序执行 converter pass。"""
    ctx.pipeline_passes = []
    for item in passes:
        name, func = _normalize_pipeline_item(item)
        ctx.current_pass = name
        ctx.pipeline_passes.append(name)
        func(ctx)
    ctx.current_pass = None
    return ctx


def collect_context_warnings(ctx: Any, warning_attrs: Sequence[str]) -> List[Any]:
    """按字段名从上下文中收集 warnings。"""
    groups = []
    for attr in warning_attrs:
        groups.append(getattr(ctx, attr, []))
    return merge_warnings(*groups)


def write_context_outputs(
    ctx: Any,
    layout_filter: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Tuple[Path, Path]:
    """根据 ctx.output_path 写出最终 HLSL/layout。"""
    ctx.hlsl_path, ctx.layout_path = write_converter_outputs(
        ctx.output_path,
        ctx.final_hlsl,
        ctx.layout,
        layout_filter=layout_filter,
    )
    return ctx.hlsl_path, ctx.layout_path


def make_context_result(ctx: Any, warning_attrs: Sequence[str] = ()) -> Dict[str, Any]:
    """根据上下文生成 converter 返回结构。"""
    return make_converter_result(
        ctx.hlsl_path,
        ctx.layout_path,
        ctx.layout,
        collect_context_warnings(ctx, warning_attrs),
    )


def execute_converter_backend(
    ctx: Any,
    passes: Sequence[Any],
    *,
    warning_attrs: Sequence[str] = (),
    layout_filter: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """执行后端 pass、统一写输出，并返回 converter result。"""
    run_converter_pipeline(ctx, passes)
    write_context_outputs(ctx, layout_filter=layout_filter)
    return make_context_result(ctx, warning_attrs)

# =============================================================================
# HLSL 文本扫描与基础字符串工具
# =============================================================================

def mask_comments(text: str) -> str:
    """用空格遮掉 HLSL 注释，保留原字符索引位置。"""
    result = list(text)
    i = 0

    while i < len(text):
        next_ch = text[i + 1] if i + 1 < len(text) else ""

        if text[i] == "/" and next_ch == "/":
            result[i] = result[i + 1] = " "
            i += 2
            while i < len(text) and text[i] != "\n":
                result[i] = " "
                i += 1
            continue

        if text[i] == "/" and next_ch == "*":
            result[i] = result[i + 1] = " "
            i += 2
            while i < len(text):
                if text[i] == "*" and i + 1 < len(text) and text[i + 1] == "/":
                    result[i] = result[i + 1] = " "
                    i += 2
                    break
                if text[i] != "\n":
                    result[i] = " "
                i += 1
            continue

        i += 1

    return "".join(result)


def find_matching(text: str, open_pos: int, open_char: str, close_char: str) -> int:
    """查找与 open_pos 匹配的闭合字符。"""
    depth = 0

    for i in range(open_pos, len(text)):
        if text[i] == open_char:
            depth += 1
        elif text[i] == close_char:
            depth -= 1
            if depth == 0:
                return i

    raise ValueError("No matching {!r} found".format(close_char))


def split_top_level(text: str) -> List[str]:
    """按顶层逗号拆分参数；会把 < > 当模板括号处理。"""
    result: List[str] = []
    start = 0
    round_depth = 0
    square_depth = 0
    angle_depth = 0

    for i, ch in enumerate(text):
        if ch == "(":
            round_depth += 1
        elif ch == ")":
            round_depth -= 1
        elif ch == "[":
            square_depth += 1
        elif ch == "]":
            square_depth -= 1
        elif ch == "<":
            angle_depth += 1
        elif ch == ">":
            angle_depth = max(0, angle_depth - 1)
        elif ch == "," and round_depth == square_depth == angle_depth == 0:
            result.append(text[start:i].strip())
            start = i + 1

    tail = text[start:].strip()
    if tail:
        result.append(tail)

    return result


def split_top_level_no_angle(text: str) -> List[str]:
    """按顶层逗号拆分普通表达式；不把 < > 当模板括号。"""
    result: List[str] = []
    start = 0
    round_depth = 0
    square_depth = 0

    for i, ch in enumerate(text):
        if ch == "(":
            round_depth += 1
        elif ch == ")":
            round_depth -= 1
        elif ch == "[":
            square_depth += 1
        elif ch == "]":
            square_depth -= 1
        elif ch == "," and round_depth == square_depth == 0:
            result.append(text[start:i].strip())
            start = i + 1

    tail = text[start:].strip()
    if tail:
        result.append(tail)

    return result


def replace_token(text: str, old: str, new: str) -> str:
    """按标识符边界替换 token。"""
    return re.sub(r"\b{}\b".format(re.escape(old)), new, text)


def remove_outer_indent(body: str) -> str:
    """移除代码块公共缩进。"""
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()

    indents = [len(line) - len(line.lstrip()) for line in lines if line.strip()]
    if indents:
        indent = min(indents)
        lines = [line[indent:] for line in lines]

    return "\n".join(lines)


def build_rgba8_decode_macros(comment: str) -> List[str]:
    """生成 RGBA8 raw-byte 解码宏。"""
    return [
        comment,
        (
            "#define RDC_LOAD_RGBA8_U32(TEX, X, Y) "
            "(((uint)round(saturate((TEX).Load(int3((X), (Y), 0)).r) * 255.0)) | "
            "(((uint)round(saturate((TEX).Load(int3((X), (Y), 0)).g) * 255.0)) << 8) | "
            "(((uint)round(saturate((TEX).Load(int3((X), (Y), 0)).b) * 255.0)) << 16) | "
            "(((uint)round(saturate((TEX).Load(int3((X), (Y), 0)).a) * 255.0)) << 24))"
        ),
    ]


def build_cbdata_load_macros() -> List[str]:
    """生成 CBData 读取宏。float 用 asfloat，uint/int 保留原始位模式。"""
    return [
        "#define RDC_LOAD_CB_U32(ROW, PIXEL_X) RDC_LOAD_RGBA8_U32(CBData, (PIXEL_X), (ROW))",
        "#define RDC_LOAD_CB_SCALAR(ROW, PIXEL_X) asfloat(RDC_LOAD_CB_U32((ROW), (PIXEL_X)))",
        (
            "#define RDC_LOAD_CB(ROW, INDEX) float4("
            "RDC_LOAD_CB_SCALAR((ROW), (INDEX) * 4 + 0), "
            "RDC_LOAD_CB_SCALAR((ROW), (INDEX) * 4 + 1), "
            "RDC_LOAD_CB_SCALAR((ROW), (INDEX) * 4 + 2), "
            "RDC_LOAD_CB_SCALAR((ROW), (INDEX) * 4 + 3))"
        ),
        (
            "#define RDC_LOAD_CB_UINT(ROW, INDEX) uint4("
            "RDC_LOAD_CB_U32((ROW), (INDEX) * 4 + 0), "
            "RDC_LOAD_CB_U32((ROW), (INDEX) * 4 + 1), "
            "RDC_LOAD_CB_U32((ROW), (INDEX) * 4 + 2), "
            "RDC_LOAD_CB_U32((ROW), (INDEX) * 4 + 3))"
        ),
        (
            "#define RDC_LOAD_CB_INT(ROW, INDEX) int4("
            "asint(RDC_LOAD_CB_U32((ROW), (INDEX) * 4 + 0)), "
            "asint(RDC_LOAD_CB_U32((ROW), (INDEX) * 4 + 1)), "
            "asint(RDC_LOAD_CB_U32((ROW), (INDEX) * 4 + 2)), "
            "asint(RDC_LOAD_CB_U32((ROW), (INDEX) * 4 + 3)))"
        ),
    ]



# =============================================================================
# HLSL 类型、分量与 varying 工具
# =============================================================================

COMPONENT_INDEX = {
    "x": 0, "r": 0,
    "y": 1, "g": 1,
    "z": 2, "b": 2,
    "w": 3, "a": 3,
}
COMPONENT_NAMES = "xyzw"


# =============================================================================
# HLSL 类型、语义与 varying 工具
# =============================================================================

def parse_hlsl_type(type_name: Optional[str]) -> Optional[Tuple[str, int]]:
    """解析 float4 / uint / bool2 这类基础 HLSL 类型。"""
    text = "".join(str(type_name or "").split())
    match = re.fullmatch(r"(float|half|double|int|uint|bool)([1-4])?", text)
    if not match:
        return None
    return match.group(1), int(match.group(2) or "1")


def parse_type_components(type_name: Optional[str], default: int = 4) -> int:
    """返回 HLSL 基础类型分量数；未知类型按 default。"""
    info = parse_hlsl_type(type_name)
    return int(info[1]) if info else int(default)


def scalar_base_type(type_name: Optional[str], default: str = "float") -> str:
    """返回 HLSL 基础类型标量类型；未知类型按 default。"""
    info = parse_hlsl_type(type_name)
    return str(info[0]) if info else default


def zero_value(type_name: Optional[str], unknown: str = "0") -> str:
    """生成基础 HLSL 类型的零值。"""
    info = parse_hlsl_type(type_name)
    if not info:
        return unknown

    base, count = info
    scalar = "false" if base == "bool" else "0u" if base == "uint" else "0" if base == "int" else "0.0"
    if count == 1:
        return scalar
    return "{}{}({})".format(base, count, ", ".join([scalar] * count))


def resource_value_type(element_type: Optional[str]) -> str:
    """返回资源读取值类型，未知按 float4。"""
    info = parse_hlsl_type(element_type or "float4")
    if not info:
        return "float4"
    base, count = info
    return base if count == 1 else "{}{}".format(base, count)


def safe_resource_value(element_type: Optional[str]) -> str:
    """资源 fallback 值：最后一个分量为 1，避免 alpha 或权重变 0。"""
    info = parse_hlsl_type(element_type or "float4")
    if not info:
        return "float4(0.0, 0.0, 0.0, 1.0)"

    base, count = info
    one = "1u" if base == "uint" else "1" if base in {"int", "bool"} else "1.0"
    zero = "0u" if base == "uint" else "0" if base in {"int", "bool"} else "0.0"
    if count == 1:
        return one

    values = [zero] * count
    values[-1] = one
    return "{}{}({})".format(base, count, ", ".join(values))


def semantic_matches(semantic: str, base: str) -> bool:
    """判断语义是否匹配 base/baseN。"""
    return re.fullmatch(r"{}\d*".format(re.escape(str(base).upper())), str(semantic).upper()) is not None


def remove_final_void_return(body: str) -> str:
    """删除 void main 末尾 return;。"""
    return re.sub(r"\breturn\s*;", "", body).rstrip()


def collect_used_components(name: str, body: str, declared_count: int) -> List[int]:
    """收集变量实际读取的分量；无 swizzle 时按整向量使用。"""
    token_re = re.compile(r"\b{}\b".format(re.escape(name)))
    used: Set[int] = set()
    found = False

    for match in token_re.finditer(body):
        found = True
        tail = body[match.end():]
        swizzle = re.match(r"\s*\.\s*([xyzwrgba]{1,4})(?![A-Za-z0-9_])", tail)
        if swizzle is None:
            return list(range(declared_count))

        for component in swizzle.group(1).lower():
            index = COMPONENT_INDEX[component]
            if index >= declared_count:
                raise ValueError(
                    "Input {} reads component {}, but declared width is {}".format(
                        name,
                        component,
                        declared_count,
                    )
                )
            used.add(index)

    return sorted(used) if found else []


def compact_pin_component(pin_name: str, packed_index: int, packed_count: int) -> str:
    """把 packed UE 输入 pin 转回对应分量。"""
    if packed_count == 1:
        return pin_name
    return "{}.{}".format(pin_name, COMPONENT_NAMES[packed_index])


def build_varying_setup(
    variable_name: str,
    pin_name: str,
    source_type: str,
    declared_count: int,
    used_components: Sequence[int],
) -> str:
    """构建 varying 局部变量初始化语句。"""
    storage_by_component = {
        source_component: packed_index
        for packed_index, source_component in enumerate(used_components)
    }

    base = scalar_base_type(source_type)
    zero = "false" if base == "bool" else "0u" if base == "uint" else "0" if base == "int" else "0.0"
    local_base = "uint" if base == "uint" else "int" if base == "int" else "bool" if base == "bool" else "float"

    values: List[str] = []
    for source_component in range(declared_count):
        packed_index = storage_by_component.get(source_component)
        if packed_index is None:
            values.append(zero)
            continue

        value = compact_pin_component(pin_name, packed_index, len(used_components))
        if base == "bool":
            value = "(round({}) != 0.0)".format(value)
        elif base == "uint":
            value = "(uint)round({})".format(value)
        elif base == "int":
            value = "(int)round({})".format(value)
        values.append(value)

    local_type = local_base if declared_count == 1 else "{}{}".format(local_base, declared_count)
    expression = values[0] if declared_count == 1 else "{}({})".format(local_type, ", ".join(values))
    return "{} {} = {};".format(local_type, variable_name, expression)


def append_unique_line(lines: List[str], line: str) -> None:
    """向 setup 列表追加去重代码行。"""
    if line and line not in lines:
        lines.append(line)


def append_unique_items(items: List[Any], values: Iterable[Any]) -> None:
    """按顺序追加去重 item，适合 systems 这类小列表。"""
    for value in values or []:
        if value not in items:
            items.append(value)


def storage_type_for_hlsl(type_name: Optional[str]) -> str:
    """返回 UE Custom 输入 pin 使用的基础存储类型。"""
    base = scalar_base_type(type_name)
    if base in {"uint", "bool"}:
        return "uint"
    if base == "int":
        return "int"
    return "float"


def build_varying_entry(
    *,
    input_name: str,
    attribute_name: str,
    semantic: str,
    type_name: str,
    used_components: Sequence[int],
    register: Optional[str] = None,
) -> Dict[str, Any]:
    """统一构建 layout 中的 varying entry。"""
    entry: Dict[str, Any] = {
        "input": input_name,
        "attribute": attribute_name,
        "semantic": semantic or "",
        "type": storage_type_for_hlsl(type_name),
        "components": int(len(used_components)),
        "channels": "".join(COMPONENT_NAMES[index] for index in used_components),
    }
    if register:
        entry["register"] = register
    return entry


def rewrite_shader_inputs(
    body: str,
    entries: Sequence[Dict[str, Any]],
    *,
    skip_entry: Optional[Callable[[Dict[str, Any]], bool]] = None,
    special_handler: Optional[Callable[[Dict[str, Any], str], Optional[Dict[str, Any]]]] = None,
    attribute_name_func: Optional[Callable[[Dict[str, Any]], str]] = None,
    replacement_name_func: Optional[Callable[[Dict[str, Any], str], str]] = None,
    setup_variable_name_func: Optional[Callable[[Dict[str, Any], str], str]] = None,
    source_name_func: Optional[Callable[[Dict[str, Any]], str]] = None,
    pin_suffix: str = "Data",
    include_register: bool = False,
) -> Tuple[str, List[str], List[Dict[str, Any]], List[Any]]:
    """统一改写 shader 输入为 UE Custom 节点输入。"""
    result = body
    setup_lines: List[str] = []
    varyings: List[Dict[str, Any]] = []
    systems: List[Any] = []

    for entry in entries or []:
        if skip_entry and skip_entry(entry):
            continue

        name = entry.get("name")
        if not name:
            continue

        name = str(name)
        source_name = (source_name_func(entry) if source_name_func else name)
        source_name = str(source_name or name)
        has_source_ref = re.search(r"\b{}\b".format(re.escape(source_name)), result)
        has_name_ref = re.search(r"\b{}\b".format(re.escape(name)), result)
        if not has_source_ref and not has_name_ref:
            continue

        read_name = source_name if has_source_ref else name
        hlsl_type = str(entry.get("type") or "float4")
        semantic = str(entry.get("semantic") or "")

        special = special_handler(entry, result) if special_handler else None
        if special:
            for line in special.get("setup", []):
                append_unique_line(setup_lines, line)
            append_unique_items(systems, special.get("systems", []))
            replacement = special.get("replacement", name)
            result = replace_token(result, read_name, str(replacement))
            if read_name != name:
                result = replace_token(result, name, str(replacement))
            continue

        declared_count = int(entry.get("components") or parse_type_components(hlsl_type))
        used_components = collect_used_components(read_name, result, declared_count)
        if not used_components:
            continue

        attribute_name = (attribute_name_func(entry) if attribute_name_func else name.upper())
        attribute_name = str(attribute_name)
        pin_name = attribute_name + pin_suffix
        setup_variable = (
            setup_variable_name_func(entry, attribute_name)
            if setup_variable_name_func
            else attribute_name
        )
        setup_variable = str(setup_variable)

        register = None
        if include_register:
            register_match = re.fullmatch(r"[vVwW](\d+)", name)
            if register_match:
                register = "v{}".format(register_match.group(1))

        varyings.append(
            build_varying_entry(
                input_name=pin_name,
                attribute_name=attribute_name,
                semantic=semantic,
                type_name=hlsl_type,
                used_components=used_components,
                register=register,
            )
        )
        append_unique_line(
            setup_lines,
            build_varying_setup(
                setup_variable,
                pin_name,
                hlsl_type,
                declared_count,
                used_components,
            ),
        )

        replacement = (
            replacement_name_func(entry, attribute_name)
            if replacement_name_func
            else attribute_name
        )
        result = replace_token(result, read_name, str(replacement))
        if read_name != name:
            result = replace_token(result, name, str(replacement))

    return result, setup_lines, varyings, systems


# =============================================================================
# CBData / Buffer DataTexture 宏与 cbuffer 访问改写
# =============================================================================

def build_data_texture_address_macros(data_width: int) -> List[str]:
    """生成 TNData 按 byte address 定位像素的宏。"""
    return [
        "#define RDC_DATA_TEXTURE_WIDTH {}".format(int(data_width)),
        "#define RDC_DATA_PIXEL_INDEX(BYTE_ADDRESS) (((int)(BYTE_ADDRESS)) >> 2)",
        "#define RDC_DATA_PIXEL_X(BYTE_ADDRESS) (RDC_DATA_PIXEL_INDEX(BYTE_ADDRESS) % RDC_DATA_TEXTURE_WIDTH)",
        "#define RDC_DATA_PIXEL_Y(BYTE_ADDRESS) (RDC_DATA_PIXEL_INDEX(BYTE_ADDRESS) / RDC_DATA_TEXTURE_WIDTH)",
    ]


def build_tndata_load_macros(buffer_slots: Iterable[Any]) -> List[str]:
    """生成每个 TNData buffer 的 U32/U4/F4 读取宏。"""
    lines: List[str] = []
    for raw_slot in sorted(buffer_slots):
        slot = int(raw_slot)
        lines.extend(
            [
                "#define RDC_T{}_LOAD_U32(BYTE_ADDRESS) RDC_LOAD_RGBA8_U32(T{}Data, RDC_DATA_PIXEL_X(BYTE_ADDRESS), RDC_DATA_PIXEL_Y(BYTE_ADDRESS))".format(slot, slot),
                (
                    "#define RDC_T{}_LOAD_U4(BYTE_ADDRESS) uint4("
                    "RDC_T{}_LOAD_U32((BYTE_ADDRESS) + 0), "
                    "RDC_T{}_LOAD_U32((BYTE_ADDRESS) + 4), "
                    "RDC_T{}_LOAD_U32((BYTE_ADDRESS) + 8), "
                    "RDC_T{}_LOAD_U32((BYTE_ADDRESS) + 12))"
                ).format(slot, slot, slot, slot, slot),
                "#define RDC_T{}_LOAD_F4(BYTE_ADDRESS) asfloat(RDC_T{}_LOAD_U4(BYTE_ADDRESS))".format(slot, slot),
            ]
        )
    return lines



# =============================================================================
# HLSL 壳、声明与资源解析工具
# =============================================================================

INTERPOLATION_TOKENS = {
    "linear",
    "centroid",
    "nointerpolation",
    "noperspective",
    "sample",
}


def parse_literal(text: str) -> str:
    """解析 DXBC 反编译里常见的 l(...) 字面量。"""
    value = str(text or "").strip()
    match = re.fullmatch(r"l\s*\(\s*(.*?)\s*\)", value)
    return match.group(1).strip() if match else value


def cast_int(text: str) -> str:
    """把表达式安全转成 int；纯整数字面量不额外包 cast。"""
    value = parse_literal(text)
    if re.fullmatch(r"[+-]?(?:\d+|0[xX][0-9A-Fa-f]+)", value):
        return value
    return "(int)({})".format(value)


def type_byte_size(type_name: Optional[str]) -> Optional[int]:
    """返回基础标量/向量类型字节数；未知返回 None。"""
    info = parse_hlsl_type(type_name)
    if not info:
        return None
    _base, count = info
    return int(count) * 4


def collect_cb_member_slots(
    cbuffers: Sequence[Dict[str, Any]],
    *,
    include_decompiler_names: bool = False,
    body: str = "",
    max_slots: int = 32,
) -> Dict[str, int]:
    """收集 cbuffer 数组成员名到 slot 的映射。"""
    member_to_slot: Dict[str, int] = {}

    for cb in cbuffers or []:
        slot = int(cb.get("slot", 0))
        for member in cb.get("members", []):
            if member.get("arrayCount") is not None:
                name = member.get("name")
                if name:
                    member_to_slot[str(name)] = slot

    if include_decompiler_names:
        scan_text = body or ""
        for slot in range(int(max_slots)):
            if re.search(r"\bcb{}\s*\[".format(slot), scan_text):
                member_to_slot.setdefault("cb{}".format(slot), slot)

    return member_to_slot


def collect_cb_member_load_macros(
    cbuffers: Sequence[Dict[str, Any]],
    *,
    include_decompiler_names: bool = False,
    body: str = "",
    max_slots: int = 32,
) -> Dict[str, str]:
    """收集 cbuffer 数组成员名到读取宏；uint/int 常量不能按 float 读。"""
    member_to_macro: Dict[str, str] = {}

    for cb in cbuffers or []:
        for member in cb.get("members", []):
            if member.get("arrayCount") is None:
                continue
            name = member.get("name")
            if not name:
                continue
            base = scalar_base_type(member.get("type"), "float")
            if base == "uint":
                member_to_macro[str(name)] = "RDC_LOAD_CB_UINT"
            elif base == "int":
                member_to_macro[str(name)] = "RDC_LOAD_CB_INT"
            else:
                member_to_macro[str(name)] = "RDC_LOAD_CB"

    if include_decompiler_names:
        scan_text = body or ""
        for slot in range(int(max_slots)):
            name = "cb{}".format(slot)
            if re.search(r"\b{}\s*\[".format(re.escape(name)), scan_text):
                member_to_macro.setdefault(name, "RDC_LOAD_CB")

    return member_to_macro


def replace_cb_array_accesses(
    body: str,
    cbuffers: Sequence[Dict[str, Any]],
    *,
    include_decompiler_names: bool = False,
    cast_index_to_int: bool = False,
) -> Tuple[str, Set[int]]:
    """把 cbuffer 数组访问统一替换为 RDC_LOAD_CB(slot,index)。

    - PC: include_decompiler_names=True, cast_index_to_int=True
    - Mobile: include_decompiler_names=False, cast_index_to_int=False
    """
    member_to_slot = collect_cb_member_slots(
        cbuffers,
        include_decompiler_names=include_decompiler_names,
        body=body,
    )
    member_to_macro = collect_cb_member_load_macros(
        cbuffers,
        include_decompiler_names=include_decompiler_names,
        body=body,
    )
    if not member_to_slot:
        return body, set()

    name_pattern = "|".join(
        sorted((re.escape(name) for name in member_to_slot), key=len, reverse=True)
    )
    used_slots: Set[int] = set()
    result = body

    while True:
        masked = mask_comments(result)
        match = re.search(r"\b(?P<name>{})\s*\[".format(name_pattern), masked)
        if not match:
            break

        open_bracket = masked.find("[", match.start())
        close_bracket = find_matching(masked, open_bracket, "[", "]")
        index_expr = result[open_bracket + 1 : close_bracket].strip()
        slot = int(member_to_slot[match.group("name")])
        used_slots.add(slot)

        index_value = cast_int(index_expr) if cast_index_to_int else index_expr
        macro_name = member_to_macro.get(match.group("name"), "RDC_LOAD_CB")
        replacement = "{}({}, {})".format(macro_name, slot, index_value)
        result = result[: match.start()] + replacement + result[close_bracket + 1 :]

    return result, used_slots


# =============================================================================
# HLSL main/struct/parameter/resource 声明解析
# =============================================================================

def find_void_function_shell(source: str, function_name: str = "main") -> Dict[str, str]:
    """提取 void 函数的 prefix/parameters/body/suffix。"""
    masked = mask_comments(source)
    match = re.search(
        r"(?:\[[^\]]+\]\s*)*\bvoid\s+{}\s*\(".format(re.escape(function_name)),
        masked,
    )
    if not match:
        raise ValueError("void {}(...) was not found".format(function_name))

    open_paren = masked.find("(", match.start())
    close_paren = find_matching(masked, open_paren, "(", ")")
    open_brace = masked.find("{", close_paren)
    if open_brace < 0:
        raise ValueError("{} body was not found".format(function_name))
    close_brace = find_matching(masked, open_brace, "{", "}")

    return {
        "prefix": source[: match.start()],
        "parameters": source[open_paren + 1 : close_paren],
        "body": source[open_brace + 1 : close_brace],
        "suffix": source[close_brace + 1 :],
    }


def extract_function_body(source: str, function_name: str) -> str:
    """提取 void function_name(...) 的函数体。"""
    return find_void_function_shell(source, function_name)["body"]


def extract_struct_body(source: str, struct_name: str) -> Optional[str]:
    """提取 struct 的 body；没有找到返回 None。"""
    masked = mask_comments(source)
    match = re.search(r"\bstruct\s+{}\s*\{{".format(re.escape(struct_name)), masked)
    if not match:
        return None
    open_brace = masked.find("{", match.start())
    close_brace = find_matching(masked, open_brace, "{", "}")
    return source[open_brace + 1 : close_brace]


def parse_struct_fields(
    source: str,
    struct_name: str,
    *,
    type_pattern: str = r"(?:float|half|double|int|uint|bool)[1-4]?",
) -> List[Dict[str, Any]]:
    """解析 HLSL struct 字段，返回 name/type/semantic/components。"""
    body = extract_struct_body(source, struct_name)
    if body is None:
        return []

    fields: List[Dict[str, Any]] = []
    field_re = re.compile(
        r"\b(?P<type>{})\s+"
        r"(?P<name>[A-Za-z_]\w*)\s*:\s*"
        r"(?P<semantic>[A-Za-z_]\w*(?:\d+)?)\s*;".format(type_pattern)
    )
    for match in field_re.finditer(mask_comments(body)):
        hlsl_type = match.group("type")
        fields.append(
            {
                "name": match.group("name"),
                "type": hlsl_type,
                "semantic": match.group("semantic"),
                "components": parse_type_components(hlsl_type),
            }
        )
    return fields


def parse_parameter(raw: str, interpolation_tokens: Optional[Set[str]] = None) -> Optional[Dict[str, Any]]:
    """解析 main 参数声明。"""
    text = " ".join(str(raw or "").split())
    if not text or text == "void":
        return None

    if ":" in text:
        left, semantic = text.rsplit(":", 1)
    else:
        left, semantic = text, ""

    tokens = left.strip().split()
    direction = "in"
    interpolation: List[str] = []

    for candidate in ("inout", "out", "in"):
        if candidate in tokens:
            direction = candidate
            tokens.remove(candidate)
            break

    valid_interpolation = interpolation_tokens or INTERPOLATION_TOKENS
    while tokens and tokens[0] in valid_interpolation:
        interpolation.append(tokens.pop(0))

    if len(tokens) < 2:
        return {"raw": text}

    return {
        "name": tokens[-1],
        "type": " ".join(tokens[:-1]),
        "direction": direction,
        "semantic": semantic.strip(),
        "interpolation": interpolation,
    }


def parse_parameters(text: str, interpolation_tokens: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """解析 main 参数列表。"""
    result: List[Dict[str, Any]] = []
    for raw in split_top_level(text):
        parameter = parse_parameter(raw, interpolation_tokens)
        if parameter:
            result.append(parameter)
    return result


def target_index(semantic: str) -> Optional[int]:
    """解析 SV_Target / SV_TargetN。"""
    semantic = str(semantic or "").strip().upper()
    if semantic == "SV_TARGET":
        return 0
    match = re.fullmatch(r"SV_TARGET(\d+)", semantic)
    return int(match.group(1)) if match else None


def parse_cbuffer_declarations(
    source: str,
    *,
    member_type_pattern: str = r"[A-Za-z_]\w*",
    allow_packoffset: bool = True,
) -> List[Dict[str, Any]]:
    """解析 cbuffer name/register/members。"""
    masked = mask_comments(source)
    cbuffer_re = re.compile(
        r"\bcbuffer\s+(?P<name>[A-Za-z_]\w*)\s*:\s*"
        r"register\s*\(\s*b(?P<slot>\d+)\s*\)\s*\{"
    )
    packoffset = r"(?:\s*:\s*packoffset\s*\([^)]*\))?" if allow_packoffset else ""
    member_re = re.compile(
        r"\b(?P<type>{})\s+"
        r"(?P<name>[A-Za-z_]\w*)\s*"
        r"(?:\[\s*(?P<count>\d+)\s*\])?"
        r"{}\s*;".format(member_type_pattern, packoffset)
    )

    result: List[Dict[str, Any]] = []
    for match in cbuffer_re.finditer(masked):
        open_brace = masked.find("{", match.start())
        close_brace = find_matching(masked, open_brace, "{", "}")
        block = source[open_brace + 1 : close_brace]
        members: List[Dict[str, Any]] = []
        for member in member_re.finditer(mask_comments(block)):
            members.append(
                {
                    "name": member.group("name"),
                    "type": member.group("type"),
                    "arrayCount": int(member.group("count")) if member.group("count") else None,
                }
            )
        result.append(
            {
                "name": match.group("name"),
                "slot": int(match.group("slot")),
                "members": members,
            }
        )
    return result


def parse_texture_declarations(
    source: str,
    texture_types: Sequence[str],
    *,
    kind: str = "t",
    default_element: Optional[str] = None,
    include_kind: bool = False,
    include_category: bool = False,
) -> List[Dict[str, Any]]:
    """解析 Texture/Buffer 这类 register(t/u/sN) 资源声明。"""
    type_pattern = "|".join(sorted((re.escape(item) for item in texture_types), key=len, reverse=True))
    resource_re = re.compile(
        r"\b(?P<type>{})\s*"
        r"(?:<\s*(?P<element>[^>]+?)\s*>)?\s+"
        r"(?P<name>[A-Za-z_]\w*)\s*:\s*"
        r"register\s*\(\s*(?P<kind>{})(?P<slot>\d+)\s*\)\s*;".format(type_pattern, re.escape(kind) if len(kind) == 1 else kind)
    )

    result: List[Dict[str, Any]] = []
    for match in resource_re.finditer(mask_comments(source)):
        item: Dict[str, Any] = {
            "name": match.group("name"),
            "type": match.group("type"),
            "elementType": (match.group("element") or default_element or "").strip() or None,
            "slot": int(match.group("slot")),
        }
        if include_kind:
            item["kind"] = match.group("kind")
        if include_category:
            item["category"] = "resource"
        result.append(item)
    return result


def parse_sampler_declarations(source: str, *, as_slots: bool = False) -> Dict[str, Any]:
    """解析 SamplerState/SamplerComparisonState。as_slots=True 时返回 name->slot。"""
    sampler_re = re.compile(
        r"\b(?P<type>SamplerState|SamplerComparisonState)\s+"
        r"(?P<name>[A-Za-z_]\w*)\s*:\s*"
        r"register\s*\(\s*s(?P<slot>\d+)\s*\)\s*;"
    )
    result: Dict[str, Any] = {}
    for match in sampler_re.finditer(mask_comments(source)):
        slot = int(match.group("slot"))
        if as_slots:
            result[match.group("name")] = slot
        else:
            result[match.group("name")] = {
                "name": match.group("name"),
                "type": match.group("type"),
                "slot": slot,
            }
    return result


# =============================================================================
# 资源调用与替换工具
# =============================================================================


# =============================================================================
# 纹理、sampler 使用统计与采样改写
# =============================================================================

def texture_input_name(slot: int) -> str:
    """UE Custom Texture2D 输入命名。"""
    return "T{}".format(int(slot))


def find_resource_method_calls(body: str, resource_name: str) -> List[Dict[str, Any]]:
    """找到 resource.Operation(...) 调用，返回源码范围和参数。"""
    masked = mask_comments(body)
    pattern = re.compile(
        r"\b{}\s*\.\s*(?P<operation>[A-Za-z_]\w*)\s*\(".format(re.escape(resource_name))
    )
    calls: List[Dict[str, Any]] = []
    for match in pattern.finditer(masked):
        open_paren = masked.find("(", match.start())
        close_paren = find_matching(masked, open_paren, "(", ")")
        calls.append(
            {
                "start": match.start(),
                "end": close_paren + 1,
                "operation": match.group("operation"),
                "arguments": split_top_level(body[open_paren + 1 : close_paren]),
            }
        )
    return calls


def sampler_slot_from_map(samplers: Dict[str, Any], sampler_name: str) -> Optional[int]:
    """从 name->slot 或 name->{slot} 两种 sampler map 中取 slot。"""
    if not sampler_name:
        return None
    value = samplers.get(sampler_name)
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("slot")
    try:
        return int(value)
    except Exception:
        return None


def sampler_input_for_call(
    texture: Dict[str, Any],
    arguments: Sequence[str],
    samplers: Dict[str, Any],
    texture_slots: Set[int],
) -> Tuple[str, int, Optional[int]]:
    """决定 UE Custom 节点的 sampler 输入和 owner texture。"""
    source_sampler_slot: Optional[int] = None
    if arguments:
        source_sampler_slot = sampler_slot_from_map(samplers, str(arguments[0]).strip())

    owner_slot = int(texture["slot"])
    if source_sampler_slot is not None and source_sampler_slot in texture_slots:
        owner_slot = source_sampler_slot
    return "T{}Sampler".format(owner_slot), owner_slot, source_sampler_slot


def usage_for_texture(usage_map: Dict[int, Dict[str, Any]], slot: int) -> Dict[str, Any]:
    """取得/创建 texture usage 记录。"""
    return usage_map.setdefault(
        int(slot),
        {
            "operations": set(),
            "samplerCarrier": False,
            "samplerSlots": set(),
            "samplerOwnerSlots": set(),
        },
    )


def add_sampler_use(
    sampler_uses: Dict[Tuple[int, Optional[int], int], Set[str]],
    texture_slot: int,
    source_sampler_slot: Optional[int],
    owner_slot: int,
    operation: str,
) -> None:
    """记录 texture/sampler/owner 的一次使用。"""
    sampler_uses.setdefault((int(texture_slot), source_sampler_slot, int(owner_slot)), set()).add(operation)


def normalize_texture_usage_map(usage_map: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 texture usage map 转为 converter 中间结构。"""
    result = []
    for slot in sorted(usage_map):
        operations = set(usage_map[slot].get("operations", set()))
        result.append({
            "slot": int(slot),
            "isDataTexture": "Load" in operations,
            "usesSampleGrad": "SampleGrad" in operations,
        })
    return result


def normalize_texture_sampler_use_map(
    sampler_uses: Dict[Tuple[int, Optional[int], int], Set[str]],
    *,
    skip_missing_sampler: bool = False,
) -> List[Dict[str, Any]]:
    """把 sampler use map 转为 converter 中间结构。"""
    result: List[Dict[str, Any]] = []
    for texture_slot, sampler_slot, owner_slot in sorted(
        sampler_uses,
        key=lambda item: (item[0], -1 if item[1] is None else item[1], item[2]),
    ):
        if sampler_slot is None and skip_missing_sampler:
            continue
        result.append(
            {
                "textureSlot": int(texture_slot),
                "samplerSlot": None if sampler_slot is None else int(sampler_slot),
                "samplerOwnerSlot": int(owner_slot),
            }
        )
    return result


def apply_replacements(text: str, replacements: Sequence[Tuple[int, int, str]]) -> str:
    """按源码范围反向应用替换。"""
    result = text
    for start, end, replacement in sorted(replacements, reverse=True):
        result = result[:start] + replacement + result[end:]
    return result


def add_fallback_record(
    records: List[Dict[str, Any]],
    warnings: List[str],
    texture: Dict[str, Any],
    operation: str,
    value: str,
    reason: str,
) -> None:
    """记录非 PNG/不支持采样 fallback。"""
    records.append(
        {
            "slot": int(texture["slot"]),
            "name": texture.get("name"),
            "type": texture.get("type"),
            "operation": operation,
            "value": value,
            "reason": reason,
        }
    )
    warnings.append(
        "{}.{}, t{} uses fallback {} ({})".format(
            texture.get("name"), operation, texture.get("slot"), value, reason
        )
    )


class TextureRewriteState(object):
    """Texture method 替换公共状态。"""

    def __init__(self, resources: Dict[str, Any], texture_2d_type: str = "Texture2D") -> None:
        self.resources = resources
        self.texture_2d_type = texture_2d_type
        self.replacements: List[Tuple[int, int, str]] = []
        self.usage_map: Dict[int, Dict[str, Any]] = {}
        self.sampler_use_map: Dict[Tuple[int, Optional[int], int], Set[str]] = {}
        self.fallback_setup: Dict[str, str] = {}
        self.fallback_records: List[Dict[str, Any]] = []
        self.warnings: List[str] = []

        self.texture_slots: Set[int] = {
            int(tex["slot"])
            for tex in resources.get("textures", [])
            if tex.get("type") == texture_2d_type
        }
        self.comparison_sampler_slots: Set[int] = {
            int(sampler["slot"])
            for sampler in resources.get("samplers", {}).values()
            if isinstance(sampler, dict) and sampler.get("type") == "SamplerComparisonState"
        }

    def iter_texture_calls(self, body: str) -> Iterable[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """按资源声明顺序遍历所有 texture method call。"""
        for texture in self.resources.get("textures", []):
            for call in find_resource_method_calls(body, texture.get("name", "")):
                yield texture, call

    def add_replacement(self, call: Dict[str, Any], replacement: str) -> None:
        """记录一个源码范围替换。"""
        self.replacements.append((int(call["start"]), int(call["end"]), replacement))

    def usage_for(self, slot: int) -> Dict[str, Any]:
        """取得/创建 texture usage。"""
        return usage_for_texture(self.usage_map, int(slot))

    def record_texture_operation(self, slot: int, operation: str) -> None:
        """记录纹理被某种操作使用。"""
        self.usage_for(slot)["operations"].add(operation)

    def record_sample_use(
        self,
        texture: Dict[str, Any],
        operation: str,
        owner_slot: int,
        source_sampler_slot: Optional[int],
    ) -> None:
        """记录一次 Texture2D sample/sampler 使用关系。"""
        texture_slot = int(texture["slot"])
        usage = self.usage_for(texture_slot)
        usage["operations"].add(operation)
        usage["samplerOwnerSlots"].add(int(owner_slot))
        if source_sampler_slot is not None:
            usage["samplerSlots"].add(int(source_sampler_slot))
        if int(owner_slot) != texture_slot:
            self.usage_for(owner_slot)["samplerCarrier"] = True
        add_sampler_use(
            self.sampler_use_map,
            texture_slot,
            source_sampler_slot,
            int(owner_slot),
            operation,
        )

    def uses_comparison_sampler(self, operation: str, arguments: Sequence[str]) -> bool:
        """判断当前调用是否属于 shadow compare 路径。"""
        if operation in {"SampleCmp", "SampleCmpLevelZero"}:
            return True
        if not arguments:
            return False
        sampler = self.resources.get("samplers", {}).get(str(arguments[0]).strip())
        return bool(
            isinstance(sampler, dict)
            and int(sampler.get("slot", -1)) in self.comparison_sampler_slots
        )

    def make_texture2d_replacement(
        self,
        texture: Dict[str, Any],
        operation: str,
        arguments: Sequence[str],
        *,
        load_mode: str = "pc",
    ) -> Optional[Dict[str, Any]]:
        """生成标准 Texture2D 调用替换。

        返回 None 表示该 op 不支持；否则返回 replacement 和 usage 信息。
        load_mode="pc" 保持旧 PC 行为，load_mode="mobile" 保持旧 Mobile 行为。
        """
        slot = int(texture["slot"])
        input_name = texture_input_name(slot)

        if operation == "Sample" and len(arguments) == 2:
            sampler_name, owner_slot, source_sampler_slot = sampler_input_for_call(
                texture, arguments, self.resources.get("samplers", {}), self.texture_slots
            )
            return {
                "replacement": "Texture2DSample({}, {}, {})".format(input_name, sampler_name, arguments[1]),
                "kind": "sample",
                "ownerSlot": owner_slot,
                "sourceSamplerSlot": source_sampler_slot,
            }

        if operation == "SampleBias" and len(arguments) == 3:
            sampler_name, owner_slot, source_sampler_slot = sampler_input_for_call(
                texture, arguments, self.resources.get("samplers", {}), self.texture_slots
            )
            return {
                "replacement": "Texture2DSampleBias({}, {}, {}, {})".format(input_name, sampler_name, arguments[1], arguments[2]),
                "kind": "sample",
                "ownerSlot": owner_slot,
                "sourceSamplerSlot": source_sampler_slot,
            }

        if operation == "SampleLevel" and len(arguments) == 3:
            sampler_name, owner_slot, source_sampler_slot = sampler_input_for_call(
                texture, arguments, self.resources.get("samplers", {}), self.texture_slots
            )
            return {
                "replacement": "Texture2DSampleLevel({}, {}, {}, {})".format(input_name, sampler_name, arguments[1], arguments[2]),
                "kind": "sample",
                "ownerSlot": owner_slot,
                "sourceSamplerSlot": source_sampler_slot,
            }

        if operation == "SampleGrad" and len(arguments) == 4:
            sampler_name, owner_slot, source_sampler_slot = sampler_input_for_call(
                texture, arguments, self.resources.get("samplers", {}), self.texture_slots
            )
            return {
                "replacement": "Texture2DSampleGrad({}, {}, {}, {}, {})".format(input_name, sampler_name, arguments[1], arguments[2], arguments[3]),
                "kind": "sample",
                "ownerSlot": owner_slot,
                "sourceSamplerSlot": source_sampler_slot,
            }

        if operation == "Load" and arguments:
            if load_mode == "mobile":
                replacement = "{}.Load((int3)({}))".format(input_name, arguments[0])
            else:
                location = "(int3)({})".format(arguments[0])
                if len(arguments) == 1:
                    replacement = "{}.Load({})".format(input_name, location)
                else:
                    replacement = "{}.Load({}, (int2)({}))".format(input_name, location, arguments[1])
            return {
                "replacement": replacement,
                "kind": "load",
                "ownerSlot": slot,
                "sourceSamplerSlot": None,
            }

        return None

    def add_local_fallback(self, texture: Dict[str, Any], operation: str, reason: str) -> str:
        """PC fallback：生成局部变量声明，并返回变量名。"""
        name = unsupported_resource_local_name(texture)
        if name not in self.fallback_setup:
            self.fallback_setup[name] = unsupported_resource_declaration(texture)
        self.warnings.append(
            "{}.{}, t{} uses local fallback {} ({})".format(
                texture.get("name"), operation, texture.get("slot"), name, reason
            )
        )
        return name

    def add_value_fallback(
        self,
        texture: Dict[str, Any],
        operation: str,
        value: str,
        reason: str,
    ) -> str:
        """Mobile fallback：记录 layout fallback，并返回替换值。"""
        add_fallback_record(self.fallback_records, self.warnings, texture, operation, value, reason)
        return value

    def finish(
        self,
        body: str,
        *,
        fallback_mode: str = "records",
        skip_missing_sampler: bool = False,
    ) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]], Any, List[str]]:
        """应用替换并输出 usage/sampler/fallback/warning。"""
        fallbacks: Any
        if fallback_mode == "local_declarations":
            fallbacks = list(self.fallback_setup.values())
        else:
            fallbacks = list(self.fallback_records)
        return (
            apply_replacements(body, self.replacements),
            normalize_texture_usage_map(self.usage_map),
            normalize_texture_sampler_use_map(self.sampler_use_map, skip_missing_sampler=skip_missing_sampler),
            fallbacks,
            list(self.warnings),
        )


# =============================================================================
# HLSL 组装前处理与语法修正
# =============================================================================

def unsupported_resource_local_name(texture: Dict[str, Any]) -> str:
    """PC 非 Texture2D 资源的局部 fallback 变量名。"""
    return "RDC_Unsupported_T{}".format(int(texture["slot"]))


def unsupported_resource_declaration(texture: Dict[str, Any]) -> str:
    """PC 非 Texture2D 资源的局部 fallback 声明。"""
    name = unsupported_resource_local_name(texture)
    type_name = resource_value_type(texture.get("elementType"))
    return "{} {} = {};".format(type_name, name, safe_resource_value(texture.get("elementType")))


def normalize_component_mask(mask: Optional[str]) -> Set[str]:
    """把 xyzw / rgba mask 统一转成 xyzw 分量集合。"""
    if not mask:
        mask = "xyzw"
    result: Set[str] = set()
    for ch in str(mask).lower():
        if ch in COMPONENT_INDEX:
            result.add(COMPONENT_NAMES[COMPONENT_INDEX[ch]])
    return result


# =============================================================================
# UE Custom HLSL 组装与校验
# =============================================================================

def build_output_declarations(outputs: Sequence[Dict[str, Any]]) -> List[str]:
    """把 out 参数声明为 Custom Node 内局部变量。"""
    declarations: List[str] = []
    for output in outputs:
        if output.get("name"):
            type_name = output.get("type", "float4")
            declarations.append("{} {} = {};".format(type_name, output["name"], zero_value(type_name)))
    return declarations


def build_data_macros(
    cb_slots: Set[int],
    data_width: int,
    *,
    buffer_specs: Optional[Dict[int, Dict[str, Any]]] = None,
    comment: str = "// RGBA8 raw-byte decoding shared by CBData and TNData.",
) -> List[str]:
    """统一生成 CBData/TNData 读取宏。"""
    buffer_specs = buffer_specs or {}
    if not cb_slots and not buffer_specs:
        return []

    lines = build_rgba8_decode_macros(comment)
    if cb_slots:
        lines.extend(build_cbdata_load_macros())
    if buffer_specs:
        lines.extend(build_data_texture_address_macros(data_width))
        lines.extend(build_tndata_load_macros(sorted(buffer_specs)))
    return lines


# =============================================================================
# HLSL 语法归一化工具
# =============================================================================

def collect_scalar_variables(body: str, setup_lines: Sequence[str] = ()) -> Set[str]:
    """收集当前代码里声明的标量变量名。"""
    text = "\n".join(list(setup_lines or []) + [body])
    scalar_names: Set[str] = set()
    decl_re = re.compile(
        r"\b(?:float|half|double|int|uint|bool)\s+"
        r"(?P<vars>[A-Za-z_]\w*(?:\s*=\s*[^,;]+)?(?:\s*,\s*[A-Za-z_]\w*(?:\s*=\s*[^,;]+)?)*)\s*;"
    )
    for match in decl_re.finditer(mask_comments(text)):
        for item in split_top_level(match.group("vars")):
            name = item.split("=", 1)[0].strip()
            if re.fullmatch(r"[A-Za-z_]\w*", name):
                scalar_names.add(name)
    return scalar_names


def replicate_expr(expr: str, count: int, kind: str = "float") -> str:
    """把标量表达式复制成 vector 构造。"""
    vector_type = "{}{}".format(kind, int(count))
    return "{}({})".format(vector_type, ", ".join([expr] * int(count)))


def normalize_literal_scalar_swizzles(text: str) -> str:
    """把 1.0.xxxx 这类非法标量 swizzle 展开成向量。"""
    literal_re = re.compile(
        r"(?P<literal>(?<![A-Za-z0-9_\.])[-+]?(?:\d+\.\d*|\d*\.\d+|\d+)(?:[eE][-+]?\d+)?f?)"
        r"\s*\.\s*(?P<swizzle>[xyzwrgba]{2,4})(?![A-Za-z0-9_])"
    )

    def repl(match):
        literal = match.group("literal")
        count = len(match.group("swizzle"))
        return replicate_expr(literal, count, "float")

    return literal_re.sub(repl, text)


def normalize_variable_scalar_swizzles(text: str, scalar_names: Set[str]) -> str:
    """把 scalar.xxxx 展开成 floatN(scalar, ...)。"""
    if not scalar_names:
        return text
    names = "|".join(sorted((re.escape(name) for name in scalar_names), key=len, reverse=True))
    var_re = re.compile(
        r"\b(?P<name>{})\b\s*\.\s*(?P<swizzle>[xyzwrgba]{{2,4}})(?![A-Za-z0-9_])".format(names)
    )

    def repl(match):
        name = match.group("name")
        count = len(match.group("swizzle"))
        return replicate_expr(name, count, "float")

    return var_re.sub(repl, text)


def rewrite_bool_vector_casts(text: str) -> str:
    """处理 float4(bool4(...)) / uint4(bool4(...)) 这类常见 SPIRV-Cross 写法。"""
    pattern = re.compile(r"\b(?P<dst>float|uint|int)(?P<count>[2-4])\s*\(\s*bool(?P=count)\s*\(")
    result = text
    while True:
        match = pattern.search(result)
        if not match:
            break
        outer_open = result.find("(", match.start())
        inner_open = result.find("(", outer_open + 1)
        inner_close = find_matching(result, inner_open, "(", ")")
        outer_close = find_matching(result, outer_open, "(", ")")
        if outer_close != inner_close + 1:
            search_from = match.end()
            next_match = pattern.search(result, search_from)
            if not next_match:
                break
            continue
        args = split_top_level_no_angle(result[inner_open + 1 : inner_close])
        count = int(match.group("count"))
        if len(args) != count:
            break
        dst = match.group("dst")
        true_value = "1u" if dst == "uint" else "1" if dst == "int" else "1.0"
        false_value = "0u" if dst == "uint" else "0" if dst == "int" else "0.0"
        converted = ["(({}) ? {} : {})".format(arg, true_value, false_value) for arg in args]
        replacement = "{}{}({})".format(dst, count, ", ".join(converted))
        result = result[: match.start()] + replacement + result[outer_close + 1 :]
    return result


def normalize_mobile_syntax(body: str, setup_lines: Sequence[str]) -> str:
    """SPIRV-Cross 常见 HLSL 语法归一化。"""
    result = normalize_literal_scalar_swizzles(body)
    scalar_names = collect_scalar_variables(result, setup_lines)
    result = normalize_variable_scalar_swizzles(result, scalar_names)
    result = rewrite_bool_vector_casts(result)
    return result


def build_output_setup(
    output_fields: Sequence[Dict[str, Any]],
    *,
    default_fields: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[str]:
    """声明并初始化输出变量；没有解析到输出时用默认字段兜底。"""
    fields = list(output_fields or [])
    if not fields and default_fields:
        fields = list(default_fields)
    lines: List[str] = []
    for field in fields:
        name = field.get("name")
        hlsl_type = field.get("type", "float4")
        if name:
            lines.append("{} {} = {};".format(hlsl_type, name, zero_value(hlsl_type)))
    return lines


def rewrite_struct_member_references(
    body: str,
    fields: Sequence[Dict[str, Any]],
    *,
    struct_variable: str,
) -> str:
    """把 stage_input.x / stage_output.x 这类 wrapper 成员替换为本地变量名。"""
    result = body
    prefix = str(struct_variable or "").strip()
    if not prefix:
        return result

    for field in fields or []:
        name = field.get("name")
        if not name:
            continue
        member = "{}.{}".format(prefix, str(name))
        result = replace_token(result, member, str(name))
    return result



# =============================================================================
# 输出组装、校验与 PC Buffer/UAV 公共 driver
# =============================================================================

def assemble_custom_node_hlsl(
    *,
    header_lines: Sequence[str],
    macro_lines: Sequence[str] = (),
    declaration_lines: Sequence[str] = (),
    setup_lines: Sequence[str] = (),
    body: str = "",
    footer_lines: Sequence[str] = (),
    final_undef_lines: Sequence[str] = (),
) -> str:
    """统一组装 UE Custom Node HLSL 文本。"""
    lines: List[str] = []
    lines.extend([line for line in header_lines if line is not None])

    if macro_lines:
        lines.extend(["", *macro_lines])

    if declaration_lines:
        lines.extend(["", *declaration_lines])

    if setup_lines:
        lines.extend(["", *setup_lines])

    if body:
        lines.extend(["", body.rstrip()])

    if footer_lines:
        lines.extend([*footer_lines])

    if final_undef_lines:
        lines.extend(["", *final_undef_lines])

    return "\n".join(lines).rstrip() + "\n"


def build_pc_surface_footer(
    outputs: Sequence[Dict[str, Any]],
    uses_inferred_opacity: bool = False,
) -> Tuple[List[str], Dict[str, Any]]:
    """把 PC GBuffer o 输出改写成 UE 材质属性 footer。"""
    targets: Dict[int, str] = {}

    for output in outputs:
        index = target_index(output.get("semantic", ""))
        if index is not None and output.get("name"):
            targets[index] = output["name"]

    normal = targets.get(1)
    mask = targets.get(2)
    base_color = targets.get(3)
    lines = ["", "// Surface outputs"]

    if normal:
        lines.extend(
            [
                f"float2 RDC_Oct = {normal}.xy * 2.0 - 1.0;",
                "float3 RDC_DecodedNormal = float3(RDC_Oct.x, RDC_Oct.y, 1.0 - abs(RDC_Oct.x) - abs(RDC_Oct.y));",
                "if (RDC_DecodedNormal.z < 0.0)",
                "{",
                "    float2 RDC_OctSign = float2(",
                "        RDC_DecodedNormal.x >= 0.0 ? 1.0 : -1.0,",
                "        RDC_DecodedNormal.y >= 0.0 ? 1.0 : -1.0);",
                "    RDC_DecodedNormal.xy = (1.0 - abs(RDC_DecodedNormal.yx)) * RDC_OctSign;",
                "}",
                "Normal = normalize(RDC_DecodedNormal);",
            ]
        )
    else:
        lines.append("Normal = float3(0.0, 0.0, 1.0);")

    lines.append(f"Mask = {mask}.xyz;" if mask else "Mask = float3(0.0, 0.5, 0.5);")
    if uses_inferred_opacity:
        lines.append("OpacityMask = RDC_InferredOpacityMask;")
    lines.append(f"return {base_color}.xyz;" if base_color else "return float3(0.0, 0.0, 0.0);")

    return lines, {
        "baseColorSource": base_color,
        "normalSource": normal,
        "maskSource": mask,
    }


def assemble_pc_material_hlsl(
    source_defines: Sequence[str],
    data_macros: Sequence[str],
    output_declarations: Sequence[str],
    setup_lines: Sequence[str],
    body: str,
    footer_lines: Sequence[str],
) -> str:
    """组装 PC GBuffer 材质 Custom Node HLSL。"""
    undef_lines = ["#undef cmp"]
    if data_macros:
        undef_lines.append("#undef RDC_LOAD_RGBA8_U32")
    return assemble_custom_node_hlsl(
        header_lines=["// RenderDoc -> UE Custom Node HLSL", "", "#define cmp -", *list(source_defines or [])],
        macro_lines=list(data_macros or []),
        declaration_lines=list(output_declarations or []),
        setup_lines=list(setup_lines or []),
        body=body,
        footer_lines=list(footer_lines or []),
        final_undef_lines=undef_lines,
    )


def assemble_mobile_final_color_hlsl(
    data_macros: Sequence[str],
    output_setup: Sequence[str],
    input_setup: Sequence[str],
    body: str,
) -> str:
    """组装 Mobile final color -> Unlit/Emissive Custom Node HLSL。"""
    sections: List[str] = [
        "// Generated by rdc2ue_converter_mobile.py",
        "// Mobile path: final color -> Unlit Emissive.",
    ]
    if data_macros:
        sections.extend(data_macros)
    sections.append("")
    sections.extend(output_setup)
    sections.extend(input_setup)
    sections.append("")
    sections.append(body.rstrip())
    sections.append("")
    sections.append("return out_Target0;")
    return "\n".join(sections).rstrip() + "\n"


def validate_custom_hlsl(
    hlsl: str,
    *,
    required_return: Optional[str] = None,
    required_return_regex: Optional[str] = None,
    forbidden_tokens: Sequence[str] = (),
    forbidden_regex: Optional[str] = None,
    error_prefix: str = "Generated HLSL",
) -> None:
    """统一 Custom Node HLSL 基础校验。"""
    if forbidden_regex and re.search(forbidden_regex, hlsl):
        raise ValueError("{} still contains forbidden low-level placeholders".format(error_prefix))

    if required_return and required_return not in hlsl:
        raise ValueError("{} does not contain required return: {}".format(error_prefix, required_return))

    if required_return_regex and not re.search(required_return_regex, hlsl):
        raise ValueError("{} has no return statement".format(error_prefix))

    found = [item for item in forbidden_tokens if item in hlsl]
    if found:
        raise ValueError("{} still contains unsupported tokens: {}".format(error_prefix, ", ".join(found)))


def validate_pc_material_hlsl(hlsl: str) -> None:
    """PC Custom Node 校验。"""
    validate_custom_hlsl(
        hlsl,
        required_return_regex=r"\breturn\s+[^;]+;",
        forbidden_regex=r"\b(?:ld_structured_indexable|ld_raw_indexable|ld_typed_indexable|ld_buffer_indexable)\b|no_StructuredBufferName",
        error_prefix="Generated PC HLSL",
    )


def validate_mobile_final_color_hlsl(final_hlsl: str) -> None:
    """Mobile Custom Node 校验。"""
    validate_custom_hlsl(
        final_hlsl,
        required_return="return out_Target0",
        forbidden_tokens=(
            "SPIRV_Cross_Input",
            "SPIRV_Cross_Output",
            "frag_main();",
            "SampleCmpLevelZero",
            "SampleCmp(",
        ),
        error_prefix="mobile custom shader",
    )


# =============================================================================
# PC 反编译 Buffer/UAV 指令兼容处理
# =============================================================================

def replace_buffer_instruction_lines(
    body: str,
    specs: Dict[int, Dict[str, Any]],
    *,
    parse_instruction: Callable[[str], Optional[Dict[str, Any]]],
    byte_address_func: Callable[[Dict[str, Any], Dict[str, Any]], str],
    swizzle_func: Callable[[Dict[str, Any]], str],
    fuse_consumer_func: Callable[[str, str, str, str], Optional[str]],
    placeholder_re: Any,
) -> Tuple[str, Dict[int, Dict[str, Any]]]:
    """通用执行 DXBC 反编译 buffer 伪指令替换。"""
    lines = body.splitlines()
    output: List[str] = []
    used_specs: Dict[int, Dict[str, Any]] = {}
    i = 0

    while i < len(lines):
        info = parse_instruction(lines[i])
        if info is None:
            output.append(lines[i])
            i += 1
            continue

        spec = dict(
            specs.get(
                info["slot"],
                {
                    "slot": info["slot"],
                    "type": info["bufferType"],
                    "stride": info.get("stride"),
                    "elementType": None,
                },
            )
        )
        if info.get("stride") and not spec.get("stride"):
            spec["stride"] = info["stride"]

        address = byte_address_func(info, spec)
        swizzle = swizzle_func(info)
        destination = f"{info['destination']}.{info['destinationMask']}"
        float_expr = f"RDC_T{info['slot']}_LOAD_F4({address}).{swizzle}"
        uint_expr = f"RDC_T{info['slot']}_LOAD_U4({address}).{swizzle}"

        j = i + 1
        while j < len(lines) and placeholder_re.fullmatch(lines[j]):
            j += 1

        fused = None
        if len(info["destinationMask"]) == 1 and j < len(lines):
            fused = fuse_consumer_func(lines[j], destination, uint_expr, info["indent"])

        output.append(fused or f"{info['indent']}{destination} = {float_expr};")
        used_specs[info["slot"]] = spec
        i = j + 1 if fused else j

    return "\n".join(output), used_specs


def replace_named_load_calls_with_fallback(
    body: str,
    buffers: Sequence[Dict[str, Any]],
    *,
    fallback_prefix: str = "RDC_UnsupportedBuffer_",
) -> Tuple[str, List[str], List[str]]:
    """把 Buffer.Load 这类真实资源调用替换为中性 fallback。"""
    replacements: List[Tuple[int, int, str]] = []
    fallback_setup: Dict[str, str] = {}
    warnings: List[str] = []

    for buffer in buffers or []:
        load_calls = [
            call
            for call in find_resource_method_calls(body, buffer["name"])
            if call["operation"] == "Load"
        ]
        if not load_calls:
            continue

        type_name = resource_value_type(buffer.get("elementType"))
        name = "{}{}".format(fallback_prefix, buffer["name"])
        if name not in fallback_setup:
            fallback_setup[name] = "{} {} = {};".format(type_name, name, zero_value(type_name))

        for call in load_calls:
            replacements.append((call["start"], call["end"], name))
            warnings.append("{}.Load uses neutral fallback {}".format(buffer["name"], name))

    return apply_replacements(body, replacements), list(fallback_setup.values()), warnings


def strip_opcode_side_effects(
    body: str,
    *,
    write_types: Dict[str, str],
    unsupported_re: Any,
) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """按 opcode 移除 write-only 副作用，并记录不支持的 read/atomic。"""
    write_records: Dict[int, Dict[str, Any]] = {}
    unsupported: List[Dict[str, Any]] = []
    output: List[str] = []

    for line_number, line in enumerate(body.splitlines(), 1):
        stripped = line.strip()
        opcode_match = re.match(r"(?P<opcode>[A-Za-z_]\w*)\b", stripped)
        opcode = opcode_match.group("opcode").lower() if opcode_match else ""

        if opcode in write_types:
            slot_match = re.search(r"\bu(?P<slot>\d+)(?:\.[xyzw]{1,4})?\b", stripped, re.IGNORECASE)
            if not slot_match:
                unsupported.append(
                    {
                        "operation": opcode,
                        "slot": None,
                        "register": None,
                        "line": line_number,
                        "reason": "UAV write register could not be parsed",
                    }
                )
                continue

            slot = int(slot_match.group("slot"))
            record = write_records.setdefault(
                slot,
                {
                    "slot": slot,
                    "register": "u{}".format(slot),
                    "resourceType": write_types[opcode],
                    "operations": [],
                    "writeCount": 0,
                    "policy": "ignored_write_only_side_effect",
                    "affectsMaterialOutputs": False,
                    "sideEffectReproduced": False,
                },
            )

            if opcode not in record["operations"]:
                record["operations"].append(opcode)
            record["writeCount"] += 1
            continue

        unsupported_match = unsupported_re.search(stripped) if unsupported_re else None
        if unsupported_match:
            slot_match = re.search(r"\bu(?P<slot>\d+)\b", stripped, re.IGNORECASE)
            slot = int(slot_match.group("slot")) if slot_match else None
            unsupported.append(
                {
                    "operation": unsupported_match.group(1).lower(),
                    "slot": slot,
                    "register": "u{}".format(slot) if slot is not None else None,
                    "line": line_number,
                    "reason": "UAV read/atomic/counter operation cannot be reproduced by a UE material",
                }
            )

        output.append(line)

    writes = [write_records[slot] for slot in sorted(write_records)]
    warnings = [
        (
            "{} UAV writes ({}, count={}) were removed; UE material preview "
            "does not reproduce UAV side effects"
        ).format(item["register"], ", ".join(item["operations"]), item["writeCount"])
        for item in writes
    ]

    return "\n".join(output), writes, unsupported, warnings


# =============================================================================
# Layout 生成、压缩与规范化
# =============================================================================

def _as_list(value: Any) -> List[Any]:
    """把可选字段稳定转成 list。"""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, set):
        return list(value)
    return [value]


def _sorted_int_list(values: Iterable[Any]) -> List[int]:
    """稳定输出整数列表。"""
    result: List[int] = []
    for value in values:
        try:
            result.append(int(value))
        except Exception:
            continue
    return sorted(set(result))


def normalize_texture_entries(texture_usages: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """统一 texture layout entry。"""
    result: List[Dict[str, Any]] = []
    for usage in sorted(texture_usages or [], key=lambda item: int(item.get("slot", 0))):
        if "slot" not in usage:
            continue
        entry = {
            "slot": int(usage["slot"]),
            "data": bool(usage.get("isDataTexture") or usage.get("data")),
        }
        if usage.get("usesSampleGrad") or usage.get("sampleGrad"):
            entry["sampleGrad"] = True
        result.append(entry)
    return result


def normalize_sampler_entries(
    sampler_uses: Optional[Sequence[Dict[str, Any]]],
    *,
    skip_missing_sampler: bool = False,
) -> List[Dict[str, Any]]:
    """统一 sampler layout entry。PC 可跳过 samplerSlot=None 的记录。"""
    result: List[Dict[str, Any]] = []
    for usage in sampler_uses or []:
        sampler_slot = usage.get("samplerSlot")
        if sampler_slot is None and skip_missing_sampler:
            continue
        if sampler_slot is None:
            sampler_slot = usage.get("textureSlot")
        if usage.get("textureSlot") is None or sampler_slot is None:
            continue
        result.append({
            "texture": int(usage["textureSlot"]),
            "sampler": int(sampler_slot),
            "owner": int(usage.get("samplerOwnerSlot", usage["textureSlot"])),
        })
    return sorted(result, key=lambda item: (item["texture"], item["sampler"], item["owner"]))


def normalize_buffer_entries(buffer_specs: Optional[Dict[int, Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """统一 buffer layout entry。"""
    result: List[Dict[str, Any]] = []
    for slot in sorted(buffer_specs or {}):
        spec = buffer_specs[slot] or {}
        item = {"slot": int(slot), "type": spec.get("type") or "Buffer"}
        if spec.get("stride") is not None:
            item["stride"] = spec["stride"]
        result.append(item)
    return result


def split_varying_and_system_entries(
    varying_inputs: Optional[Sequence[Dict[str, Any]]]
) -> Tuple[List[Dict[str, Any]], List[Any]]:
    """把 PC mixed varying_inputs 拆成普通 varying 和 system 输入。"""
    varyings: List[Dict[str, Any]] = []
    systems: List[Any] = []
    for item in varying_inputs or []:
        if "input" in item:
            varyings.append(item)
        elif "system" in item:
            systems.append(item["system"])
    return varyings, systems


def build_pc_converter_layout(
    *,
    data_width: int,
    cb_slots: Optional[Iterable[Any]] = None,
    buffer_specs: Optional[Dict[int, Dict[str, Any]]] = None,
    texture_usages: Optional[Sequence[Dict[str, Any]]] = None,
    sampler_uses: Optional[Sequence[Dict[str, Any]]] = None,
    varying_inputs: Optional[Sequence[Dict[str, Any]]] = None,
    fallbacks: Optional[Sequence[Dict[str, Any]]] = None,
    flags: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """PC converter layout 固定模板。"""
    return build_converter_layout(
        data_width=data_width,
        platform="pc",
        shader_format="dxbc",
        material_mode="pc_gbuffer",
        cb_slots=cb_slots,
        buffer_specs=buffer_specs,
        texture_usages=texture_usages,
        sampler_uses=sampler_uses,
        varying_inputs=varying_inputs,
        fallbacks=fallbacks or [],
        flags=flags or {},
        sampler_skip_missing=True,
    )


def build_mobile_converter_layout(
    *,
    data_width: int,
    cb_slots: Optional[Iterable[Any]] = None,
    texture_usages: Optional[Sequence[Dict[str, Any]]] = None,
    sampler_uses: Optional[Sequence[Dict[str, Any]]] = None,
    varying_entries: Optional[Sequence[Dict[str, Any]]] = None,
    systems: Optional[Sequence[Any]] = None,
    fallbacks: Optional[Sequence[Dict[str, Any]]] = None,
    flags: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Mobile converter layout 固定模板。"""
    normalized_varyings = [
        {
            "input": item["input"],
            "attribute": item["attribute"],
            "semantic": item.get("semantic", ""),
            "type": item["type"],
            "components": int(item["components"]),
            "channels": item.get("channels", ""),
        }
        for item in varying_entries or []
    ]

    return build_converter_layout(
        data_width=data_width,
        platform="mobile",
        shader_format="spirv",
        material_mode="mobile_final_color",
        cb_slots=cb_slots,
        buffer_entries=[],
        texture_usages=texture_usages,
        sampler_uses=sampler_uses,
        varying_entries=normalized_varyings,
        systems=systems or [],
        fallbacks=fallbacks or [],
        flags=flags or {},
    )


def build_converter_layout(
    *,
    data_width: int,
    platform: str,
    shader_format: str,
    material_mode: str,
    cb_slots: Optional[Iterable[Any]] = None,
    buffer_specs: Optional[Dict[int, Dict[str, Any]]] = None,
    buffer_entries: Optional[Sequence[Dict[str, Any]]] = None,
    texture_usages: Optional[Sequence[Dict[str, Any]]] = None,
    texture_entries: Optional[Sequence[Dict[str, Any]]] = None,
    sampler_uses: Optional[Sequence[Dict[str, Any]]] = None,
    sampler_entries: Optional[Sequence[Dict[str, Any]]] = None,
    varying_inputs: Optional[Sequence[Dict[str, Any]]] = None,
    varying_entries: Optional[Sequence[Dict[str, Any]]] = None,
    systems: Optional[Sequence[Any]] = None,
    fallbacks: Optional[Sequence[Dict[str, Any]]] = None,
    flags: Optional[Dict[str, Any]] = None,
    sampler_skip_missing: bool = False,
) -> Dict[str, Any]:
    """统一构造 PC/Mobile converter layout。"""
    auto_varyings: List[Dict[str, Any]] = []
    auto_systems: List[Any] = []
    if varying_entries is None and varying_inputs is not None:
        auto_varyings, auto_systems = split_varying_and_system_entries(varying_inputs)

    return normalize_layout(
        {
            "width": int(data_width),
            "cb": _sorted_int_list(cb_slots or []),
            "buffers": list(buffer_entries) if buffer_entries is not None else normalize_buffer_entries(buffer_specs),
            "textures": list(texture_entries) if texture_entries is not None else normalize_texture_entries(texture_usages),
            "samplers": list(sampler_entries) if sampler_entries is not None else normalize_sampler_entries(
                sampler_uses,
                skip_missing_sampler=sampler_skip_missing,
            ),
            "varyings": list(varying_entries) if varying_entries is not None else auto_varyings,
            "systems": list(systems) if systems is not None else auto_systems,
            "fallbacks": list(fallbacks or []),
            "flags": dict(flags or {}),
        },
        data_width=data_width,
        platform=platform,
        shader_format=shader_format,
        material_mode=material_mode,
    )


def compact_pc_layout_for_file(layout: Dict[str, Any]) -> Dict[str, Any]:
    """PC layout 写入文件前压缩 varying 字段，保持旧文件结构。"""
    compact = dict(layout)
    if "varyings" in compact:
        compact["varyings"] = [
            {
                "input": item["input"],
                "attribute": item["attribute"],
                "register": item.get("register"),
                "type": item["type"],
                "components": item["components"],
                "channels": item["channels"],
            }
            for item in compact["varyings"]
        ]
    return compact


def normalize_layout(
    layout: Optional[Dict[str, Any]],
    *,
    data_width: int,
    platform: str,
    shader_format: str,
    material_mode: str,
) -> Dict[str, Any]:
    """统一 converter layout 输出契约。"""
    source = dict(layout or {})

    systems = source.get("systems")
    if systems is None:
        systems = source.get("system")

    fallbacks = source.get("fallbacks")
    if fallbacks is None:
        fallbacks = source.get("mobileFallbacks")

    normalized: Dict[str, Any] = {
        "width": int(source.get("width") or data_width),
        "platform": str(source.get("platform") or platform),
        "shaderFormat": str(source.get("shaderFormat") or shader_format),
        "materialMode": str(source.get("materialMode") or material_mode),
        "cb": _sorted_int_list(source.get("cb") or []),
        "buffers": _as_list(source.get("buffers")),
        "textures": _as_list(source.get("textures")),
        "samplers": _as_list(source.get("samplers")),
        "varyings": _as_list(source.get("varyings")),
        "systems": _as_list(systems),
        "fallbacks": _as_list(fallbacks),
        "flags": dict(source.get("flags") or {}),
    }

    return normalized
