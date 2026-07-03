import os
import re
import struct
import json
import math

import renderdoc as rd

from .rdc2ue_export_core import (
    MESH_SEMANTICS,
    make_export_result,
    log,
    warn,
)
from .rdc2ue_export_paths import make_mesh_bin_path, make_mesh_json_path
from .rdc2ue_export_vp import clip_to_world_with_inv

SCALAR_PACK_CODES = {
    "float": "f",
    "int": "i",
    "uint": "I",
}

# =============================================================================
# Mesh/PostVS 导出
# =============================================================================

# =============================================================================
# 1. Signature / semantic helper
# =============================================================================

def normalize_semantic(value):
    return str(value or "").strip().upper()


def get_semantic_name(parameter):
    semantic = normalize_semantic(
        getattr(parameter, "semanticIdxName", "")
    )

    if semantic:
        return semantic

    name = normalize_semantic(
        getattr(parameter, "semanticName", "")
    )
    index = int(getattr(parameter, "semanticIndex", 0))

    if not name:
        return ""

    if bool(getattr(parameter, "needSemanticIndex", False)) or index != 0:
        return "{}{}".format(name, index)

    return name


def get_signature_name(parameter):
    """RenderDoc 签名表中的 Name 列，mobile 用它固定匹配 gl_Position。"""
    for field_name in ("varName", "name", "semanticIdxName", "semanticName"):
        value = normalize_semantic(getattr(parameter, field_name, ""))
        if value:
            return value
    return ""


def get_scalar_type(var_type):
    text = str(var_type).lower()

    if "uint" in text or "bool" in text:
        return "uint"

    if "sint" in text or text.endswith(".int") or text == "int":
        return "int"

    return "float"


def normalize_storage_scalar_type(value):
    text = str(value or "float").lower()

    if "uint" in text or "bool" in text:
        return "uint"

    if text == "int" or "sint" in text:
        return "int"

    return "float"


# =============================================================================
# 2. VS Output layout 与 PostVS buffer 读取
# =============================================================================

def collect_vertex_output_layout(pipe):
    """计算 PostVS buffer 布局：返回每个 VS 输出寄存器的 byteOffset 等信息。"""
    reflection = pipe.GetShaderReflection(rd.ShaderStage.Vertex)

    if reflection is None:
        raise RuntimeError("当前 draw 没有 Vertex Shader reflection")

    outputs = []
    for parameter in reflection.outputSignature:
        # 当前 VSOut 只使用 stream 0
        if int(getattr(parameter, "stream", 0)) != 0:
            continue

        reg_index = int(getattr(parameter, "regIndex", 0xFFFFFFFF))
        outputs.append({
            "registerIndex": None if reg_index >= 0xFFFFFFFF else reg_index,
            "name": get_signature_name(parameter),
            "semantic": get_semantic_name(parameter),
            "scalarType": get_scalar_type(getattr(parameter, "varType", "")),
            "components": int(getattr(parameter, "compCount", 0)),
            "systemValue": str(getattr(parameter, "systemValue", "")),
            "byteOffset": 0,
        })

    # 找到 SV_Position 并放到第一个
    position_index = None
    for index, entry in enumerate(outputs):
        if (entry["semantic"] == MESH_SEMANTICS["position"] or
                "POSITION" in entry["systemValue"].upper()):
            position_index = index
            break

    if position_index is None:
        raise RuntimeError("VS output signature 中未找到 SV_Position")

    if position_index != 0:
        outputs.insert(0, outputs.pop(position_index))

    # 计算每个 VSOut 的偏移量（SV_Position 固定按 float4 计）
    byte_offset = 0
    for entry in outputs:
        if entry["semantic"] == MESH_SEMANTICS["position"]:
            entry["components"] = 4
        entry["byteOffset"] = byte_offset
        byte_offset += int(entry["components"]) * 4

    return outputs, byte_offset


def find_output_semantic(vertex_outputs, semantic):
    """按 semantic 找到 VSOut 条目（标准属性 position/tangent/normal/uv 用）。"""
    semantic = normalize_semantic(semantic)
    for entry in vertex_outputs:
        if entry["semantic"] == semantic:
            return entry
    return None


