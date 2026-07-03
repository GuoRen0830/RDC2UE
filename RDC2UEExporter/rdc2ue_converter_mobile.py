#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RDC2UE Mobile HLSL converter.

把 SPIRV-Cross 生成的 Mobile Pixel Shader HLSL 转成 UE Custom 节点代码。
"""

import os
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

try:
    from .rdc2ue_module_loader import ensure_module_dir, load_sibling_module
except Exception:  # standalone / RenderDoc 顶层 reload
    from rdc2ue_module_loader import ensure_module_dir, load_sibling_module

_MODULE_DIR = ensure_module_dir(__file__)

_COMMON_REQUIRED_NAMES = [
    'DEFAULT_DATA_TEXTURE_WIDTH',
    'read_text',
    'remove_final_void_return',
    'semantic_matches',
    'remove_outer_indent',
    'extract_function_body',
    'parse_struct_fields',
    'parse_cbuffer_declarations',
    'parse_texture_declarations',
    'parse_sampler_declarations',
    'build_data_macros',
    'normalize_mobile_syntax',
    'build_output_setup',
    'rewrite_struct_member_references',
    'ConverterContextBase',
    'execute_converter_backend',
    'replace_cb_array_accesses',
    'rewrite_shader_inputs',
    'build_mobile_converter_layout',
    'TextureRewriteState',
    'safe_resource_value',
    'resource_value_type',
    'find_resource_method_calls',
    'apply_replacements',
    'collect_used_components',
    'replace_token',
    'assemble_mobile_final_color_hlsl',
    'validate_mobile_final_color_hlsl',
    'run_converter_pipeline',
    'write_context_outputs',
]

_COMMON = load_sibling_module(
    __file__,
    "rdc2ue_converter_common",
    caller_package=__package__,
    required_names=_COMMON_REQUIRED_NAMES,
)

def _bind_common_names() -> None:
    """把 common 中需要的公共函数绑定到本后端命名空间。"""
    for name in _COMMON_REQUIRED_NAMES:
        globals()[name] = getattr(_COMMON, name)


_bind_common_names()

# 语义化别名：保留后端代码里的平台语境，实际实现来自 common。
run_common_converter_pipeline = run_converter_pipeline


DEFAULT_OUTPUT_SUFFIX = "_ue_mobile_custom_bridge"

TEXTURE_TYPES = (
    "Texture1D",
    "Texture1DArray",
    "Texture2D",
    "Texture2DArray",
    "Texture2DMS",
    "Texture2DMSArray",
    "Texture3D",
    "TextureCube",
    "TextureCubeArray",
)

BUFFER_TYPES = (
    "Buffer",
    "StructuredBuffer",
    "ByteAddressBuffer",
)

# -----------------------------------------------------------------------------
# 基础文件与文本工具从 rdc2ue_converter_common 导入


# -----------------------------------------------------------------------------
# HLSL 结构解析


def parse_resources(source: str) -> Dict[str, Any]:
    """解析 Mobile 纹理、sampler 和 cbuffer 声明。"""
    textures = parse_texture_declarations(
        source,
        TEXTURE_TYPES,
        kind="t",
        default_element="float4",
        include_kind=False,
        include_category=False,
    )
    buffers = parse_texture_declarations(
        source,
        BUFFER_TYPES,
        kind="t",
        default_element="float4",
        include_kind=False,
        include_category=False,
    )
    return {
        "textures": textures,
        "buffers": buffers,
        "samplers": parse_sampler_declarations(source, as_slots=False),
        "constantBuffers": parse_cbuffer_declarations(
            source,
            member_type_pattern=r"(?:float|half|double|int|uint)[1-4]?",
            allow_packoffset=True,
        ),
    }


# -----------------------------------------------------------------------------
# cbuffer 转 CBData

def replace_cb_accesses(body: str, cbuffers: Sequence[Dict[str, Any]]) -> Tuple[str, Set[int]]:
    """Mobile cbuffer 数组访问替换；公共扫描逻辑在 common。"""
    return replace_cb_array_accesses(
        body,
        cbuffers,
        include_decompiler_names=False,
        cast_index_to_int=False,
    )


# -----------------------------------------------------------------------------
# Texture2D PNG 与 mobile fallback


def fallback_value_for_texture(texture: Dict[str, Any]) -> str:
    """非 PNG 资源的中性值。"""
    name = str(texture.get("name") or "").lower()
    if "prtlighting" in name or "packedprtradiance" in name:
        return "float4(1.0, 1.0, 1.0, 1.0)"
    if "reflectioncapture" in name:
        return "float4(0.1, 0.1, 0.1, 1.0)"
    return safe_resource_value(texture.get("elementType") or "float4")


def fallback_type_for_buffer_load(buffer: Dict[str, Any], operation: str) -> str:
    """不支持的 Buffer.Load 返回类型。"""
    if str(buffer.get("type") or "") == "ByteAddressBuffer":
        op = str(operation or "")
        if op == "Load2":
            return "uint2"
        if op == "Load3":
            return "uint3"
        if op == "Load4":
            return "uint4"
        return "uint"
    return resource_value_type(buffer.get("elementType") or "float4")


def replace_buffer_accesses(
    body: str,
    resources: Dict[str, Any],
) -> Tuple[str, List[str], List[str]]:
    """Mobile 不导出 Buffer，统一替换为 PC 风格中性值。"""
    replacements: List[Tuple[int, int, str]] = []
    setup_lines: Dict[str, str] = {}
    warnings: List[str] = []

    for buffer in resources.get("buffers", []) or []:
        for call in find_resource_method_calls(body, buffer["name"]):
            operation = str(call.get("operation") or "")
            if operation not in {"Load", "Load2", "Load3", "Load4"}:
                continue

            type_name = fallback_type_for_buffer_load(buffer, operation)
            local_name = "RDC_UnsupportedBuffer_{}_{}".format(buffer["name"], operation)
            if local_name not in setup_lines:
                setup_lines[local_name] = "{} {} = {};".format(
                    type_name,
                    local_name,
                    safe_resource_value(type_name),
                )
            replacements.append((call["start"], call["end"], local_name))
            warnings.append(
                "{}.{} uses neutral fallback {}".format(
                    buffer["name"],
                    operation,
                    local_name,
                )
            )

    return apply_replacements(body, replacements), list(setup_lines.values()), warnings


def replace_texture_accesses(
    body: str,
    resources: Dict[str, Any],
) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """替换 Mobile 纹理调用。"""
    state = TextureRewriteState(resources)

    for texture, call in state.iter_texture_calls(body):
        operation = call["operation"]
        arguments = call["arguments"]

        if state.uses_comparison_sampler(operation, arguments):
            replacement = state.add_value_fallback(texture, operation, "1.0", "shadow compare")
            state.add_replacement(call, replacement)
            continue

        if texture.get("type") != "Texture2D":
            replacement = state.add_value_fallback(
                texture,
                operation,
                fallback_value_for_texture(texture),
                "non-Texture2D mobile resource",
            )
            state.add_replacement(call, replacement)
            continue

        replacement_info = state.make_texture2d_replacement(
            texture,
            operation,
            arguments,
            load_mode="mobile",
        )

        if replacement_info is None:
            replacement = state.add_value_fallback(
                texture,
                operation,
                "float4(0.0, 0.0, 0.0, 1.0)",
                "unsupported Texture2D operation",
            )
            state.add_replacement(call, replacement)
            continue

        state.add_replacement(call, replacement_info["replacement"])
        if replacement_info["kind"] == "load":
            state.record_texture_operation(int(texture["slot"]), operation)
        else:
            state.record_sample_use(
                texture,
                operation,
                int(replacement_info["ownerSlot"]),
                replacement_info.get("sourceSamplerSlot"),
            )

    return state.finish(body, fallback_mode="records", skip_missing_sampler=True)



# -----------------------------------------------------------------------------
# Mobile 光照前材质色截断

_ASSIGN_RE = re.compile(
    r"(?m)^\s*(?:[A-Za-z_][A-Za-z0-9_<>]*\s+)?(?P<lhs>[vfhb]\d+)\s*=\s*(?P<rhs>[^;]+);"
)


class _Assignment(object):
    """保存一条简单变量赋值。"""

    def __init__(self, lhs: str, rhs: str, start: int, end: int) -> None:
        self.lhs = lhs
        self.rhs = rhs.strip()
        self.start = int(start)
        self.end = int(end)


def _strip_float_suffix(text: str) -> str:
    return re.sub(r"(?<=\d)\.0f|(?<=\d)f", lambda m: m.group(0).replace("f", ""), text)


def _compact_expr(text: str) -> str:
    return re.sub(r"\s+", "", _strip_float_suffix(text or "")).lower()


def _is_zero_expr(expr: str) -> bool:
    """跳过 float3(0,0,0) / 0.xxx 这类初始化。"""
    text = _compact_expr(expr)
    if text in {"0", "0.0"}:
        return True
    if re.fullmatch(r"0(?:\.0)?\.(?:x|y|z|w){1,4}", text):
        return True
    if re.fullmatch(r"(?:float|half|double|int|uint)[1-4]?\(0(?:\.0)?(?:,0(?:\.0)?)*\)", text):
        return True
    return False


def _parse_assignments(body: str) -> Tuple[List[_Assignment], Dict[str, List[_Assignment]]]:
    items: List[_Assignment] = []
    by_lhs: Dict[str, List[_Assignment]] = {}
    for match in _ASSIGN_RE.finditer(body):
        item = _Assignment(match.group("lhs"), match.group("rhs"), match.start(), match.end())
        items.append(item)
        by_lhs.setdefault(item.lhs, []).append(item)
    return items, by_lhs


def _first_meaningful_assignment(by_lhs: Dict[str, List[_Assignment]], var_name: str) -> Optional[_Assignment]:
    for item in by_lhs.get(var_name, []) or []:
        if not _is_zero_expr(item.rhs):
            return item
    return None


def _find_final_accumulator(body: str) -> Optional[str]:
    """找最终 fog/曝光前的 lighting accumulator。"""
    pattern = re.compile(r"\(\s*(v\d+)\s*\*\s*v\d+\.www\s*\)\s*\+\s*v\d+\.xyz")
    matches = list(pattern.finditer(body))
    if matches:
        return matches[-1].group(1)
    return None


def _single_var(expr: str) -> Optional[str]:
    match = re.fullmatch(r"\s*(v\d+)\s*", expr or "")
    return match.group(1) if match else None


def _first_var(expr: str) -> Optional[str]:
    match = re.search(r"\b(v\d+)\b", expr or "")
    return match.group(1) if match else None


def _expr_base_var(expr: str) -> Optional[str]:
    match = re.search(r"\b(v\d+)\b", expr or "")
    return match.group(1) if match else None


_ALBEDO_EXPR = r"(v\d+(?:\.(?:x|y|z|w|r|g|b|a){3,4})?)"


def _material_from_lighting_expr(expr: str) -> Optional[str]:
    """识别第一段光照乘材质色。

    兼容当前 mobile 植被常见几类形态：
      (vLight * hMask.xxx) * vMaterial
      (vLight * vMaterial) * float3(h,h,h)
      base + ((vLight * scalar) * vMaterial)

    其中 vMaterial 允许是变量，也允许是 v8.xyz 这类直接贴图色 swizzle。
    """
    text = (expr or "").strip()

    scalar = (
        r"(?:"
        r"h\d+\.xxx|"
        r"v\d+\.www|"
        r"float3\(\s*h\d+\s*,\s*h\d+\s*,\s*h\d+\s*\)|"
        r"float3\(\s*f\d+\s*,\s*f\d+\s*,\s*f\d+\s*\)|"
        r"min\(\s*h\d+\s*,\s*1(?:\.0f?)?\s*\)\.xxx"
        r")"
    )

    patterns = [
        r"\(\s*v\d+\s*\*\s*h\d+\.xxx\s*\)\s*\*\s*" + _ALBEDO_EXPR,
        r"\(\s*v\d+\s*\*\s*float3\(\s*h\d+\s*,\s*h\d+\s*,\s*h\d+\s*\)\s*\)\s*\*\s*" + _ALBEDO_EXPR,
        r"\(\s*v\d+\s*\*\s*" + _ALBEDO_EXPR + r"\s*\)\s*\*\s*" + scalar,
        r"\w+\d*\s*\+\s*\(\(\s*v\d+\s*\*\s*" + scalar + r"\s*\)\s*\*\s*" + _ALBEDO_EXPR + r"\s*\)",
        r"\w+\d*\s*\+\s*\(\(\s*v\d+\s*\*\s*" + _ALBEDO_EXPR + r"\s*\)\s*\*\s*" + scalar + r"\s*\)",
    ]

    for pattern in patterns:
        matches = list(re.finditer(pattern, text))
        if matches:
            return matches[-1].group(1)

    return None


def _unwrap_diffuse_split(by_lhs: Dict[str, List[_Assignment]], material: str) -> str:
    """如果 material 是 base - base * metallic，返回 split 前 base。"""
    material_var = _expr_base_var(material)
    if not material_var or material_var != material:
        return material

    assign = _first_meaningful_assignment(by_lhs, material_var)
    if assign is None:
        return material

    expr = assign.rhs.strip()
    pattern = re.compile(
        r"^(?P<base>v\d+)\s*\+\s*\(-\(\s*(?P=base)\s*\*\s*"
        r"(?:h\d+\.xxx|float3\(\s*h\d+\s*,\s*h\d+\s*,\s*h\d+\s*\))\s*\)\)$"
    )
    match = pattern.match(expr)
    return match.group("base") if match else material



def _last_assignment_end_before(
    by_lhs: Dict[str, List[_Assignment]],
    var_name: str,
    limit: int,
) -> Optional[int]:
    """返回 var 在 limit 前最后一条有效赋值结束位置。"""
    result = None
    for item in by_lhs.get(var_name, []) or []:
        if item.end <= limit and not _is_zero_expr(item.rhs):
            result = item.end
    return result


def _trace_lighting_material(
    accumulator: str,
    by_lhs: Dict[str, List[_Assignment]],
    max_depth: int = 8,
) -> Tuple[Optional[str], Optional[_Assignment]]:
    """从 accumulator 第一段有效赋值追到 Lighting * Material。"""
    current = accumulator
    visited: Set[str] = set()
    last_assign: Optional[_Assignment] = None

    for _ in range(max_depth):
        if current in visited:
            break
        visited.add(current)

        assign = _first_meaningful_assignment(by_lhs, current)
        if assign is None:
            break
        last_assign = assign
        expr = assign.rhs.strip()

        material = _material_from_lighting_expr(expr)
        if material:
            return material, assign

        # 有些 shader 先把已有光照项赋给 accumulator，后面再用
        # accumulator = old + ((light * mask) * material)。先扫同一个 accumulator
        # 后续赋值，避免被第一条单变量赋值带偏。
        for later in by_lhs.get(current, []) or []:
            if later is assign or _is_zero_expr(later.rhs):
                continue
            material = _material_from_lighting_expr(later.rhs)
            if material:
                return material, later

        single = _single_var(expr)
        if single:
            current = single
            continue

        first = _first_var(expr)
        if first and first != current:
            current = first
            continue

        break

    return None, last_assign


def find_mobile_albedo_candidate(body: str) -> Dict[str, Any]:
    """识别当前 mobile shader 的光照前材质色。

    返回结构：
      found: 是否成功
      expression: 应 return 的 float3 变量
      cut_end: 截断 body 的位置，保留到第一段 lighting seed 赋值之后
    """
    _items, by_lhs = _parse_assignments(body)
    accumulator = _find_final_accumulator(body)
    if not accumulator:
        return {"found": False, "reason": "final accumulator not found"}

    material, seed_assign = _trace_lighting_material(accumulator, by_lhs)
    if not material or seed_assign is None:
        return {
            "found": False,
            "reason": "lighting material not found",
            "accumulator": accumulator,
        }

    base = _unwrap_diffuse_split(by_lhs, material)
    base_var = _expr_base_var(base)
    material_var = _expr_base_var(material)

    cut_end = None
    if base_var:
        cut_end = _last_assignment_end_before(by_lhs, base_var, seed_assign.end)
    if cut_end is None and material_var:
        cut_end = _last_assignment_end_before(by_lhs, material_var, seed_assign.end)
    if cut_end is None:
        cut_end = seed_assign.end

    return {
        "found": True,
        "accumulator": accumulator,
        "seed": seed_assign.lhs,
        "material": material,
        "expression": base,
        "unwrappedDiffuseSplit": base != material,
        "cut_end": cut_end,
    }


def _skip_ws(source: str, pos: int) -> int:
    """跳过空白字符。"""
    while pos < len(source) and source[pos].isspace():
        pos += 1
    return pos


def _is_keyword_at(source: str, pos: int, keyword: str) -> bool:
    """判断 pos 处是否是独立关键字。"""
    if pos < 0:
        return False

    end = pos + len(keyword)
    if source[pos:end] != keyword:
        return False

    before = source[pos - 1] if pos > 0 else ""
    after = source[end] if end < len(source) else ""
    return not (before.isalnum() or before == "_") and not (after.isalnum() or after == "_")


def _find_matching_char(source: str, open_pos: int, open_ch: str, close_ch: str) -> int:
    """查找匹配括号；生成的 HLSL 基本不含字符串，按字符级扫描即可。"""
    if open_pos < 0 or open_pos >= len(source) or source[open_pos] != open_ch:
        return -1

    depth = 0
    i = open_pos
    while i < len(source):
        ch = source[i]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1

    return -1


def _consume_statement_or_block(source: str, pos: int) -> int:
    """从 pos 开始吃掉一个完整语句/代码块，用于把 cut 点推到合法边界。"""
    pos = _skip_ws(source, pos)
    if pos >= len(source):
        return len(source)

    if source[pos] == "{":
        close_pos = _find_matching_char(source, pos, "{", "}")
        return len(source) if close_pos < 0 else close_pos + 1

    if _is_keyword_at(source, pos, "if"):
        open_paren = source.find("(", pos + 2)
        close_paren = _find_matching_char(source, open_paren, "(", ")")
        if close_paren < 0:
            return len(source)

        end = _consume_statement_or_block(source, close_paren + 1)
        end = _consume_following_else_chain(source, end)
        return end

    semi = source.find(";", pos)
    return len(source) if semi < 0 else semi + 1


def _consume_following_else_chain(source: str, pos: int) -> int:
    """如果 cut 边界后紧跟 else/else if，把完整 else 链也纳入。"""
    end = pos
    while True:
        p = _skip_ws(source, end)
        if not _is_keyword_at(source, p, "else"):
            return end

        end = _consume_statement_or_block(source, p + 4)


def _brace_balance_until(source: str, end: int) -> int:
    """统计 end 之前未闭合的大括号数量。"""
    balance = 0
    end = max(0, min(end, len(source)))

    for ch in source[:end]:
        if ch == "{":
            balance += 1
        elif ch == "}":
            balance -= 1

    return balance


def _advance_cut_end_to_safe_boundary(body: str, cut_end: int) -> int:
    """把截断点推进到语法安全位置，避免截在 if/else 代码块内部。"""
    cut_end = max(0, min(cut_end, len(body)))
    balance = _brace_balance_until(body, cut_end)

    if balance <= 0:
        return _consume_following_else_chain(body, cut_end)

    i = cut_end
    while i < len(body) and balance > 0:
        ch = body[i]
        if ch == "{":
            balance += 1
        elif ch == "}":
            balance -= 1
        i += 1

    return _consume_following_else_chain(body, i)


def _strip_scan_comments(text: str) -> str:
    """仅用于语义扫描：去掉注释，避免注释里的 discard 被误判。"""
    text = re.sub(r"/\*.*?\*/", "", text or "", flags=re.DOTALL)
    return re.sub(r"//.*?$", "", text, flags=re.MULTILINE)


def _has_discard_statement(text: str) -> bool:
    """只把真实 discard; 语句视为 masked 依据。"""
    return bool(re.search(r"\bdiscard\s*;", _strip_scan_comments(text)))


def _declared_vector_components(body: str) -> Dict[str, int]:
    """收集 vN 临时变量声明的分量数，用于避免 float3.w 这类无效 alpha。"""
    result: Dict[str, int] = {}
    for match in re.finditer(r"\b(float|half|int|uint|bool)([1-4])?\s+(v\d+)\b", body or ""):
        result[match.group(3)] = int(match.group(2) or "1")
    return result


def _alpha_expr_is_valid(alpha_expr: Optional[str], components: Dict[str, int]) -> bool:
    """保守校验 alpha 表达式，避免生成 v23.w 但 v23 是 float3。"""
    if not alpha_expr:
        return False

    expr = alpha_expr.strip()
    if expr in {"1", "1.0", "1.0f"}:
        return True

    for match in re.finditer(r"\b(v\d+)\s*\.\s*([xyzwrgba])\b", expr, flags=re.IGNORECASE):
        var_name = match.group(1)
        comp = match.group(2).lower()
        count = components.get(var_name)
        if count is None:
            continue
        needed = {
            "x": 1, "r": 1,
            "y": 2, "g": 2,
            "z": 3, "b": 3,
            "w": 4, "a": 4,
        }.get(comp, 4)
        if count < needed:
            return False
    return True


def _choose_valid_alpha(alpha_expr: Optional[str], components: Dict[str, int]) -> Optional[str]:
    return alpha_expr if _alpha_expr_is_valid(alpha_expr, components) else None


def _swizzled_alpha(expr: str) -> Optional[str]:
    """v12.xyz/rgb 形式直接映射到 v12.w/a。"""
    match = re.fullmatch(r"\s*(v\d+)\.(?P<swz>[xyzwrgba]{3,4})\s*", expr or "")
    if not match:
        return None
    swz = match.group("swz").lower()
    if swz in {"xyz", "rgb", "xyzz", "rgba"}:
        return match.group(1) + (".a" if "r" in swz else ".w")
    return None


def _assignment_is_texture_sample(rhs: str) -> bool:
    return bool(re.search(r"\bTexture2DSample(?:Grad|Level|Bias)?\s*\(", rhs or ""))


def _find_texture_sample_alpha_source(
    expr: str,
    by_lhs: Dict[str, List[_Assignment]],
    max_depth: int = 8,
) -> Optional[str]:
    """从 baseColor 表达式反查同一张贴图的 alpha。

    只做保守的数据流：
      v8.xyz -> v8.w
      v47 = lerp(v25.xyz, ...) 且 v25 是 Texture2DSample -> v25.w
      v68 = v57 - v57 * scalar -> 继续追 v57
    找不到就返回 None，外层会退回 1。
    """
    direct = _swizzled_alpha(expr)
    if direct:
        return direct

    var_name = _expr_base_var(expr)
    if not var_name:
        return None

    visited: Set[str] = set()
    queue: List[str] = [var_name]

    while queue and len(visited) < max_depth:
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)

        assign = _first_meaningful_assignment(by_lhs, current)
        if assign is None:
            continue

        rhs = assign.rhs.strip()
        if _assignment_is_texture_sample(rhs):
            return current + ".w"

        for swz in re.findall(r"\b(v\d+)\.(?:xyz|rgb)\b", rhs):
            swz_assign = _first_meaningful_assignment(by_lhs, swz)
            if swz_assign is not None and _assignment_is_texture_sample(swz_assign.rhs):
                return swz + ".w"
            if swz not in visited:
                queue.append(swz)

        for dep in re.findall(r"\b(v\d+)\b", rhs):
            if dep != current and dep not in visited:
                queue.append(dep)

    return None


def _find_inline_texture_sample_rgb(expr: str) -> Optional[str]:
    """识别 Texture2DSample(...).w/.a 后，复用同一次采样的 rgb。"""
    text = expr or ""
    for name in ("Texture2DSampleGrad", "Texture2DSampleLevel", "Texture2DSampleBias", "Texture2DSample"):
        pos = 0
        while True:
            idx = text.find(name + "(", pos)
            if idx < 0:
                break
            open_pos = text.find("(", idx)
            close_pos = _find_matching_char(text, open_pos, "(", ")")
            if close_pos < 0:
                break
            suffix = text[close_pos + 1:close_pos + 3].lower()
            if suffix in {".w", ".a"}:
                return text[idx:close_pos + 1].strip() + ".xyz"
            pos = close_pos + 1
    return None


def _find_inline_texture_sample_value(expr: str) -> Optional[str]:
    """返回表达式里的第一次 Texture2DSample* 调用本体。"""
    text = expr or ""
    for name in ("Texture2DSampleGrad", "Texture2DSampleLevel", "Texture2DSampleBias", "Texture2DSample"):
        pos = 0
        while True:
            idx = text.find(name + "(", pos)
            if idx < 0:
                break
            open_pos = text.find("(", idx)
            close_pos = _find_matching_char(text, open_pos, "(", ")")
            if close_pos < 0:
                break
            return text[idx:close_pos + 1].strip()
    return None


def _find_texture_rgb_source_from_expr(
    expr: str,
    by_lhs: Dict[str, List[_Assignment]],
    components: Dict[str, int],
    max_depth: int = 12,
) -> Optional[str]:
    """从 alpha/opacity 表达式反查最可能的同纹理 RGB。"""
    if not expr:
        return None

    inline_rgb = _find_inline_texture_sample_rgb(expr)
    if inline_rgb:
        return inline_rgb

    inline_value = _find_inline_texture_sample_value(expr)
    if inline_value and re.search(r"\.(?:w|a)\b", expr, flags=re.IGNORECASE):
        return inline_value + ".xyz"

    direct = re.fullmatch(r"\s*(v\d+)\s*\.\s*(?:w|a)\s*", expr, flags=re.IGNORECASE)
    queue: List[str] = []
    if direct:
        queue.append(direct.group(1))
    else:
        queue.extend(re.findall(r"\b([vfh]\d+)\b", expr or ""))

    visited: Set[str] = set()
    while queue and len(visited) < max_depth:
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)

        assign = _first_meaningful_assignment(by_lhs, current)
        if assign is None:
            continue

        rhs = assign.rhs.strip()
        inline_rgb = _find_inline_texture_sample_rgb(rhs)
        if inline_rgb:
            return inline_rgb

        inline_value = _find_inline_texture_sample_value(rhs)
        if inline_value:
            # current 是 float4 采样结果时优先 current.xyz；标量承接 .w 时用内联采样 xyz。
            if components.get(current, 1) >= 3 and not re.search(r"\.(?:w|a)\b", rhs, flags=re.IGNORECASE):
                return current + ".xyz"
            return inline_value + ".xyz"

        for dep in re.findall(r"\b([vfh]\d+)\b", rhs):
            if dep != current and dep not in visited:
                queue.append(dep)

    return None


def _infer_rgb_from_alpha_expr(
    alpha_expr: Optional[str],
    by_lhs: Dict[str, List[_Assignment]],
    components: Dict[str, int],
) -> Optional[str]:
    """从 alpha 反推同纹理 RGB，用于 mobile 植被纯黑兜底。"""
    return _find_texture_rgb_source_from_expr(alpha_expr or "", by_lhs, components)


def _find_inline_texture_sample_alpha(expr: str) -> Optional[str]:
    """识别 Texture2DSample(...).w / .a 这种内联 alpha 表达式。"""
    text = expr or ""
    for name in ("Texture2DSampleGrad", "Texture2DSampleLevel", "Texture2DSampleBias", "Texture2DSample"):
        pos = 0
        while True:
            idx = text.find(name + "(", pos)
            if idx < 0:
                break
            open_pos = text.find("(", idx)
            close_pos = _find_matching_char(text, open_pos, "(", ")")
            if close_pos < 0:
                break
            suffix = text[close_pos + 1:close_pos + 3].lower()
            if suffix in {".w", ".a"}:
                return text[idx:close_pos + 3].strip()
            pos = close_pos + 1
    return None


def _infer_alpha_from_mask_hint(body: str) -> Optional[str]:
    """从 base pass 中常见的 alpha-mask 提示推断 mask 值。"""
    alpha_token = r"(?:v\d+\.(?:w|a)|[fh]\d+)"
    small_step = re.compile(
        r"step\(\s*(?P<alpha>" + alpha_token + r")\s*,\s*"
        r"(?P<thresh>[0-9]+(?:\.[0-9]+)?(?:e[-+]?[0-9]+)?f?)\s*\)",
        re.IGNORECASE,
    )
    for match in small_step.finditer(body or ""):
        try:
            threshold = float(match.group("thresh").rstrip("fF"))
        except Exception:
            threshold = 1.0
        if threshold <= 0.15:
            return match.group("alpha")

    # 兼容少量直接用 alpha + (-threshold) 的非 discard 中间表达式。
    compare = re.compile(
        r"(?P<alpha>" + alpha_token + r")\s*\+\s*\(-(?P<thresh>[0-9]+(?:\.[0-9]+)?f?)\)",
        re.IGNORECASE,
    )
    for match in compare.finditer(body or ""):
        try:
            threshold = float(match.group("thresh").rstrip("fF"))
        except Exception:
            threshold = 1.0
        if threshold <= 0.5:
            return match.group("alpha")

    return None


def _iter_discard_conditions(body: str) -> List[str]:
    """提取 if(condition){ discard; } / if(condition) discard; 的 condition。"""
    conditions: List[str] = []
    pos = 0
    while True:
        match = re.search(r"\bif\s*\(", body[pos:])
        if not match:
            break

        if_pos = pos + match.start()
        open_paren = body.find("(", if_pos)
        close_paren = _find_matching_char(body, open_paren, "(", ")")
        if close_paren < 0:
            pos = if_pos + 2
            continue

        after = _skip_ws(body, close_paren + 1)
        has_discard = False
        end_pos = after
        if after < len(body) and body[after] == "{":
            close_brace = _find_matching_char(body, after, "{", "}")
            if close_brace >= 0:
                has_discard = bool(re.search(r"\bdiscard\s*;", body[after:close_brace + 1]))
                end_pos = close_brace + 1
        else:
            semi = body.find(";", after)
            if semi >= 0:
                has_discard = bool(re.search(r"^\s*discard\s*;", body[after:semi + 1]))
                end_pos = semi + 1

        if has_discard:
            conditions.append(body[open_paren + 1:close_paren].strip())
        pos = max(end_pos, close_paren + 1)

    return conditions


def _infer_alpha_from_discard(body: str) -> Optional[str]:
    """从 discard 条件里找最像 opacity mask 的分量。"""
    _items, by_lhs = _parse_assignments(body)
    components = _declared_vector_components(body)
    result = None
    for cond in _iter_discard_conditions(body):
        # 忽略 dither bool/float(b9) 这类条件；优先拿真实纹理 alpha。
        inline = _find_inline_texture_sample_alpha(cond)
        if inline:
            result = inline
            continue

        comps = re.findall(r"\b(v\d+\.(?:[wa]))\b", cond, flags=re.IGNORECASE)
        if comps:
            result = comps[-1]
            continue

        # Mobile 植被经常把采样 alpha 经 h44/f34 等标量中转后再 discard。
        # 只有能沿依赖追回 Texture2DSample*.a/w 的标量才作为 mask，避免 dither bool 干扰。
        scalars = re.findall(r"\b([fh]\d+)\b", cond, flags=re.IGNORECASE)
        for scalar in reversed(scalars):
            if _find_texture_rgb_source_from_expr(scalar, by_lhs, components):
                result = scalar
                break
    return result


def _infer_mobile_alpha_expr(
    body: str,
    color_expr: Optional[str] = None,
    by_lhs: Optional[Dict[str, List[_Assignment]]] = None,
) -> str:
    """推断 mobile 输出 alpha。失败或表达式非法时返回 1，保证不会编译黑。"""
    if by_lhs is None:
        _items, by_lhs = _parse_assignments(body)

    components = _declared_vector_components(body)

    alpha = _choose_valid_alpha(_infer_alpha_from_discard(body), components)
    if alpha:
        return alpha

    alpha = _choose_valid_alpha(_infer_alpha_from_mask_hint(body), components)
    if alpha:
        return alpha

    if color_expr:
        alpha = _choose_valid_alpha(
            _find_texture_sample_alpha_source(color_expr, by_lhs),
            components,
        )
        if alpha:
            return alpha

    return "1.0"


def _strip_discard_statements(body: str) -> str:
    """Custom 节点里不保留 discard，裁剪统一交给 UE OpacityMask。"""
    return re.sub(r"\bdiscard\s*;", "/* RDC2UE: discard removed; OpacityMask handles clipping */;", body)


def _append_mobile_alpha_assignment(body: str, alpha_expr: str) -> str:
    """无 albedo cut 时也把 out_Target0.a 修正为推断 alpha。"""
    body = body.rstrip()
    body += "\n\n// Mobile opacity approximation for masked materials."
    body += "\nout_Target0.w = {};".format(alpha_expr or "1.0")
    return body


def _append_mobile_color_alpha_assignment(body: str, rgb_expr: str, alpha_expr: str) -> str:
    """无 lighting 识别时，用 alpha 所在贴图 RGB 作为植被颜色兜底。"""
    body = body.rstrip()
    body += "\n\n// Mobile fallback albedo from opacity/base texture."
    body += "\nout_Target0 = float4({}, {});".format(rgb_expr or "out_Target0.rgb", alpha_expr or "1.0")
    return body


def apply_mobile_albedo_cut(body: str) -> Tuple[str, Dict[str, Any]]:
    """把 mobile final color 截断为光照前材质色。失败则保持原 final color。"""
    info = find_mobile_albedo_candidate(body)
    if not info.get("found"):
        _items, by_lhs = _parse_assignments(body)
        components = _declared_vector_components(body)
        alpha_expr = _infer_mobile_alpha_expr(body, None, by_lhs)
        rgb_expr = _infer_rgb_from_alpha_expr(alpha_expr, by_lhs, components)
        info["alphaExpression"] = alpha_expr
        if rgb_expr:
            info["fallbackRgbExpression"] = rgb_expr
            return _append_mobile_color_alpha_assignment(body, rgb_expr, alpha_expr), info
        return _append_mobile_alpha_assignment(body, alpha_expr), info

    expr = str(info.get("expression") or "out_Target0.rgb")
    raw_cut_end = int(info.get("cut_end") or len(body))
    cut_end = _advance_cut_end_to_safe_boundary(body, raw_cut_end)

    _items, by_lhs = _parse_assignments(body)
    alpha_expr = _infer_mobile_alpha_expr(body, expr, by_lhs)

    info["raw_cut_end"] = raw_cut_end
    info["cut_end"] = cut_end
    info["cutEndAdjusted"] = cut_end != raw_cut_end
    info["alphaExpression"] = alpha_expr

    trimmed = body[:cut_end].rstrip()
    trimmed += "\n\n// Mobile albedo approximation: cut before scene lighting/fog/tone mapping."
    trimmed += "\nout_Target0 = float4({}, {});".format(expr, alpha_expr)
    return trimmed, info


# -----------------------------------------------------------------------------
# Varying / system input


def mobile_special_input_handler(field: Dict[str, Any], _body: str) -> Optional[Dict[str, Any]]:
    """Mobile 特殊输入映射：gl_FragCoord / gl_FrontFacing。"""
    name = str(field.get("name") or "")
    semantic = str(field.get("semantic") or "")
    semantic_upper = semantic.upper()

    if name == "gl_FragCoord" or semantic_matches(semantic, "SV_Position"):
        # 复刻 SPIRV-Cross main() 包装层：gl_FragCoord.w = 1 / w。
        return {
            "replacement": "gl_FragCoord",
            "setup": [
                "float4 gl_FragCoord = Parameters.SvPosition;",
                "gl_FragCoord.w = 1.0 / max(gl_FragCoord.w, 1.0e-8);",
            ],
        }

    if name == "gl_FrontFacing" or semantic_upper == "SV_ISFRONTFACE":
        return {
            "replacement": "gl_FrontFacing",
            "setup": ["bool gl_FrontFacing = (FrontFace >= 0.0);"],
            "systems": ["FrontFace"],
        }

    # Mobile 和 PC 一样：固定的切线/法线槽位走标准 mesh 属性，不再占 UV varying。
    # SPIRV-Cross 的 PS 输入 semantic 是 TEXCOORD0/1，真实槽位名在字段名里。
    if name == "in_TEXCOORD10":
        return {
            "replacement": "RDC_WorldTangent",
            "setup": [
                "float3 RDC_TangentX = Parameters.TangentToWorld[0];",
                "float3 RDC_TangentZ = Parameters.TangentToWorld[2];",
                (
                    "float RDC_TangentSign = (dot(cross(RDC_TangentZ, "
                    "RDC_TangentX), Parameters.TangentToWorld[1]) >= 0.0) "
                    "? 1.0 : -1.0;"
                ),
                "float4 RDC_WorldTangent = float4(RDC_TangentX, RDC_TangentSign);",
            ],
        }

    return None


def rewrite_mobile_texcoord11_input(
    body: str,
    input_fields: Sequence[Dict[str, Any]],
) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    """Mobile 固定 normal 槽位的分量级处理。"""
    field = None
    for item in input_fields or []:
        if str(item.get("name") or "") == "in_TEXCOORD11":
            field = item
            break

    if field is None:
        return body, [], []

    name = "in_TEXCOORD11"
    source_name = "stage_input.in_TEXCOORD11"
    has_source_ref = re.search(r"\b{}\b".format(re.escape(source_name)), body)
    has_name_ref = re.search(r"\b{}\b".format(re.escape(name)), body)
    if not has_source_ref and not has_name_ref:
        return body, [], []

    read_name = source_name if has_source_ref else name
    hlsl_type = str(field.get("type") or "float4")
    declared_count = int(field.get("components") or _COMMON.parse_type_components(hlsl_type))
    used_components = collect_used_components(read_name, body, declared_count)
    if not used_components:
        return body, [], []

    w_used = 3 in used_components
    # 未显式读取 w 时用 1.0，比 0.0 更接近常见 mask/sign 默认值；
    # 显式读取 w 时仍保留原始 varying，不额外污染协议。
    w_value = "IN_TEXCOORD11Data" if w_used else "1.0"

    setup_lines = [
        "float4 in_TEXCOORD11 = float4(Parameters.TangentToWorld[2], {});".format(w_value),
    ]

    varyings: List[Dict[str, Any]] = []
    if w_used:
        varyings.append({
            "input": "IN_TEXCOORD11Data",
            "attribute": "IN_TEXCOORD11",
            "semantic": str(field.get("semantic") or ""),
            "type": "float",
            "components": 1,
            "channels": "w",
        })

    result = replace_token(body, read_name, name)
    if read_name != name:
        result = replace_token(result, name, name)

    return result, setup_lines, varyings


def rewrite_mobile_inputs(
    body: str,
    input_fields: Sequence[Dict[str, Any]],
) -> Tuple[str, List[str], List[Dict[str, Any]], List[str]]:
    """改写 SPIRV-Cross input；公共 varying 裁剪逻辑在 common。"""
    texcoord11_body, texcoord11_setup, texcoord11_varyings = rewrite_mobile_texcoord11_input(
        body,
        input_fields,
    )

    remaining_fields = [
        item for item in input_fields
        if str(item.get("name") or "") != "in_TEXCOORD11"
    ]

    result, setup_lines, varyings, systems = rewrite_shader_inputs(
        texcoord11_body,
        remaining_fields,
        special_handler=mobile_special_input_handler,
        attribute_name_func=lambda item: str(item.get("name", "")).upper(),
        replacement_name_func=lambda item, _attribute_name: str(item.get("name", "")),
        setup_variable_name_func=lambda item, _attribute_name: str(item.get("name", "")),
        source_name_func=lambda item: "stage_input.{}".format(str(item.get("name", ""))),
        include_register=False,
    )

    merged_setup: List[str] = []
    for line in texcoord11_setup + setup_lines:
        if line not in merged_setup:
            merged_setup.append(line)

    return result, merged_setup, texcoord11_varyings + varyings, [str(item) for item in systems]


# -----------------------------------------------------------------------------
# Mobile atlas packed int 修正


def fix_mobile_atlas_packed_int(body: str) -> str:
    """修正 mobile atlas packed 参数的 int 截断问题。"""
    pattern = re.compile(r"int\s*\(\s*(in_TEXCOORD14\.[xyzw])\s*\)")
    return pattern.sub(r"((int)floor(\1 + 0.5f))", body)


class ConvertContext(ConverterContextBase):
    """Mobile converter 单次转换上下文。"""

    def __init__(
        self,
        input_path: str,
        output_dir: Optional[str],
        data_width: int,
    ) -> None:
        super(ConvertContext, self).__init__(
            input_path,
            output_dir,
            data_width,
            DEFAULT_OUTPUT_SUFFIX,
        )

        self.resources: Dict[str, Any] = {}
        self.input_fields: List[Dict[str, Any]] = []
        self.output_fields: List[Dict[str, Any]] = []
        self.body = ""

        self.cb_slots: Set[int] = set()
        self.texture_usages: List[Dict[str, Any]] = []
        self.sampler_uses: List[Dict[str, Any]] = []
        self.fallbacks: List[Dict[str, Any]] = []
        self.texture_warnings: List[str] = []
        self.buffer_setup: List[str] = []
        self.buffer_warnings: List[str] = []
        self.input_setup: List[str] = []
        self.output_setup: List[str] = []
        self.varyings: List[Dict[str, Any]] = []
        self.systems: List[str] = []
        self.albedo_info: Dict[str, Any] = {}
        self.uses_discard = False
        self.uav_names: Set[str] = set()


def create_convert_context(
    input_path: str,
    output_dir: Optional[str],
    data_width: int,
) -> ConvertContext:
    """创建 Mobile 转换上下文。"""
    return ConvertContext(input_path, output_dir, data_width)


def parse_source_pass(ctx: ConvertContext) -> None:
    """读取 SPIRV-Cross HLSL，并解析 wrapper 结构。"""
    ctx.source = read_text(ctx.input_file)
    ctx.resources = parse_resources(ctx.source)
    ctx.input_fields = parse_struct_fields(ctx.source, "SPIRV_Cross_Input")
    ctx.output_fields = parse_struct_fields(ctx.source, "SPIRV_Cross_Output")

    if not ctx.input_fields:
        raise ValueError("SPIRV_Cross_Input was not found or has no fields")

    ctx.uav_names = collect_mobile_uav_resource_names(ctx.source)
    ctx.body = extract_function_body(ctx.source, "frag_main")
    ctx.body = remove_final_void_return(remove_outer_indent(ctx.body))
    ctx.uses_discard = _has_discard_statement(ctx.body)
    ctx.body = rewrite_struct_member_references(
        ctx.body,
        ctx.output_fields,
        struct_variable="stage_output",
    )


def rewrite_texture_pass(ctx: ConvertContext) -> None:
    """替换 mobile texture sample/load，并记录 usage/fallback。"""
    (
        ctx.body,
        ctx.texture_usages,
        ctx.sampler_uses,
        ctx.fallbacks,
        ctx.texture_warnings,
    ) = replace_texture_accesses(ctx.body, ctx.resources)


def _remove_side_effect_statements(body: str, patterns: Sequence[Any]) -> str:
    """移除匹配指定正则的整条语句，兼容 RenderDoc 1.44 的旧 Python。"""
    if not body:
        return body

    spans: List[Tuple[int, int]] = []
    for pattern in patterns:
        for match in pattern.finditer(body):
            start = match.start()
            end = match.end()

            line_start = body.rfind("\n", 0, start) + 1
            stmt_start = line_start
            while stmt_start > 0 and body[stmt_start - 1] in " \t":
                stmt_start -= 1

            semi = body.find(";", end)
            if semi >= 0:
                stmt_end = semi + 1
            else:
                line_end = body.find("\n", end)
                stmt_end = len(body) if line_end < 0 else line_end
            spans.append((stmt_start, stmt_end))

    if not spans:
        return body

    spans.sort()
    merged: List[Tuple[int, int]] = []
    for start, end in spans:
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))

    parts: List[str] = []
    last = 0
    for start, end in merged:
        parts.append(body[last:start])
        parts.append("/* RDC2UE: mobile UAV side effect removed */")
        last = end
    parts.append(body[last:])
    return "".join(parts)


def collect_mobile_uav_resource_names(source: str) -> Set[str]:
    """收集真实 UAV/RW 资源名。"""
    names: Set[str] = set()
    if not source:
        return names

    # 典型声明：RWTexture2D<float4> u0 : register(u0);
    #          globallycoherent RWByteAddressBuffer Feedback : register(u1);
    decl_re = re.compile(
        r"(?:^|[;\n])\s*(?:globallycoherent\s+)?"
        r"(?:(?:RasterizerOrdered|RW)\w+|AppendStructuredBuffer|ConsumeStructuredBuffer)"
        r"(?:\s*<[^;>]+>)?\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?::|;)",
        re.MULTILINE,
    )
    for match in decl_re.finditer(source):
        names.add(match.group("name"))
    return names


def strip_mobile_uav_side_effects(body: str, uav_names: Optional[Set[str]] = None) -> str:
    """清理 mobile 中 UE Custom 节点无法表达的 UAV/feedback 写副作用。"""
    patterns = [
        re.compile(r"\b(?:InterlockedAdd|InterlockedAnd|InterlockedOr|InterlockedMin|InterlockedMax|InterlockedExchange)\s*\("),
        re.compile(r"\b(?:imageStore|imageAtomicAdd|imageAtomicOr|imageAtomicAnd|imageAtomicMin|imageAtomicMax)\s*\("),
    ]

    escaped_names = [re.escape(name) for name in sorted(uav_names or set()) if name]
    if escaped_names:
        name_pattern = r"(?:{} )".format("|".join(escaped_names)).replace(" ", "")
        patterns.extend([
            re.compile(r"\b" + name_pattern + r"\s*(?:\[[^\]]+\]|\.\w+)?\s*="),
            re.compile(r"\b" + name_pattern + r"\s*\.\s*(?:Store|Store2|Store3|Store4|Interlocked\w+)\s*\("),
        ])

    return _remove_side_effect_statements(body, patterns)


def replace_mobile_subpass_fetches(body: str) -> str:
    """替换 Vulkan mobile subpass fetch 内建函数。"""
    if not body:
        return body

    # 近似替代：真实语义是读取当前 subpass 的 depth attachment，
    # UE Custom 节点中无法直接访问，使用当前像素 SvPosition.z 作为稳定 fallback。
    body = re.sub(
        r"\bVulkanSubpassDepthFetch\s*\(\s*\)",
        "Parameters.SvPosition.z",
        body,
    )
    return body


def rewrite_buffer_pass(ctx: ConvertContext) -> None:
    """Mobile 不支持 Buffer 导出，统一写成中性 fallback。"""
    ctx.body, ctx.buffer_setup, ctx.buffer_warnings = replace_buffer_accesses(
        ctx.body,
        ctx.resources,
    )
    ctx.texture_warnings.extend(ctx.buffer_warnings)


def rewrite_cb_pass(ctx: ConvertContext) -> None:
    """把 cb[index] 访问替换为 CBData 宏。"""
    ctx.body, ctx.cb_slots = replace_cb_accesses(
        ctx.body,
        ctx.resources["constantBuffers"],
    )


def rewrite_input_pass(ctx: ConvertContext) -> None:
    """改写 SPIRV_Cross_Input 为 UE Custom 节点输入。"""
    ctx.body, ctx.input_setup, ctx.varyings, ctx.systems = rewrite_mobile_inputs(
        ctx.body,
        ctx.input_fields,
    )


def normalize_syntax_pass(ctx: ConvertContext) -> None:
    """修正 SPIRV-Cross 生成的部分 HLSL 语法。"""
    ctx.body = normalize_mobile_syntax(ctx.body, ctx.input_setup)


def fix_mobile_atlas_packed_int_pass(ctx: ConvertContext) -> None:
    """把 mobile atlas 的 packed int 从截断改为四舍五入。"""
    ctx.body = fix_mobile_atlas_packed_int(ctx.body)


def strip_mobile_uav_side_effects_pass(ctx: ConvertContext) -> None:
    """移除 Terrain/VT feedback UAV 写入，避免 UE Custom 节点编译报未声明资源。"""
    ctx.body = strip_mobile_uav_side_effects(ctx.body, ctx.uav_names)


def replace_mobile_subpass_fetches_pass(ctx: ConvertContext) -> None:
    """替换 VulkanSubpassDepthFetch，避免 UE Custom 节点未声明函数。"""
    ctx.body = replace_mobile_subpass_fetches(ctx.body)


def sanitize_body_pass(ctx: ConvertContext) -> None:
    """统一 sanitize pass：移除 UAV 副作用并替换 subpass fetch。"""
    strip_mobile_uav_side_effects_pass(ctx)
    replace_mobile_subpass_fetches_pass(ctx)


def infer_output_pass(ctx: ConvertContext) -> None:
    """统一 output 推断 pass 名称；Mobile 对应 final color/albedo 推断。"""
    select_mobile_albedo_pass(ctx)


def final_fixup_pass(ctx: ConvertContext) -> None:
    """统一 final fixup pass：修复 packed atlas 并做最终语法归一化。"""
    fix_mobile_atlas_packed_int_pass(ctx)
    normalize_syntax_pass(ctx)


def select_mobile_albedo_pass(ctx: ConvertContext) -> None:
    """截断 mobile final color，只保留光照前材质色，并移除裸 discard。"""
    ctx.body, ctx.albedo_info = apply_mobile_albedo_cut(ctx.body)
    ctx.body = _strip_discard_statements(ctx.body)


def assemble_hlsl_pass(ctx: ConvertContext) -> None:
    """组装最终 mobile Custom Node HLSL。"""
    data_macros = build_data_macros(ctx.cb_slots, ctx.data_width)
    ctx.output_setup = build_output_setup(
        ctx.output_fields,
        default_fields=[
            {"name": "out_Target0", "type": "float4"},
            {"name": "out_Target1", "type": "float"},
        ],
    )
    ctx.final_hlsl = assemble_mobile_final_color_hlsl(
        data_macros,
        ctx.output_setup,
        ctx.buffer_setup + ctx.input_setup,
        ctx.body,
    )
    validate_mobile_final_color_hlsl(ctx.final_hlsl)


def build_layout_pass(ctx: ConvertContext) -> None:
    """生成 mobile layout。"""
    ctx.layout = build_mobile_converter_layout(
        data_width=ctx.data_width,
        cb_slots=ctx.cb_slots,
        texture_usages=ctx.texture_usages,
        sampler_uses=ctx.sampler_uses,
        varying_entries=ctx.varyings,
        systems=ctx.systems,
        fallbacks=ctx.fallbacks,
        flags={
            "usesDiscard": bool(ctx.uses_discard),
            "mobileOpacityAlpha": (ctx.albedo_info or {}).get("alphaExpression", "1.0"),
            "mobileOpacityAlphaValid": str((ctx.albedo_info or {}).get("alphaExpression", "1.0")) != "1.0",
            "mobileAlbedoApprox": bool((ctx.albedo_info or {}).get("found")),
            "mobileAlbedoSource": (ctx.albedo_info or {}).get("expression", "out_Target0.rgb"),
            "mobileAlbedoFallbackReason": (ctx.albedo_info or {}).get("reason", ""),
        },
    )


def write_outputs_pass(ctx: ConvertContext) -> None:
    """写出统一命名的 HLSL 与 layout 文件。"""
    write_context_outputs(ctx)


def pipeline_passes(include_write: bool = False) -> List[Tuple[str, Any]]:
    """Mobile converter pass 列表。include_write=True 用于兼容旧的 run_convert_pipeline。"""
    passes = [
        ("parse_source", parse_source_pass),
        ("rewrite_texture", rewrite_texture_pass),
        ("rewrite_buffer", rewrite_buffer_pass),
        ("rewrite_cb", rewrite_cb_pass),
        ("sanitize_body", sanitize_body_pass),
        ("normalize_syntax_before_infer", normalize_syntax_pass),
        ("infer_output", infer_output_pass),
        ("rewrite_input", rewrite_input_pass),
        ("final_fixup", final_fixup_pass),
        ("assemble_hlsl", assemble_hlsl_pass),
        ("build_layout", build_layout_pass),
    ]
    if include_write:
        passes.append(("write_outputs", write_outputs_pass))
    return passes


def run_convert_pipeline(ctx: ConvertContext) -> None:
    """执行 Mobile 转换流水线。保留写文件行为，兼容旧的内部调试调用。"""
    run_common_converter_pipeline(ctx, pipeline_passes(include_write=True))


# -----------------------------------------------------------------------------
# 对外入口


def convert_mobile_hlsl_file(
    input_hlsl_path: str,
    output_dir: Optional[str] = None,
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
) -> Dict[str, Any]:
    """Mobile converter 主入口。"""
    ctx = create_convert_context(input_hlsl_path, output_dir, data_width)
    return execute_converter_backend(
        ctx,
        pipeline_passes(include_write=False),
        warning_attrs=("texture_warnings",),
    )


# 兼容命名：方便顶层 router 用 convert_shader / convert_hlsl_file 的同类接口。
def convert_shader(
    input_path: str,
    output_dir: Optional[str] = None,
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
) -> Dict[str, Any]:
    return convert_mobile_hlsl_file(input_path, output_dir, data_width)


def convert_hlsl_file(
    input_hlsl_path: str,
    output_dir: Optional[str] = None,
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
    platform: str = "mobile",
) -> Dict[str, Any]:
    """兼容旧调用名；本文件只处理 Mobile。"""
    platform = str(platform or "mobile").strip().lower()
    if platform != "mobile":
        raise ValueError("rdc2ue_converter_mobile only supports mobile, got: {}".format(platform))
    return convert_mobile_hlsl_file(input_hlsl_path, output_dir, data_width)


def _print_summary(result: Dict[str, Any]) -> None:
    layout = result.get("layout") or {}
    print("[RDC2UE][mobile] hlsl   : {}".format(result.get("hlslPath")))
    print("[RDC2UE][mobile] layout : {}".format(result.get("layoutPath")))
    print("[RDC2UE][mobile] cb     : {}".format(layout.get("cb", [])))
    print("[RDC2UE][mobile] tex2d  : {}".format([item.get("slot") for item in layout.get("textures", [])]))
    print("[RDC2UE][mobile] vary   : {} scalars".format(sum(int(item.get("components", 0)) for item in layout.get("varyings", []))))
    print("[RDC2UE][mobile] system : {}".format(layout.get("systems", [])))
    print("[RDC2UE][mobile] fallback count: {}".format(len(layout.get("fallbacks", []))))
    for warning in result.get("warnings", []):
        print("[RDC2UE][mobile][warn] {}".format(warning))


def main(argv: Sequence[str]) -> int:
    if len(argv) < 2:
        print("Usage: python rdc2ue_converter_mobile.py <input_mobile.hlsl> [output_dir] [data_width]")
        return 2
    input_path = argv[1]
    output_dir = argv[2] if len(argv) >= 3 else None
    data_width = int(argv[3]) if len(argv) >= 4 else DEFAULT_DATA_TEXTURE_WIDTH
    result = convert_mobile_hlsl_file(input_path, output_dir, data_width)
    _print_summary(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
