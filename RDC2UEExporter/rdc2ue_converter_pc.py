#!/usr/bin/env python3
# PC HLSL 转换器：将反编译 Pixel Shader 适配为 UE Custom 节点代码

import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from .rdc2ue_module_loader import ensure_module_dir, load_sibling_module
except Exception:  # standalone / RenderDoc 顶层 reload
    from rdc2ue_module_loader import ensure_module_dir, load_sibling_module

_MODULE_DIR = ensure_module_dir(__file__)

_COMMON_REQUIRED_NAMES = [
    'DEFAULT_DATA_TEXTURE_WIDTH',
    'COMPONENT_INDEX',
    'compact_pc_layout_for_file',
    'find_matching',
    'mask_comments',
    'read_text',
    'remove_final_void_return',
    'semantic_matches',
    'split_top_level',
    'zero_value',
    'remove_outer_indent',
    'parse_literal',
    'type_byte_size',
    'find_void_function_shell',
    'parse_parameters',
    'target_index',
    'parse_cbuffer_declarations',
    'parse_texture_declarations',
    'parse_sampler_declarations',
    'normalize_component_mask',
    'build_output_declarations',
    'build_data_macros',
    'ConverterContextBase',
    'execute_converter_backend',
    'replace_cb_array_accesses',
    'rewrite_shader_inputs',
    'build_pc_converter_layout',
    'TextureRewriteState',
    'assemble_pc_material_hlsl',
    'validate_pc_material_hlsl',
    'build_pc_surface_footer',
    'replace_buffer_instruction_lines',
    'replace_named_load_calls_with_fallback',
    'strip_opcode_side_effects',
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
find_main_shell = find_void_function_shell
build_pc_surface_footer_common = build_pc_surface_footer
replace_buffer_instruction_lines_common = replace_buffer_instruction_lines
strip_opcode_side_effects_common = strip_opcode_side_effects
run_common_converter_pipeline = run_converter_pipeline


DEFAULT_OUTPUT_SUFFIX = "_ue_custom_bridge"

INTERPOLATION_TOKENS = {
    "linear",
    "centroid",
    "nointerpolation",
    "noperspective",
    "sample",
}

RESOURCE_TYPES = (
    "Texture1D",
    "Texture1DArray",
    "Texture2D",
    "Texture2DArray",
    "Texture2DMS",
    "Texture2DMSArray",
    "Texture3D",
    "TextureCube",
    "TextureCubeArray",
    "Buffer",
    "StructuredBuffer",
    "ByteAddressBuffer",
    "RWTexture1D",
    "RWTexture1DArray",
    "RWTexture2D",
    "RWTexture2DArray",
    "RWTexture3D",
    "RWBuffer",
    "RWStructuredBuffer",
    "RWByteAddressBuffer",
)

TEXTURE_TYPES = {name for name in RESOURCE_TYPES if "Texture" in name}
BUFFER_TYPES = {name for name in RESOURCE_TYPES if "Buffer" in name}

BUFFER_OPCODE_TYPES = {
    "ld_structured_indexable": "StructuredBuffer",
    "ld_raw_indexable": "ByteAddressBuffer",
    "ld_typed_indexable": "Buffer",
    "ld_buffer_indexable": "Buffer",
}

PLACEHOLDER_RE = re.compile(
    r"^\s*"
    r"(?P<dest>[A-Za-z_]\w*\.[xyzw])"
    r"\s*=\s*"
    r"no_StructuredBufferName"
    r"\[no_srcAddressRegister\]"
    r"\.no_srcByteOffsetName\.swiz"
    r"\s*;\s*$"
)

UAV_WRITE_TYPES = {
    "store_uav_typed": "typed_buffer",
    "store_uav_raw": "raw_buffer",
    "store_uav_structured": "structured_buffer",
    "store_structured": "structured_buffer",
}

UAV_UNSUPPORTED_RE = re.compile(
    r"\b("
    r"ld_uav_(?:typed|raw|structured)|"
    r"atomic_[A-Za-z_]\w*|"
    r"imm_atomic_[A-Za-z_]\w*|"
    r"uav_counter|"
    r"consume|append"
    r")\b",
    re.IGNORECASE,
)

def collect_bad_buffer_specs(body: str) -> Dict[int, Dict[str, Any]]:
    """收集未声明 buffer"""
    result: Dict[int, Dict[str, Any]] = {}

    for match in re.finditer(
        r"dcl_resource_structured\s+t(?P<slot>\d+)\s*,\s*(?P<stride>\d+)",
        body,
        re.IGNORECASE,
    ):
        result[int(match.group("slot"))] = {
            "type": "StructuredBuffer",
            "stride": int(match.group("stride")),
        }

    for match in re.finditer(
        r"dcl_resource_raw\s+t(?P<slot>\d+)",
        body,
        re.IGNORECASE,
    ):
        result.setdefault(
            int(match.group("slot")),
            {"type": "ByteAddressBuffer", "stride": None},
        )

    opcode_re = re.compile(
        r"(?P<opcode>"
        r"ld_structured_indexable|"
        r"ld_raw_indexable|"
        r"ld_typed_indexable|"
        r"ld_buffer_indexable"
        r")[^\n]*?\bt(?P<slot>\d+)(?:\.[xyzw]{1,4})?",
        re.IGNORECASE,
    )

    for match in opcode_re.finditer(body):
        slot = int(match.group("slot"))
        stride_match = re.search(r"stride\s*=\s*(\d+)", match.group(0), re.IGNORECASE)
        result.setdefault(
            slot,
            {
                "type": BUFFER_OPCODE_TYPES[match.group("opcode").lower()],
                "stride": int(stride_match.group(1)) if stride_match else None,
            },
        )

    return result


def parse_resources(prefix: str, body: str) -> Dict[str, Any]:
    """解析 PC 资源声明，并补齐 DXBC 反编译漏掉的 buffer。"""
    resources = parse_texture_declarations(
        prefix,
        RESOURCE_TYPES,
        kind="[tus]",
        default_element=None,
        include_kind=True,
        include_category=True,
    )

    declared_t_slots: Set[int] = set()
    for resource in resources:
        resource_type = resource["type"]
        kind = resource.get("kind")
        resource["category"] = "texture" if resource_type in TEXTURE_TYPES else "buffer" if resource_type in BUFFER_TYPES else "resource"
        resource["stride"] = None
        if kind == "t":
            declared_t_slots.add(int(resource["slot"]))

    inferred = collect_bad_buffer_specs(body)
    for resource in resources:
        slot = int(resource["slot"])
        if resource["category"] == "buffer" and slot in inferred:
            resource["stride"] = inferred[slot].get("stride")

    for slot, spec in inferred.items():
        if slot in declared_t_slots:
            continue
        resources.append(
            {
                "name": "t{}".format(slot),
                "type": spec["type"],
                "elementType": None,
                "kind": "t",
                "slot": int(slot),
                "category": "buffer",
                "stride": spec.get("stride"),
            }
        )

    return {
        "textures": [item for item in resources if item["category"] == "texture"],
        "buffers": [item for item in resources if item["category"] == "buffer"],
        "samplers": parse_sampler_declarations(prefix, as_slots=True),
        "constantBuffers": parse_cbuffer_declarations(prefix, allow_packoffset=False),
    }


# 纹理调用转换

def replace_texture_accesses(
    body: str,
    resources: Dict[str, Any],
) -> Tuple[
    str,
    List[Dict[str, Any]],
    List[Dict[str, Any]],
    List[str],
    List[str],
]:
    """替换 PC 纹理访问。"""
    state = TextureRewriteState(resources)

    for texture, call in state.iter_texture_calls(body):
        operation = call["operation"]
        arguments = call["arguments"]

        if texture.get("type") != "Texture2D":
            replacement = state.add_local_fallback(texture, operation, "non-Texture2D PC resource")
            state.add_replacement(call, replacement)
            continue

        replacement_info = state.make_texture2d_replacement(
            texture,
            operation,
            arguments,
            load_mode="pc",
        )

        if replacement_info is None:
            replacement = state.add_local_fallback(texture, operation, "unsupported Texture2D operation")
            state.record_texture_operation(int(texture["slot"]), operation)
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

    return state.finish(body, fallback_mode="local_declarations")


# Alpha Test 转换

def replace_cb_accesses(body: str, cbuffers: List[Dict[str, Any]]) -> Tuple[str, Set[int]]:
    """PC cbuffer 数组访问替换；公共扫描逻辑在 common。"""
    return replace_cb_array_accesses(
        body,
        cbuffers,
        include_decompiler_names=True,
        cast_index_to_int=True,
    )


# Buffer 指令转换

def parse_register_operand(text: str) -> Optional[Dict[str, str]]:
    match = re.fullmatch(
        r"\s*(?P<name>[A-Za-z_]\w*)(?:\.(?P<mask>[xyzw]{1,4}))?\s*",
        text,
    )
    if not match:
        return None
    return {"name": match.group("name"), "mask": match.group("mask") or "xyzw"}

def parse_bad_buffer_instruction(line: str) -> Optional[Dict[str, Any]]:
    match = re.match(
        r"^(?P<indent>\s*)"
        r"(?P<opcode>"
        r"ld_structured_indexable|"
        r"ld_raw_indexable|"
        r"ld_typed_indexable|"
        r"ld_buffer_indexable"
        r")",
        line,
        re.IGNORECASE,
    )
    if not match:
        return None

    opcode = match.group("opcode").lower()
    position = match.end()
    headers: List[str] = []

    while True:
        while position < len(line) and line[position].isspace():
            position += 1

        if position >= len(line):
            break

        # [precise(w)]、[precise(xyz)] 等指令修饰符。
        if line[position] == "[":
            close_pos = find_matching(line, position, "[", "]")
            position = close_pos + 1
            continue

        # structured_buffer、stride、mixed 等头部信息。
        if line[position] == "(":
            close_pos = find_matching(line, position, "(", ")")
            headers.append(line[position : close_pos + 1])
            position = close_pos + 1
            continue

        break

    operands = split_top_level(line[position:].strip())
    expected = {
        "ld_structured_indexable": 4,
        "ld_raw_indexable": 3,
        "ld_typed_indexable": 3,
        "ld_buffer_indexable": 3,
    }[opcode]

    if len(operands) != expected:
        raise ValueError(f"Cannot parse buffer instruction: {line.strip()}")

    destination = parse_register_operand(operands[0])
    resource = parse_register_operand(operands[-1])
    if not destination or not resource:
        raise ValueError(f"Cannot parse buffer operands: {line.strip()}")

    slot_match = re.fullmatch(r"t(\d+)", resource["name"], re.IGNORECASE)
    if not slot_match:
        raise ValueError(f"Buffer register was not tN: {line.strip()}")

    stride_match = re.search(r"stride\s*=\s*(\d+)", "".join(headers), re.IGNORECASE)

    result: Dict[str, Any] = {
        "indent": match.group("indent"),
        "opcode": opcode,
        "bufferType": BUFFER_OPCODE_TYPES[opcode],
        "slot": int(slot_match.group(1)),
        "destination": destination["name"],
        "destinationMask": destination["mask"],
        "resourceMask": resource["mask"],
        "stride": int(stride_match.group(1)) if stride_match else None,
    }

    if opcode == "ld_structured_indexable":
        result["index"] = parse_literal(operands[1])
        result["byteOffset"] = parse_literal(operands[2])
    elif opcode == "ld_raw_indexable":
        result["byteOffset"] = parse_literal(operands[1])
    else:
        result["index"] = parse_literal(operands[1])

    return result


def buffer_byte_address(info: Dict[str, Any], spec: Dict[str, Any]) -> str:
    buffer_type = spec.get("type") or info["bufferType"]
    stride = info.get("stride") or spec.get("stride")

    if buffer_type == "StructuredBuffer":
        if not isinstance(stride, int):
            raise ValueError(f"t{info['slot']} StructuredBuffer stride is unknown")
        return (
            f"((int)({info['index']})) * {stride} + "
            f"((int)({info.get('byteOffset', '0')}))"
        )

    if buffer_type == "ByteAddressBuffer":
        return f"((int)({info['byteOffset']}))"

    if not isinstance(stride, int):
        stride = type_byte_size(spec.get("elementType"))
    if not isinstance(stride, int):
        raise ValueError(f"t{info['slot']} typed Buffer stride is unknown")

    return f"((int)({info['index']})) * {stride}"


def result_swizzle(info: Dict[str, Any]) -> str:
    count = len(info["destinationMask"])
    return (info["resourceMask"] + "xyzw")[:count]


def try_fuse_raw_consumer(
    next_line: str,
    destination: str,
    raw_expression: str,
    indent: str,
) -> Optional[str]:
    escaped = re.escape(destination)

    bitwise = re.fullmatch(
        rf"\s*{escaped}\s*=\s*"
        rf"(?:\(\s*(?:int|uint)\s*\)\s*)?{escaped}\s*"
        r"(?P<op>&|\||\^|<<|>>)\s*(?P<rhs>[^;]+)\s*;\s*",
        next_line,
    )
    if bitwise:
        op = bitwise.group("op")
        rhs = bitwise.group("rhs").strip()
        return f"{indent}{destination} = (float)({raw_expression} {op} (uint)({rhs}));"

    compare_zero = re.fullmatch(
        rf"\s*{escaped}\s*=\s*"
        rf"(?P<neg>-)?\(float\)\(\s*{escaped}\s*"
        r"(?P<op>==|!=)\s*0(?:\.0+)?\s*\)\s*;\s*",
        next_line,
    )
    if compare_zero:
        neg = "-" if compare_zero.group("neg") else ""
        op = compare_zero.group("op")
        return f"{indent}{destination} = {neg}(float)({raw_expression} {op} 0u);"

    return None


def replace_buffer_instructions(
    body: str,
    resources: Dict[str, Any],
) -> Tuple[str, Dict[int, Dict[str, Any]]]:
    """替换 DXBC 反编译 buffer 伪指令；行遍历逻辑在 common。"""
    specs = {item["slot"]: dict(item) for item in resources["buffers"]}
    return replace_buffer_instruction_lines_common(
        body,
        specs,
        parse_instruction=parse_bad_buffer_instruction,
        byte_address_func=buffer_byte_address,
        swizzle_func=result_swizzle,
        fuse_consumer_func=try_fuse_raw_consumer,
        placeholder_re=PLACEHOLDER_RE,
    )


def replace_real_buffer_loads(
    body: str,
    resources: Dict[str, Any],
) -> Tuple[str, List[str], List[str]]:
    """真实 Buffer.Load 中性化；扫描/替换逻辑在 common。"""
    return replace_named_load_calls_with_fallback(
        body,
        resources["buffers"],
        fallback_prefix="RDC_UnsupportedBuffer_",
    )

# UAV 处理

def strip_uav_side_effects(
    body: str,
) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """UAV write-only 副作用清理；公共 opcode driver 在 common。"""
    return strip_opcode_side_effects_common(
        body,
        write_types=UAV_WRITE_TYPES,
        unsupported_re=UAV_UNSUPPORTED_RE,
    )

# Varying 与临时寄存器转换


def pc_special_input_handler(parameter: Dict[str, Any], _body: str) -> Optional[Dict[str, Any]]:
    """PC 特殊输入映射：SVPosition、FrontFace、法线/切线等 UE 系统输入。"""
    semantic = str(parameter.get("semantic") or "")

    if semantic_matches(semantic, "SV_POSITION"):
        return {
            "replacement": "RDC_SVPosition",
            "setup": ["float4 RDC_SVPosition = Parameters.SvPosition;"],
        }

    if semantic_matches(semantic, "VELOCITY_PREV_POS"):
        return {
            "replacement": "RDC_PreviousPosition",
            "setup": [
                "float4 RDC_SVPosition = Parameters.SvPosition;",
                "float4 RDC_PreviousPosition = RDC_SVPosition;",
            ],
        }

    if semantic_matches(semantic, "SV_ISFRONTFACE"):
        return {
            "replacement": "RDC_IsFrontFace",
            "setup": ["uint RDC_IsFrontFace = (FrontFace > 0.0) ? 1u : 0u;"],
            "systems": ["FrontFace"],
        }

    if semantic.strip().upper() == "TEXCOORD10":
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

    if semantic.strip().upper() == "TEXCOORD11":
        return {
            "replacement": "RDC_WorldNormal",
            "setup": ["float3 RDC_WorldNormal = Parameters.TangentToWorld[2];"],
        }

    return None


def adapt_inputs(
    body: str,
    parameters: List[Dict[str, Any]],
) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    """改写 PC Pixel Shader 输入；公共 varying 裁剪逻辑在 common。"""
    result, setup_lines, inputs, systems = rewrite_shader_inputs(
        body,
        parameters,
        skip_entry=lambda item: item.get("direction") == "out" or not item.get("name"),
        special_handler=pc_special_input_handler,
        attribute_name_func=lambda item: str(item.get("name", "")).upper(),
        replacement_name_func=lambda _item, attribute_name: attribute_name,
        setup_variable_name_func=lambda _item, attribute_name: attribute_name,
        include_register=True,
    )

    mixed_inputs = list(inputs)
    mixed_inputs.extend({"system": item} for item in systems)
    return result, setup_lines, mixed_inputs


def fix_bit_shift_operands(body: str) -> str:
    type_re = re.compile(r"^\s*(?:u?int|float|half|double|bool)[1-4]?\s*$")

    result: List[str] = []
    index = 0
    length = len(body)

    while index < length:
        char = body[index]
        if char in "<>" and index + 1 < length and body[index + 1] == char:
            operator = body[index : index + 2]
            cursor = index + 2
            while cursor < length and body[cursor] in " \t":
                cursor += 1

            if cursor < length and body[cursor] == "(":
                close = find_matching(body, cursor, "(", ")")
                inner = body[cursor + 1 : close]
                if not type_re.match(inner):
                    result.append(operator)
                    result.append(body[index + 2 : cursor])
                    result.append(f"(uint)({inner})")
                    index = close + 1
                    continue

        result.append(char)
        index += 1

    return "".join(result)


def initialize_register_declarations(body: str) -> str:
    declaration_re = re.compile(
        r"^(?P<indent>\s*)"
        r"(?P<type>(?:float|half|double|int|uint|bool)[1-4]?)\s+"
        r"(?P<vars>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)+)\s*;\s*$"
    )

    output: List[str] = []

    for line in body.splitlines():
        match = declaration_re.fullmatch(line)
        if not match:
            output.append(line)
            continue

        names = [item.strip() for item in match.group("vars").split(",")]
        if not all(re.fullmatch(r"r\d+|bitmask|uiDest|fDest", name) for name in names):
            output.append(line)
            continue

        initial = zero_value(match.group("type"))
        declarations = ", ".join(f"{name} = {initial}" for name in names)
        output.append(f"{match.group('indent')}{match.group('type')} {declarations};")

    return "\n".join(output)


def clean_decompiler_comments(body: str) -> str:
    lines = body.splitlines()
    output: List[str] = []

    for line in lines:
        if re.search(r"dcl_resource_(?:structured|raw|typed|buffer)", line, re.IGNORECASE):
            continue
        if re.search(r"Needs manual fix|unknown dcl_|Known bad code|Missing reflection info", line, re.IGNORECASE):
            continue
        output.append(line)

    return "\n".join(output)

# 生成 HLSL 头尾代码


def extract_source_defines(prefix: str) -> List[str]:
    lines = prefix.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    result: List[str] = []
    i = 0

    while i < len(lines):
        line = lines[i]
        if not re.match(r"^\s*#\s*define\b", line):
            i += 1
            continue

        if re.match(r"^\s*#\s*define\s+cmp\b", line):
            i += 1
            continue

        result.append(line.strip())
        while line.rstrip().endswith("\\") and i + 1 < len(lines):
            i += 1
            line = lines[i]
            result.append(line.rstrip())
        i += 1

    return result


def is_texture_sample_expression(expression: str) -> bool:
    """判断表达式是否包含一次纹理采样。"""
    expression = expression.strip()
    return re.search(
        r"\b(?:"
        r"[A-Za-z_]\w*\s*\.\s*(?:Sample|SampleLevel|SampleBias|SampleGrad)"
        r"|Texture(?:2D|2DArray|Cube)Sample(?:Level|Bias|Grad)?"
        r")\s*\(",
        expression,
        re.IGNORECASE,
    ) is not None


def find_texture_sample_call(expression: str) -> Optional[Tuple[str, List[str]]]:
    """从表达式中提取一条完整纹理采样调用。

    支持两种形式：
    1. t7.SampleBias(s3_s, uv, bias).xyz
    2. Texture2DSampleBias(T7, T3Sampler, uv, bias).xyz
    """
    text = expression.strip()
    masked = mask_comments(text)

    sample_re = re.compile(
        r"\b(?:"
        r"[A-Za-z_]\w*\s*\.\s*(?:Sample|SampleLevel|SampleBias|SampleGrad)"
        r"|Texture(?:2D|2DArray|Cube)Sample(?:Level|Bias|Grad)?"
        r")\s*\(",
        re.IGNORECASE,
    )

    for match in sample_re.finditer(masked):
        open_paren = masked.find("(", match.start())
        if open_paren < 0:
            continue

        try:
            close_paren = find_matching(masked, open_paren, "(", ")")
        except Exception:
            continue

        tail = text[close_paren + 1 :].strip()
        # 当前只接受“整个右值就是采样结果”的情况，例如 Sample(...).xyz。
        if tail and not re.fullmatch(r"\.\s*[xyzwrgba]{1,4}", tail):
            continue

        call_text = text[match.start() : close_paren + 1]
        arguments = split_top_level(text[open_paren + 1 : close_paren])
        return call_text, arguments

    return None


def texture_sample_uv_argument(call_text: str, arguments: List[str]) -> Optional[str]:
    """返回采样 UV 参数。"""
    # UE Custom node 形式：Texture2DSampleBias(T7, T7Sampler, UV, Bias)
    if re.match(r"\s*Texture(?:2D|2DArray|Cube)Sample", call_text, re.IGNORECASE):
        return arguments[2].strip() if len(arguments) >= 3 else None

    # HLSL method 形式：t7.SampleBias(s3_s, UV, Bias)
    return arguments[1].strip() if len(arguments) >= 2 else None


def is_material_uv_sample_expression(expression: str) -> bool:
    """只接受明显使用 mesh UV 的采样，跳过 GBuffer/DBuffer/screen-space 采样。"""
    sample = find_texture_sample_call(expression)
    if not sample:
        return False

    call_text, arguments = sample
    uv = texture_sample_uv_argument(call_text, arguments)
    if not uv:
        return False

    return re.fullmatch(
        r"[Vv]\d+\s*\.\s*[xyzwrgba]{1,4}",
        uv.strip(),
    ) is not None


def texture_sample_alpha_expression(expression: str) -> Optional[str]:
    """把一次采样表达式改成读取同一次采样的 w 分量。

    例如：
    Texture2DSampleBias(T7, T3Sampler, V2.xy, Bias).xyz
    ->
    Texture2DSampleBias(T7, T3Sampler, V2.xy, Bias).w
    """
    sample = find_texture_sample_call(expression)
    if not sample:
        return None

    call_text, _arguments = sample
    return f"{call_text}.w"


def parse_assignment_statement(statement: str) -> Optional[Dict[str, Any]]:
    """解析一条简单赋值语句，返回左值寄存器、分量和右值。"""
    match = re.fullmatch(
        r"\s*"
        r"(?P<dest>[A-Za-z_]\w*)"
        r"(?:\s*\.\s*(?P<mask>[xyzwrgba]{1,4}))?"
        r"\s*=\s*"
        r"(?P<expr>.*?)"
        r"\s*;\s*",
        statement,
        re.DOTALL,
    )
    if not match:
        return None

    mask = (match.group("mask") or "xyzw").lower()
    mask = "".join("xyzw"[COMPONENT_INDEX[ch]] for ch in mask)

    return {
        "dest": match.group("dest"),
        "mask": mask,
        "expr": match.group("expr").strip(),
        "start": 0,
        "end": 0,
    }


def collect_assignment_statements(body: str) -> List[Dict[str, Any]]:
    """收集 main body 内的简单赋值语句。"""
    masked = mask_comments(body)
    result: List[Dict[str, Any]] = []

    start = 0
    for match in re.finditer(r";", masked):
        end = match.end()
        statement = body[start:end]
        parsed = parse_assignment_statement(statement)
        if parsed:
            parsed["start"] = start
            parsed["end"] = end
            result.append(parsed)
        start = end

    return result


def extract_expression_register_components(expression: str) -> Dict[str, Set[str]]:
    """提取右值表达式中出现的临时寄存器与分量。

    例如：
    r1.www ? r10.xyz : r4.xyz
    ->
    {
        "r1": {"w"},
        "r10": {"x", "y", "z"},
        "r4": {"x", "y", "z"},
    }
    """
    result: Dict[str, Set[str]] = {}

    for match in re.finditer(
        r"\b(?P<reg>r\d+)\b(?:\s*\.\s*(?P<mask>[xyzwrgba]{1,4}))?",
        expression,
        re.IGNORECASE,
    ):
        reg = match.group("reg")
        mask = match.group("mask") or "xyzw"
        result.setdefault(reg, set()).update(normalize_component_mask(mask))

    return result


def add_pending_components(
    pending: Dict[str, Set[str]],
    deps: Dict[str, Set[str]],
) -> None:
    for reg, components in deps.items():
        if not components:
            continue
        pending.setdefault(reg, set()).update(components)


def remove_pending_components(
    pending: Dict[str, Set[str]],
    reg: str,
    components: Set[str],
) -> None:
    if reg not in pending:
        return

    pending[reg].difference_update(components)
    if not pending[reg]:
        del pending[reg]


def output_assignment_score(assignment: Dict[str, Any], output_name: str) -> int:
    """判断赋值语句是否写入 BaseColor 输出，并给出优先级。"""
    if assignment["dest"] != output_name:
        return 0

    mask = assignment["mask"]
    if any(ch in mask for ch in "xyz"):
        return 2

    if mask == "xyzw":
        return 1

    return 0


def inject_inferred_opacity_capture(
    body: str,
    outputs: List[Dict[str, Any]],
) -> Tuple[str, bool]:
    """从 o3 反向追踪 BaseColor 采样，并重采该纹理的 w 作为 OpacityMask。"""
    targets: Dict[int, str] = {}
    for output in outputs:
        index = target_index(output.get("semantic", ""))
        if index is not None and output.get("name"):
            targets[index] = output["name"]

    base_color_output = targets.get(3)
    if not base_color_output:
        return body, False

    assignments = collect_assignment_statements(body)
    if not assignments:
        return body, False

    # 从后往前找最后一次写入 o3.rgb / o3.xyz / o3.xyzw 的语句。
    base_assignment_index: Optional[int] = None
    for index in range(len(assignments) - 1, -1, -1):
        if output_assignment_score(assignments[index], base_color_output) > 0:
            base_assignment_index = index
            break

    if base_assignment_index is None:
        return body, False

    # 初始依赖来自 o3 赋值右侧。比如 o3.xyz = r4.xyz，则只追 r4.xyz。
    pending = extract_expression_register_components(
        assignments[base_assignment_index]["expr"]
    )
    if not pending:
        return body, False

    # 从 o3 赋值位置继续向前扫。
    for index in range(base_assignment_index - 1, -1, -1):
        assignment = assignments[index]
        dest = assignment["dest"]
        dest_components = normalize_component_mask(assignment["mask"])

        needed = pending.get(dest)
        if not needed:
            continue

        overlap = needed & dest_components
        if not overlap:
            continue

        expr = assignment["expr"]

        if is_texture_sample_expression(expr):
            if is_material_uv_sample_expression(expr):
                alpha_expr = texture_sample_alpha_expression(expr)
                if alpha_expr:
                    insertion = (
                        "\nRDC_InferredOpacityMask = "
                        f"saturate({alpha_expr});"
                    )
                    return (
                        body[: assignment["end"]] +
                        insertion +
                        body[assignment["end"] :],
                        True,
                    )

            # 如果是屏幕空间 / GBuffer / DBuffer 采样，则终止这条分支，
            # 但不要影响其它 pending 分支，例如自引用旧 r4.xyz。
            remove_pending_components(pending, dest, overlap)
            if not pending:
                return body, False
            continue

        # 普通赋值：当前 dest 分量由右值依赖决定。
        remove_pending_components(pending, dest, overlap)
        add_pending_components(
            pending,
            extract_expression_register_components(expr),
        )

        if not pending:
            return body, False

    return body, False

# -----------------------------------------------------------------------------
# 转换上下文与 pipeline pass


class ConvertContext(ConverterContextBase):
    """单次 HLSL 转换的上下文。"""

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

        # 原始 shader 结构
        self.shell: Dict[str, str] = {}
        self.parameters: List[Dict[str, Any]] = []
        self.resources: Dict[str, Any] = {}
        self.body = ""

        # main 参数拆分结果
        self.input_parameters: List[Dict[str, Any]] = []
        self.output_parameters: List[Dict[str, Any]] = []

        # 各 pass 的中间产物
        self.setup_lines: List[str] = []
        self.texture_fallback_setup: List[str] = []
        self.real_buffer_setup: List[str] = []

        self.texture_usages: List[Dict[str, Any]] = []
        self.texture_sampler_uses: List[Dict[str, Any]] = []
        self.buffer_specs: Dict[int, Dict[str, Any]] = {}
        self.cb_slots: Set[int] = set()
        self.varying_inputs: List[Dict[str, Any]] = []

        self.uses_inferred_opacity = False

        # 警告分开保存，最终按旧逻辑顺序合并：texture -> real buffer -> uav -> suffix
        self.texture_warnings: List[str] = []
        self.real_buffer_warnings: List[str] = []
        self.uav_warnings: List[str] = []
        self.extra_warnings: List[str] = []


def create_convert_context(
    input_path: str,
    output_dir: Optional[str],
    data_width: int,
) -> ConvertContext:
    """创建转换上下文。独立成函数，后续拆文件时主入口更稳定。"""
    return ConvertContext(input_path, output_dir, data_width)


def parse_source_pass(ctx: ConvertContext) -> None:
    """读取源 HLSL，并解析 main shell、参数和资源声明。"""
    ctx.source = read_text(ctx.input_file)
    ctx.shell = find_main_shell(ctx.source)
    ctx.parameters = parse_parameters(ctx.shell["parameters"])
    ctx.resources = parse_resources(ctx.shell["prefix"], ctx.shell["body"])

    ctx.input_parameters = [
        item for item in ctx.parameters
        if item.get("direction") != "out"
    ]
    ctx.output_parameters = [
        item for item in ctx.parameters
        if item.get("direction") == "out"
    ]


def clean_body_pass(ctx: ConvertContext) -> None:
    """清理 main body：去掉外层缩进、最终 void return 和反编译器垃圾注释。"""
    ctx.body = remove_final_void_return(remove_outer_indent(ctx.shell["body"]))
    ctx.uses_discard = bool(re.search(r"\bdiscard\b|\bclip\s*\(", ctx.body))
    ctx.body = clean_decompiler_comments(ctx.body)


def rewrite_uav_pass(ctx: ConvertContext) -> None:
    """移除 UAV 写副作用；遇到 UAV read/atomic/counter 仍按旧逻辑报错。"""
    ctx.body, _uav_writes, unsupported_uavs, ctx.uav_warnings = strip_uav_side_effects(ctx.body)
    if unsupported_uavs:
        details = ", ".join(
            "{}{}".format(
                item.get("operation", "unknown"),
                "@{}".format(item["register"]) if item.get("register") else "",
            )
            for item in unsupported_uavs
        )
        raise ValueError(
            "Unsupported UAV read/atomic/counter operations: {}".format(details)
        )


def sanitize_body_pass(ctx: ConvertContext) -> None:
    """统一 sanitize pass：清理 body 并移除 UAV 写副作用。"""
    clean_body_pass(ctx)
    rewrite_uav_pass(ctx)


def rewrite_texture_pass(ctx: ConvertContext) -> None:
    """替换 Texture2D Sample/Load，并记录 texture/sampler layout 需求。"""
    (
        ctx.body,
        ctx.texture_usages,
        ctx.texture_sampler_uses,
        ctx.texture_fallback_setup,
        ctx.texture_warnings,
    ) = replace_texture_accesses(ctx.body, ctx.resources)


def rewrite_buffer_pass(ctx: ConvertContext) -> None:
    """替换反编译器 buffer 伪指令与真实 Buffer.Load fallback。"""
    ctx.body, ctx.buffer_specs = replace_buffer_instructions(
        ctx.body,
        ctx.resources,
    )
    ctx.body, ctx.real_buffer_setup, ctx.real_buffer_warnings = replace_real_buffer_loads(
        ctx.body,
        ctx.resources,
    )


def rewrite_cb_pass(ctx: ConvertContext) -> None:
    """把 cb[index] 访问替换为 CBData 加载宏，并记录需要导出的 bN。"""
    ctx.body, ctx.cb_slots = replace_cb_accesses(
        ctx.body,
        ctx.resources["constantBuffers"],
    )


def rewrite_varying_pass(ctx: ConvertContext) -> None:
    """把 Pixel Shader 输入参数改写为 UE Custom 节点输入。"""
    ctx.body, varying_setup_lines, ctx.varying_inputs = adapt_inputs(
        ctx.body,
        ctx.input_parameters,
    )

    ctx.setup_lines = (
        ctx.texture_fallback_setup +
        ctx.real_buffer_setup +
        varying_setup_lines
    )


def rewrite_input_pass(ctx: ConvertContext) -> None:
    """统一 input pass 名称；PC 内部仍使用 varying 适配逻辑。"""
    rewrite_varying_pass(ctx)


def infer_output_pass(ctx: ConvertContext) -> None:
    """统一 output 推断 pass 名称；PC 对应 OpacityMask 推断。"""
    infer_opacity_pass(ctx)


def infer_opacity_pass(ctx: ConvertContext) -> None:
    """从 BaseColor 采样链反推 OpacityMask，逻辑与旧版保持一致。"""
    ctx.body, ctx.uses_inferred_opacity = inject_inferred_opacity_capture(
        ctx.body,
        ctx.output_parameters,
    )
    if ctx.uses_inferred_opacity:
        ctx.setup_lines.append("float RDC_InferredOpacityMask = 1.0;")

    ctx.setup_lines.append("OpacityMask = 1.0;")


def final_fixup_pass(ctx: ConvertContext) -> None:
    """最后的文本修正：bit shift 操作数与临时寄存器初始化。"""
    ctx.body = fix_bit_shift_operands(ctx.body)
    ctx.body = initialize_register_declarations(ctx.body)


def assemble_hlsl_pass(ctx: ConvertContext) -> None:
    """生成最终写入 UE Custom Node 的 HLSL，并做基础校验。"""
    source_defines = extract_source_defines(ctx.shell["prefix"])
    data_macros = build_data_macros(
        ctx.cb_slots,
        ctx.data_width,
        buffer_specs=ctx.buffer_specs,
    )
    output_declarations = build_output_declarations(ctx.output_parameters)
    footer, _surface = build_pc_surface_footer_common(
        ctx.output_parameters,
        ctx.uses_inferred_opacity,
    )

    ctx.final_hlsl = assemble_pc_material_hlsl(
        source_defines,
        data_macros,
        output_declarations,
        ctx.setup_lines,
        ctx.body,
        footer,
    )
    validate_pc_material_hlsl(ctx.final_hlsl)


def build_layout_pass(ctx: ConvertContext) -> None:
    """生成 exporter/UE 导入侧使用的 compact layout。"""
    if ctx.shell.get("suffix", "").strip():
        ctx.extra_warnings.append(
            "Source text after main() was not merged "
            "into the Custom node body"
        )

    ctx.layout = build_pc_converter_layout(
        data_width=ctx.data_width,
        cb_slots=ctx.cb_slots,
        buffer_specs=ctx.buffer_specs,
        texture_usages=ctx.texture_usages,
        sampler_uses=ctx.texture_sampler_uses,
        varying_inputs=ctx.varying_inputs,
        fallbacks=[],
        flags={"usesDiscard": bool(ctx.uses_discard)},
    )


def write_outputs_pass(ctx: ConvertContext) -> None:
    """写出统一命名的 HLSL 与 layout 文件。"""
    write_context_outputs(ctx, layout_filter=compact_pc_layout_for_file)


def pipeline_passes(include_write: bool = False) -> List[Tuple[str, Any]]:
    """PC converter pass 列表。include_write=True 用于兼容旧的 run_convert_pipeline。"""
    passes = [
        ("parse_source", parse_source_pass),
        ("sanitize_body", sanitize_body_pass),
        ("rewrite_texture", rewrite_texture_pass),
        ("rewrite_buffer", rewrite_buffer_pass),
        ("rewrite_cb", rewrite_cb_pass),
        ("rewrite_input", rewrite_input_pass),
        ("infer_output", infer_output_pass),
        ("final_fixup", final_fixup_pass),
        ("assemble_hlsl", assemble_hlsl_pass),
        ("build_layout", build_layout_pass),
    ]
    if include_write:
        passes.append(("write_outputs", write_outputs_pass))
    return passes


def run_convert_pipeline(ctx: ConvertContext) -> None:
    """转换流水线。保留写文件行为，兼容旧的内部调试调用。"""
    run_common_converter_pipeline(ctx, pipeline_passes(include_write=True))


def convert_shader(
    input_path: str,
    output_dir: Optional[str] = None,
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
) -> Dict[str, Any]:
    ctx = create_convert_context(input_path, output_dir, data_width)
    return execute_converter_backend(
        ctx,
        pipeline_passes(include_write=False),
        warning_attrs=(
            "texture_warnings",
            "real_buffer_warnings",
            "uav_warnings",
            "extra_warnings",
        ),
        layout_filter=compact_pc_layout_for_file,
    )


def convert_pc_hlsl_file(
    input_hlsl_path: str,
    output_dir: Optional[str] = None,
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
) -> Dict[str, Any]:
    """PC converter 稳定入口。"""
    return convert_shader(
        input_hlsl_path,
        output_dir,
        data_width,
    )


def convert_hlsl_file(
    input_hlsl_path: str,
    output_dir: Optional[str] = None,
    data_width: int = DEFAULT_DATA_TEXTURE_WIDTH,
    platform: str = "pc",
) -> Dict[str, Any]:
    """兼容旧调用名；本文件只处理 PC。"""
    platform = str(platform or "pc").strip().lower()
    if platform != "pc":
        raise ValueError("rdc2ue_converter_pc only supports pc, got: {}".format(platform))
    return convert_pc_hlsl_file(input_hlsl_path, output_dir, data_width)