def find_output_register(vertex_outputs, register_index):
    """按寄存器号(vN)找到 VSOut 条目（动态 varying 用）。"""
    for entry in vertex_outputs:
        if entry["registerIndex"] == register_index:
            return entry
    return None


def find_output_name(vertex_outputs, name):
    """按 RenderDoc 签名 Name 列精确匹配 VSOut 条目。"""
    target = normalize_semantic(name)
    for entry in vertex_outputs:
        if entry.get("name") == target:
            return entry
    return None


def find_mobile_output(vertex_outputs, output_name, fallback_register=None, fallback_semantic=None):
    """Mobile 固定 VSOut 槽位：优先按 Name，失败再按 Location/semantic。"""
    source = find_output_name(vertex_outputs, output_name)
    if source is not None:
        return source

    if fallback_semantic:
        source = find_output_semantic(vertex_outputs, fallback_semantic)
        if source is not None:
            return source

    if fallback_register is not None:
        source = find_output_register(vertex_outputs, fallback_register)
        if source is not None:
            return source

    return None


def parse_register_index(register_name):
    """解析 3DMigoto 风格的 vN / wN 别名，返回寄存器号 N。"""
    match = re.fullmatch(r"[vVwW](\d+)", str(register_name or ""))
    return int(match.group(1)) if match else None


def parse_semantic_register(semantic):
    """解析 mobile/SPIRV-Cross 的 TEXCOORDN/COLORN 语义为 Location/Reg。"""
    text = str(semantic or "").strip().upper()
    if not text:
        return None

    match = re.fullmatch(r"(?:TEXCOORD|COLOR)(\d*)", text)
    if not match:
        return None

    digits = match.group(1)
    return int(digits) if digits else 0


def resolve_varying_register(varying):
    """PC 优先使用 vN/wN；mobile 使用 SPIRV-Cross HLSL semantic 中的 Reg。"""
    register_index = parse_register_index(varying.get("register"))
    if register_index is not None:
        return register_index
    return parse_semantic_register(varying.get("semantic"))


def build_varying_layout(varying_inputs, vertex_outputs):
    """将 converter 的 varying 需求映射到 VSOut 寄存器。"""
    resolved = []
    missing = []
    warnings = []

    for varying in varying_inputs:
        custom_input = varying["input"]
        register_index = resolve_varying_register(varying)
        channels = [
            "xyzw".index(channel)
            for channel in str(varying["channels"]).lower()
        ]

        source = (
            find_output_register(vertex_outputs, register_index)
            if register_index is not None
            else None
        )
        if source is None:
            missing.append(custom_input)
            warnings.append(
                "{} 未在 VSOut 中找到寄存器/Location {}".format(
                    custom_input,
                    varying.get("register") or varying.get("semantic")
                )
            )
            continue

        resolved.append({
            "meshAttribute": varying["attribute"],
            "input": custom_input,
            "attribute": varying["attribute"],
            "semantic": varying.get("semantic", ""),
            "type": normalize_storage_scalar_type(varying.get("type")),
            "scalarType": normalize_storage_scalar_type(varying.get("type")),
            "components": len(channels),
            "byteOffset": source["byteOffset"],
            "sourceScalarType": source["scalarType"],
            "channels": channels,
        })

    return resolved, missing, warnings


def read_packed_output(raw_bytes, vertex_index, vertex_stride, output_entry):
    scalar_type = output_entry.get("scalarType", "float")
    component_count = int(output_entry.get("components", 0))
    pack_code = SCALAR_PACK_CODES[scalar_type]
    offset = vertex_index * vertex_stride + int(output_entry["byteOffset"])

    return struct.unpack_from(
        "<{}{}".format(component_count, pack_code),
        raw_bytes,
        offset
    )


def pad_values(values, component_count, defaults):
    result = list(values[:component_count])

    while len(result) < component_count:
        result.append(defaults[len(result)])

    return tuple(result)


