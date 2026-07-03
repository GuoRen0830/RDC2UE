import json
import os

from .rdc2ue_export_core import (
    log,
    make_export_result,
    result_data,
    result_items,
    result_ok,
    warn,
)
from .rdc2ue_export_paths import make_material_json_path, make_rel_path

# =============================================================================
# Material / Scene JSON 写入：把 mesh、shader、资源路径组合成 UE 导入契约
# =============================================================================

# =============================================================================
# 1. Material 可连线性检查
# =============================================================================

def check_material_ready(material_json_path, shader_result, mesh_result):
    """检查写 material.json 所需的核心文件是否完整。"""
    mesh_data = result_data(mesh_result)
    shader_data = result_data(shader_result)

    core_files = [
        mesh_data.get("jsonPath"),
        mesh_data.get("binPath"),
        shader_data.get("hlslPath"),
        shader_data.get("layoutPath"),
    ]
    if result_ok(shader_result) and all(path and os.path.isfile(path) for path in core_files):
        return True

    warn("材质核心文件不完整，跳过 {}".format(
        os.path.basename(material_json_path)
    ))
    return False


# =============================================================================
# 2. Material payload 资源收集
# =============================================================================

def collect_texture_entries(texture_result, material_dir):
    """把 texture/sampler 阶段结果合并为 material.json 的 textures 字段。"""
    texture_items = [
        item for item in result_items(texture_result)
        if item.get("type") == "texture"
    ]
    sampler_items = [
        item for item in result_items(texture_result)
        if item.get("type") == "sampler"
    ]

    texture_entries = {}
    for item in texture_items:
        if not item.get("filePath") or not os.path.isfile(item["filePath"]):
            continue

        entry = {
            "file": make_rel_path(item["filePath"], material_dir),
            "srgb": item["srgb"],
        }
        if item.get("noMipmaps"):
            entry["noMipmaps"] = True
        if item.get("sampler"):
            entry["sampler"] = item["sampler"]
        texture_entries[item["slot"]] = entry

    samplers = {item["slot"]: item for item in sampler_items}

    for usage in result_data(texture_result).get("samplerUses", []):
        owner = usage.get("owner")
        sampler = samplers.get(usage.get("sampler"))
        if owner in texture_entries and sampler:
            texture_entries[owner]["sampler"] = {
                "filter": sampler["filter"],
                "address": sampler["address"],
            }

    return {
        "T{}".format(slot): texture_entries[slot]
        for slot in sorted(texture_entries)
    }


def collect_cb_entries(cb_result, base_dir):
    """把 CB 阶段结果转为 scene/material 使用的 bN -> bin 路径。"""
    entries = {}
    for item in result_items(cb_result):
        file_path = item.get("filePath")
        if file_path and os.path.isfile(file_path):
            entries["b{}".format(item["slot"])] = make_rel_path(file_path, base_dir)
    return entries



def shader_layout(shader_result):
    return result_data(shader_result).get("layout") or {}


def shader_flags(shader_result):
    return shader_layout(shader_result).get("flags") or {}


def shader_uses_discard(shader_result):
    """converter 在 layout.flags 中标记 discard/clip。"""
    return bool(shader_flags(shader_result).get("usesDiscard"))


def shader_is_mobile(shader_result):
    layout = shader_layout(shader_result)
    platform = str(layout.get("platform") or "").lower()
    mode = str(layout.get("materialMode") or "").lower()
    return platform == "mobile" or mode == "mobile_final_color"


# =============================================================================
# 3. Masked / flags 推断
# =============================================================================

def draw_uses_depth_equal(draw_ctx):
    """当前 draw 是否是精确 DepthFunc==Equal。"""
    return bool(getattr(
        draw_ctx,
        "is_depth_equal",
        getattr(draw_ctx, "is_masked", False),
    ))


def resolve_material_masked(draw_ctx, shader_result):
    """Masked 判断：DepthFunc 精确 Equal，或 shader 原始代码含真实 discard 语句。"""
    return bool(draw_uses_depth_equal(draw_ctx) or shader_uses_discard(shader_result))

# =============================================================================
# 4. Material JSON 写出
# =============================================================================

