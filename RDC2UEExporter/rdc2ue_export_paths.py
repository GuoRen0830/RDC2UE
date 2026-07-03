import os
import re

# =============================================================================
# 路径管理：统一生成所有导出路径，JSON 中统一写相对路径
# =============================================================================

def create_export_paths(output_dir, start_eid, end_eid, platform="pc"):
    platform_text = str(platform or "pc").strip().lower()
    root = os.path.join(
        os.path.abspath(os.path.normpath(output_dir)),
        "{}_range_{}_{}".format(platform_text, start_eid, end_eid)
    )
    return {
        "range": root,
        "scene": os.path.join(root, "scene.json"),
        "meshes": os.path.join(root, "meshes"),
        "materials": os.path.join(root, "materials"),
        "textures": os.path.join(root, "textures"),
        "shaders": os.path.join(root, "shaders"),
        "data": os.path.join(root, "data"),
        "export_log": os.path.join(root, "rdc2ue_export_log.txt"),
    }


def ensure_export_dirs(paths):
    for name in ("range", "meshes", "materials", "textures", "shaders", "data"):
        os.makedirs(paths[name], exist_ok=True)


def make_rel_path(path, base_dir):
    """生成 JSON 使用的相对路径，并统一使用正斜杠。"""
    path = os.path.abspath(os.path.normpath(os.fspath(path)))
    base_dir = os.path.abspath(os.path.normpath(os.fspath(base_dir)))

    try:
        rel_path = os.path.relpath(path, base_dir)
    except ValueError as e:
        raise ValueError(
            "无法生成相对路径：path='{}', base='{}', 原因：{}".format(
                path,
                base_dir,
                e
            )
        )

    return rel_path.replace("\\", "/")


def make_mesh_json_path(paths, event_id):
    return os.path.join(
        paths["meshes"],
        "mesh_eid_{}.json".format(event_id)
    )


def make_mesh_bin_path(paths, event_id):
    return os.path.join(
        paths["meshes"],
        "mesh_eid_{}.bin".format(event_id)
    )


def make_material_json_path(paths, event_id):
    return os.path.join(
        paths["materials"],
        "mat_eid_{}.json".format(event_id)
    )


def make_texture_filename(texture_id, mip=0, slice_index=0):
    texture_id_text = str(texture_id).replace("ResourceId::", "")

    if mip == 0 and slice_index == 0:
        return "T_{}_rdc.png".format(texture_id_text)

    return "T_{}_m{}_s{}_rdc.png".format(
        texture_id_text,
        mip,
        slice_index
    )


def make_texture_path(paths, texture_id, mip=0, slice_index=0):
    return os.path.join(
        paths["textures"],
        make_texture_filename(texture_id, mip, slice_index)
    )


def resource_id_text(resource_id):
    text = str(resource_id or "")
    text = text.replace("ResourceId::", "")
    text = text.replace("ResourceId(", "").rstrip(")")
    text = re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")
    return text or "0"


def make_shared_shader_dir(paths, shader_resource_id):
    return os.path.join(
        paths["shaders"],
        "ps_{}".format(resource_id_text(shader_resource_id))
    )


def make_cb_data_path(paths, resource_id, event_id, slot=None, byte_offset=None, byte_size=None):
    """生成 CB 文件路径。

    Mobile/Vulkan 常见多个 cbuffer 绑定到同一个底层 ring buffer，
    必须把 slot/offset/size 放进路径，避免 b4/b5 互相覆盖。
    """
    base = "cb_eid_{}_{}".format(event_id, resource_id_text(resource_id))
    if slot is not None:
        base += "_b{}".format(int(slot))
    if byte_offset is not None:
        base += "_o{}".format(int(byte_offset))
    if byte_size is not None:
        base += "_s{}".format(int(byte_size))
    return os.path.join(paths["data"], base + ".bin")


def make_buffer_data_path(paths, event_id, slot):
    return os.path.join(paths["data"], "eid_{}".format(event_id), "t{}data.bin".format(slot))


def make_shader_bytecode_path(shader_dir):
    return os.path.join(shader_dir, "ps_bytecode.dxbc")


def make_decompiled_hlsl_path(shader_dir):
    return os.path.join(shader_dir, "ps_decompiled.hlsl")


def make_shader_spirv_path(shader_dir):
    return os.path.join(shader_dir, "pixel_shader.spv")


def make_mobile_original_hlsl_path(shader_dir):
    return os.path.join(shader_dir, "original_mobile_ps.hlsl")