def is_nonzero_clip_position(clip_position, epsilon=1.0e-8):
    """判断原始 gl_Position/SV_Position 是否有效非零。"""
    if not all(math.isfinite(float(value)) for value in clip_position):
        return False

    return any(abs(float(value)) > epsilon for value in clip_position)


def read_standard_vertex(raw_bytes, vertex_index, vertex_stride, standard_layout, inv_view_proj):
    position_values = read_packed_output(
        raw_bytes,
        vertex_index,
        vertex_stride,
        standard_layout["position"]
    )
    clip_position = pad_values(
        position_values,
        4,
        (0.0, 0.0, 0.0, 1.0)
    )
    position = clip_to_world_with_inv(inv_view_proj, clip_position)

    tangent_entry = standard_layout.get("tangent")
    normal_entry = standard_layout.get("normal")
    uv_entry = standard_layout.get("uv0")

    if tangent_entry:
        tangent_values = pad_values(
            read_packed_output(
                raw_bytes,
                vertex_index,
                vertex_stride,
                tangent_entry
            ),
            4,
            (1.0, 0.0, 0.0, 1.0)
        )
    else:
        tangent_values = (1.0, 0.0, 0.0, 1.0)

    if normal_entry:
        normal_values = pad_values(
            read_packed_output(
                raw_bytes,
                vertex_index,
                vertex_stride,
                normal_entry
            ),
            3,
            (0.0, 0.0, 1.0)
        )
    else:
        normal_values = (0.0, 0.0, 1.0)

    if uv_entry:
        uv_values = pad_values(
            read_packed_output(
                raw_bytes,
                vertex_index,
                vertex_stride,
                uv_entry
            ),
            2,
            (0.0, 0.0)
        )
    else:
        uv_values = (0.0, 0.0)

    return (
        position,
        tangent_values[:3],
        tangent_values[3],
        normal_values[:3],
        uv_values[:2],
        clip_position,
    )


def read_varying_register(raw_bytes, vertex_index, vertex_stride, varying):
    """从 VSOut 寄存器读出 converter 指定的分量，按 channels 顺序输出。"""
    channels = varying["channels"]
    register_values = read_packed_output(
        raw_bytes,
        vertex_index,
        vertex_stride,
        {
            "scalarType": varying["sourceScalarType"],
            "components": max(channels) + 1,
            "byteOffset": varying["byteOffset"],
        }
    )
    return tuple(register_values[channel] for channel in channels)


def read_postvs_indices(controller, postvs, index_count):
    """读取 PostVS 索引"""
    index_stride = postvs.indexByteStride

    if index_stride not in (2, 4):
        raise ValueError(
            "不支持的 PostVS index stride: {}".format(index_stride)
        )

    index_bytes = controller.GetBufferData(
        postvs.indexResourceId,
        postvs.indexByteOffset,
        index_count * index_stride
    )

    pack_code = "H" if index_stride == 2 else "I"
    indices = []

    for index in range(index_count):
        indices.append(struct.unpack_from(
            "<{}".format(pack_code),
            index_bytes,
            index * index_stride
        )[0])

    return indices


def build_standard_layout(vertex_outputs, mesh_layout="pc"):
    if mesh_layout == "mobile":
        layout = {
            "position": find_output_name(vertex_outputs, "gl_Position"),
            "tangent": find_mobile_output(
                vertex_outputs,
                "out_TEXCOORD10",
                fallback_register=0,
                fallback_semantic="TEXCOORD0",
            ),
            "normal": find_mobile_output(
                vertex_outputs,
                "out_TEXCOORD11",
                fallback_register=1,
                fallback_semantic="TEXCOORD1",
            ),
            "uv0": None,
        }
        if layout["position"] is None:
            raise RuntimeError("动态 VS Output layout 中缺少 gl_Position")
        if layout["tangent"] is None:
            warn("[mobile] VSOut 中未找到 out_TEXCOORD10，TANGENT 将使用默认值")
        if layout["normal"] is None:
            warn("[mobile] VSOut 中未找到 out_TEXCOORD11，NORMAL 将使用默认值")
        return layout

    if mesh_layout != "pc":
        raise RuntimeError("未知 Mesh layout: {}".format(mesh_layout))

    layout = {
        name: find_output_semantic(vertex_outputs, semantic)
        for name, semantic in MESH_SEMANTICS.items()
    }

    if layout["position"] is None:
        raise RuntimeError("动态 VS Output layout 中缺少 SV_Position")

    return layout