def build_material_payload(
    material_json_path,
    texture_result,
    shader_result,
    mesh_result,
    cb_result,
    buffer_result,
    is_masked
):
    """构建 material.json 内容。"""
    material_dir = os.path.dirname(material_json_path)
    mesh_data = result_data(mesh_result)
    shader_data = result_data(shader_result)

    payload = {
        "mesh": make_rel_path(mesh_data["jsonPath"], material_dir),
        "shader": make_rel_path(shader_data["hlslPath"], material_dir),
        "layout": make_rel_path(shader_data["layoutPath"], material_dir),
    }
    if is_masked:
        payload["masked"] = True

    constant_buffers = collect_cb_entries(cb_result, material_dir)
    if constant_buffers:
        payload["cb"] = constant_buffers

    available_buffers = [
        item for item in result_items(buffer_result)
        if item.get("filePath") and os.path.isfile(item["filePath"])
    ]
    if available_buffers:
        payload["buffers"] = {
            "T{}Data".format(item["slot"]): make_rel_path(
                item["filePath"],
                material_dir
            )
            for item in sorted(available_buffers, key=lambda value: value["slot"])
        }

    texture_entries = collect_texture_entries(texture_result, material_dir)
    if texture_entries:
        payload["textures"] = texture_entries

    return payload


def write_material_json(
    material_json_path,
    texture_result,
    shader_result,
    mesh_result,
    cb_result,
    buffer_result,
    is_masked
):
    """写入材质 JSON 文件。"""
    if os.path.isfile(material_json_path):
        os.remove(material_json_path)

    if not check_material_ready(material_json_path, shader_result, mesh_result):
        return None

    payload = build_material_payload(
        material_json_path,
        texture_result,
        shader_result,
        mesh_result,
        cb_result,
        buffer_result,
        is_masked,
    )

    with open(material_json_path, "w", encoding="utf-8") as file:
        json.dump(payload, file, indent=2, ensure_ascii=False)
    return payload


# =============================================================================
# 5. Scene JSON 写出
# =============================================================================

def build_scene_entry(draw_data, scene_dir):
    mesh_result = draw_data.get("mesh") or {}
    material_result = draw_data.get("material") or {}

    mesh_data = result_data(mesh_result)
    material_data = result_data(material_result)

    mesh_path = mesh_data.get("jsonPath")
    if not mesh_path or not os.path.isfile(mesh_path):
        return None

    entry = {
        "eid": draw_data.get("eventId"),
        "mesh": make_rel_path(mesh_path, scene_dir),
    }
    material_path = material_data.get("materialPath")
    if material_path and os.path.isfile(material_path):
        entry["material"] = make_rel_path(material_path, scene_dir)
    return entry


def write_scene_json(scene_path, draw_results, platform="pc"):
    """写 scene.json：PC/Mobile 使用同一 draw 记录结构。"""
    scene_dir = os.path.dirname(scene_path)
    draws = []

    for result in draw_results:
        entry = build_scene_entry(result_data(result), scene_dir)
        if entry:
            draws.append(entry)

    with open(scene_path, "w", encoding="utf-8") as file:
        json.dump({"platform": platform, "draws": draws}, file, indent=2, ensure_ascii=False)


# =============================================================================
# 6. Material 导出入口
# =============================================================================

def export_material(
    ctx,
    draw_ctx,
    texture_result,
    shader_result,
    mesh_result,
    cb_result,
    buffer_result
):
    """写出当前 draw 的 material.json。"""
    material_path = make_material_json_path(ctx.paths, draw_ctx.event_id)
    depth_equal = draw_uses_depth_equal(draw_ctx)
    uses_discard = shader_uses_discard(shader_result)
    is_masked = bool(depth_equal or uses_discard)
    if shader_is_mobile(shader_result):
        log("[RDC2UE][MobileMask] eid={} masked={} depthEqual={} discard={}".format(
            draw_ctx.event_id,
            int(is_masked),
            int(depth_equal),
            int(uses_discard),
        ))

    payload = write_material_json(
        material_path,
        texture_result,
        shader_result,
        mesh_result,
        cb_result,
        buffer_result,
        is_masked
    )

    if not payload:
        return make_export_result(
            kind="material",
            ok=False,
            missing=["material_json"],
            data={
                "materialPath": None,
                "payload": None,
            },
        )

    return make_export_result(
        kind="material",
        ok=True,
        data={
            "materialPath": material_path,
            "payload": payload,
        },
        items=[{
            "type": "material",
            "filePath": material_path,
        }],
    )