def create_empty_mesh_data(varying_layout):
    """同一 draw 的所有 instance 顶点顺序拼接进同一份缓冲，合并为单个 mesh"""
    return {
        "positions": [],
        "tangents": [],
        "binormalSigns": [],
        "normals": [],
        "uvs": [],
        "_nonZeroClipPositionCount": 0,
        "varyings": {
            varying["meshAttribute"]: []
            for varying in varying_layout
        },
    }


def append_vertex_from_vsout(
    raw_bytes,
    vertex_stride,
    vertex_index,
    standard_layout,
    varying_layout,
    mesh_data,
    inv_view_proj
):
    """读取一个顶点的属性"""
    position, tangent, binormal_sign, normal, uv, clip_position = read_standard_vertex(
        raw_bytes,
        vertex_index,
        vertex_stride,
        standard_layout,
        inv_view_proj
    )

    if is_nonzero_clip_position(clip_position):
        mesh_data["_nonZeroClipPositionCount"] += 1

    mesh_data["positions"].append(position)
    mesh_data["tangents"].append(tangent)
    mesh_data["binormalSigns"].append((binormal_sign,))
    mesh_data["normals"].append(normal)
    mesh_data["uvs"].append(uv)

    for varying in varying_layout:
        mesh_data["varyings"][varying["meshAttribute"]].append(
            read_varying_register(
                raw_bytes,
                vertex_index,
                vertex_stride,
                varying
            )
        )


def append_triangle(
    raw_bytes,
    vertex_stride,
    indices,
    tri_start,
    order,
    standard_layout,
    varying_layout,
    mesh_data,
    inv_view_proj
):
    """按三角形拼接三个顶点"""
    for local_index in order:
        vertex_index = indices[tri_start + local_index]

        append_vertex_from_vsout(
            raw_bytes,
            vertex_stride,
            vertex_index,
            standard_layout,
            varying_layout,
            mesh_data,
            inv_view_proj
        )


def append_instance(
    controller,
    instance_id,
    index_count,
    standard_layout,
    varying_layout,
    mesh_data,
    inv_view_proj,
    flip_winding
):
    """读取单个 instance 的 PostVS 数据"""
    postvs = controller.GetPostVSData(
        instance_id,
        0,
        rd.MeshDataStage.VSOut
    )

    # 直接采用 RenderDoc 报告的实际 stride
    vertex_stride = int(postvs.vertexByteStride)

    # 读取 PostVS 数据
    raw_bytes = controller.GetBufferData(
        postvs.vertexResourceId,
        postvs.vertexByteOffset,
        0
    )
    indices = read_postvs_indices(controller, postvs, index_count)

    # 按三角形拼接顶点
    order = (0, 2, 1) if flip_winding else (0, 1, 2)
    triangle_index_count = (index_count // 3) * 3

    for tri_start in range(0, triangle_index_count, 3):
        append_triangle(
            raw_bytes,
            vertex_stride,
            indices,
            tri_start,
            order,
            standard_layout,
            varying_layout,
            mesh_data,
            inv_view_proj
        )


def _channel_text(channels):
    return "".join("xyzw"[int(channel)] for channel in channels)


def _is_finite_number(value):
    return isinstance(value, (int, float)) and math.isfinite(float(value))


def _is_constant_component(values, scalar_type, epsilon):
    """判断同一 draw 所有顶点/instance 的某个 varying 分量是否恒定。"""
    if not values:
        return False, None

    if not all(_is_finite_number(value) for value in values):
        return False, None

    first = values[0]
    if scalar_type == "float":
        min_value = min(float(value) for value in values)
        max_value = max(float(value) for value in values)
        return (max_value - min_value) <= float(epsilon), float(first)

    return all(value == first for value in values), int(first)


def _make_varying_entry_from_layout(varying, channels):
    entry = {
        "input": varying["input"],
        "attribute": varying["attribute"],
        "semantic": varying.get("semantic", ""),
        "type": varying.get("type", varying.get("scalarType", "float")),
        "components": len(channels),
        "channels": _channel_text(channels),
    }
    if varying.get("register"):
        entry["register"] = varying["register"]
    return entry


def _make_constant_entry(varying, constants):
    return {
        "input": varying["input"],
        "attribute": varying["attribute"],
        "semantic": varying.get("semantic", ""),
        "type": varying.get("type", varying.get("scalarType", "float")),
        "channels": _channel_text([item[0] for item in constants]),
        "values": [item[1] for item in constants],
    }


def fold_mobile_constant_varyings(mesh_data, varying_layout, epsilon=1.0e-5):
    """Mobile 专用：把 draw 内恒定的 varying 分量折叠为 shader 常量。"""
    folded_layout = []
    folded_varyings = []
    constant_varyings = []
    folded_scalar_count = 0
    original_scalar_count = 0

    for varying in varying_layout:
        attribute = varying["meshAttribute"]
        values = mesh_data["varyings"].get(attribute, [])
        channels = list(varying["channels"])
        scalar_type = varying.get("scalarType", "float")
        original_scalar_count += len(channels)

        dynamic_channels = []
        dynamic_indices = []
        constants = []

        for value_index, source_channel in enumerate(channels):
            component_values = [item[value_index] for item in values]
            is_constant, constant_value = _is_constant_component(
                component_values,
                scalar_type,
                epsilon,
            )
            if is_constant:
                constants.append((source_channel, constant_value))
                folded_scalar_count += 1
            else:
                dynamic_channels.append(source_channel)
                dynamic_indices.append(value_index)

        if constants:
            constant_varyings.append(_make_constant_entry(varying, constants))

        if not dynamic_channels:
            mesh_data["varyings"].pop(attribute, None)
            continue

        filtered_values = [
            tuple(value[index] for index in dynamic_indices)
            for value in values
        ]
        mesh_data["varyings"][attribute] = filtered_values

        new_layout = dict(varying)
        new_layout["channels"] = dynamic_channels
        new_layout["components"] = len(dynamic_channels)
        folded_layout.append(new_layout)
        folded_varyings.append(_make_varying_entry_from_layout(varying, dynamic_channels))

    return {
        "varyingLayout": folded_layout,
        "varyings": folded_varyings,
        "constantVaryings": constant_varyings,
        "originalScalarCount": original_scalar_count,
        "finalScalarCount": original_scalar_count - folded_scalar_count,
        "foldedScalarCount": folded_scalar_count,
    }


# =============================================================================
# 5. Mesh attribute 打包与文件写出
# =============================================================================

def build_mesh_attributes(mesh_data, varying_layout, include_surface_attributes=True):
    """构造 mesh 属性。"""
    attributes = {
        "POSITION": {
            "data": mesh_data["positions"],
            "componentCount": 3,
            "scalarType": "float",
        },
    }

    if include_surface_attributes:
        attributes.update({
            "TANGENT": {
                "data": mesh_data["tangents"],
                "componentCount": 3,
                "scalarType": "float",
            },
            "BINORMAL_SIGN": {
                "data": mesh_data["binormalSigns"],
                "componentCount": 1,
                "scalarType": "float",
            },
            "NORMAL": {
                "data": mesh_data["normals"],
                "componentCount": 3,
                "scalarType": "float",
            },
            "TEXCOORD_0": {
                "data": mesh_data["uvs"],
                "componentCount": 2,
                "scalarType": "float",
            },
        })

    for varying in varying_layout:
        attribute_name = varying["meshAttribute"]

        attributes[attribute_name] = {
            "data": mesh_data["varyings"][attribute_name],
            "componentCount": varying["components"],
            "scalarType": varying["scalarType"],
        }

    return attributes


def write_mesh_bin(bin_path, attributes):
    vertex_count = len(next(iter(attributes.values()))["data"])
    json_attributes = {}
    byte_offset = 0

    with open(bin_path, "wb") as file:
        for name, info in attributes.items():
            data = info["data"]
            components = int(info["componentCount"])
            scalar_type = info.get("scalarType", "float")
            pack_code = SCALAR_PACK_CODES[scalar_type]

            pack_format = "<{}{}".format(components, pack_code)
            for value in data:
                file.write(struct.pack(pack_format, *value))

            # 标准属性恒为 float，仅在非 float（动态 varying 的 int/uint）时写 type。
            # offset 必须保留：导入侧 JSON 属性是无序映射，需显式偏移定位 bin。
            entry = {"components": components, "offset": byte_offset}
            if scalar_type != "float":
                entry["type"] = scalar_type
            json_attributes[name] = entry
            byte_offset += vertex_count * components * 4

    return json_attributes, vertex_count


def write_mesh_json(json_path, bin_path, attributes, vertex_count, instance_count):
    payload = {
        "buffer": os.path.basename(bin_path),
        "vertices": vertex_count,
        "instances": instance_count,
        "attributes": attributes,
    }
    with open(json_path, "w", encoding="utf-8") as file:
        json.dump(payload, file, indent=2, ensure_ascii=False)


def write_mesh_files(json_path, bin_path, attributes, instance_count):
    json_attributes, vertex_count = write_mesh_bin(bin_path, attributes)
    write_mesh_json(json_path, bin_path, json_attributes, vertex_count, instance_count)
    return bin_path, json_path


# =============================================================================
# 6. Mesh 导出入口
# =============================================================================

def export_mesh(ctx, draw_ctx, varying_inputs):
    """导出当前 draw 的 Mesh。"""
    controller = ctx.controller
    pipe = draw_ctx.pipe
    draw = draw_ctx.draw
    event_id = draw_ctx.event_id

    vertex_outputs, _ = collect_vertex_output_layout(pipe)
    standard_layout = build_standard_layout(
        vertex_outputs,
        ctx.profile.get("meshLayout", "pc")
    )
    varying_layout, missing, warnings = build_varying_layout(
        varying_inputs, vertex_outputs
    )

    mesh_data = create_empty_mesh_data(varying_layout)
    for instance_id in range(draw.numInstances):
        append_instance(
            controller,
            instance_id,
            draw.numIndices,
            standard_layout,
            varying_layout,
            mesh_data,
            ctx.inv_view_proj,
            ctx.options.flip_winding
        )

    if mesh_data.get("_nonZeroClipPositionCount", 0) <= 0:
        raise RuntimeError("gl_Position 全为 0，跳过该 draw")

    varying_fold = None
    final_varying_layout = varying_layout
    if ctx.profile.get("platform") == "mobile":
        varying_fold = fold_mobile_constant_varyings(mesh_data, varying_layout)
        final_varying_layout = varying_fold["varyingLayout"]

    attributes = build_mesh_attributes(
        mesh_data,
        final_varying_layout,
        include_surface_attributes=bool(ctx.profile.get("exportSurfaceAttributes", True)),
    )
    bin_path, json_path = write_mesh_files(
        make_mesh_json_path(ctx.paths, event_id),
        make_mesh_bin_path(ctx.paths, event_id),
        attributes,
        draw.numInstances
    )

    for message in warnings:
        warn(message)

    if varying_fold and varying_fold.get("foldedScalarCount", 0) > 0:
        log("[mobile][const] eid={} varying scalars {} -> {}, folded={}".format(
            event_id,
            varying_fold.get("originalScalarCount", 0),
            varying_fold.get("finalScalarCount", 0),
            varying_fold.get("foldedScalarCount", 0),
        ))

    return make_export_result(
        kind="mesh",
        ok=True,
        warnings=warnings,
        missing=missing,
        data={
            "eventId": event_id,
            "jsonPath": json_path,
            "binPath": bin_path,
            "missingVaryings": missing,
            "varyingFold": varying_fold,
        },
        items=[{
            "type": "mesh",
            "eventId": event_id,
            "jsonPath": json_path,
            "binPath": bin_path,
        }],
    )
