import hashlib
import os
import re
import struct
import zlib

import renderdoc as rd

from .rdc2ue_export_core import (
    add_result_item,
    make_export_result,
    mark_result_failed,
    is_null_resource_id,
    log,
    warn,
    write_binary_file,
)
from .rdc2ue_export_paths import (
    make_buffer_data_path,
    make_cb_data_path,
    make_texture_path,
)

# =============================================================================
# Resource 导出：CB / Buffer SRV / Texture / Sampler / GBuffer 中性化
# =============================================================================

# =============================================================================
# 1. GBuffer 中性化
# =============================================================================

def find_gbuffer_resource_ids(controller, before_event_id):
    """从导出范围开头向前倒扫，只检查 draw 项，找到最近的 3RT + Depth 后返回三个 RT ResourceID。"""
    draws = []

    def visit(actions):
        for action in actions:
            # 递归必须无条件执行，不能被父级 marker 的 eventId 截断
            visit(action.children)

            # 只收集导出起点之前的 drawcall
            if action.eventId >= before_event_id:
                continue

            if action.flags & rd.ActionFlags.Drawcall:
                draws.append(action)

    visit(controller.GetRootActions())
    draws.sort(key=lambda action: action.eventId)

    for action in reversed(draws):
        controller.SetFrameEvent(action.eventId, False)
        pipe = controller.GetPipelineState()

        color_ids = [
            target.resource
            for target in pipe.GetOutputTargets()
            if not is_null_resource_id(target.resource)
        ]

        depth = pipe.GetDepthTarget()

        if len(color_ids) == 3 and not is_null_resource_id(depth.resource):
            log("识别到 3RT + Depth：eventId={}".format(action.eventId))
            log("  RT0 = {}".format(color_ids[0]))
            log("  RT1 = {}".format(color_ids[1]))
            log("  RT2 = {}".format(color_ids[2]))
            log("  Depth = {}".format(depth.resource))
            return color_ids

    warn("未识别到 3RT + Depth，跳过 GBuffer 中性化替换")
    return []


def replace_gbuffer_textures(paths, gbuffer_ids, neutral_rgba):
    """用代码生成的 1x1 中性图覆盖三张已导出的 GBuffer；如果未识别到则忽略。"""
    if len(gbuffer_ids) != 3:
        return

    def chunk(tag, data):
        return (
            struct.pack(">I", len(data)) +
            tag +
            data +
            struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
        )

    def make_png(rgba):
        raw = b"\x00" + bytes(rgba)
        return (
            b"\x89PNG\r\n\x1a\n" +
            chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(raw)) +
            chunk(b"IEND", b"")
        )

    for index, resource_id in enumerate(gbuffer_ids):
        texture_path = make_texture_path(paths, resource_id)
        with open(texture_path, "wb") as file:
            file.write(make_png(neutral_rgba[index]))

        log("已中性化替换 GBuffer{}：{} -> {}".format(
            index,
            resource_id,
            texture_path
        ))


# =============================================================================
# 2. Constant Buffer 导出
# =============================================================================

def normalize_resource_name(name):
    """统一资源名，兼容 HLSLCC_CBh 与 HLSLCC_CBh_var 这类差异。"""
    text = str(name or "").lower()
    if text.endswith("_var"):
        text = text[:-4]
    return re.sub(r"[^a-z0-9]+", "", text)


def collect_cbuffer_name_candidates(cb_infos):
    """从可选 cbuffer 元数据中收集 slot -> 名称集合。"""
    result = {}
    for item in cb_infos or []:
        if not isinstance(item, dict) or "slot" not in item:
            continue
        try:
            slot = int(item.get("slot"))
        except Exception:
            continue

        names = result.setdefault(slot, set())
        for key in ("name", "resourceName", "cbuffer", "bufferName"):
            value = item.get(key)
            if value:
                names.add(normalize_resource_name(value))

        for member in item.get("members") or []:
            if isinstance(member, dict) and member.get("name"):
                names.add(normalize_resource_name(member.get("name")))
    return result


def constant_block_name(block):
    """RenderDoc 不同后端字段名略有差异，这里集中做兼容读取。"""
    for key in ("name", "resourceName", "variableName"):
        value = getattr(block, key, None)
        if value:
            return str(value)
    return ""


def block_name_matches(block, candidates):
    block_name = normalize_resource_name(constant_block_name(block))
    if not block_name:
        return False
    for candidate in candidates or []:
        if not candidate:
            continue
        if block_name == candidate or block_name.startswith(candidate) or candidate.startswith(block_name):
            return True
    return False


def build_pixel_constant_block_map(reflection, required_slots, cb_infos=None):
    """建立 shader 逻辑 bN 到 RenderDoc reflection index 的映射。"""
    slots = unique_int_values(required_slots)
    blocks = [
        (index, block)
        for index, block in enumerate(reflection.constantBlocks)
        if int(getattr(block, "fixedBindSetOrSpace", 0)) == 0
    ]

    mapping = {}
    used_indices = set()

    # 1) PC / D3D 常规情况：HLSL bN 与 fixedBindNumber 一致。
    for slot in slots:
        for block_index, block in blocks:
            if block_index in used_indices:
                continue
            if int(getattr(block, "fixedBindNumber", -1)) == slot:
                mapping[slot] = (block_index, block)
                used_indices.add(block_index)
                break

    # 2) 可选名称匹配：仅当调用方传入 cbuffer 元信息时使用。
    name_candidates = collect_cbuffer_name_candidates(cb_infos)
    for slot in slots:
        if slot in mapping:
            continue
        candidates = name_candidates.get(slot)
        if not candidates:
            continue
        for block_index, block in blocks:
            if block_index in used_indices:
                continue
            if block_name_matches(block, candidates):
                mapping[slot] = (block_index, block)
                used_indices.add(block_index)
                break

    # 3) mobile/Vulkan 兜底：layout 的 cb 列表和 reflection block 顺序通常保持一致。
    remaining_slots = [slot for slot in slots if slot not in mapping]
    remaining_blocks = [
        (block_index, block)
        for block_index, block in blocks
        if block_index not in used_indices
    ]

    for slot, (block_index, block) in zip(remaining_slots, remaining_blocks):
        mapping[slot] = (block_index, block)
        used_indices.add(block_index)

    return mapping


def choose_constant_buffer_read_size(block, descriptor, row_byte_length):
    """优先使用 Shader reflection 声明大小，否则退回绑定大小。"""
    declared_size = int(block.byteSize)
    if declared_size > 0:
        return declared_size
    return int(descriptor.byteSize)


def unique_int_values(values):
    return sorted({int(value) for value in values})


def get_pixel_reflection(pipe, result, failure_message):
    reflection = pipe.GetShaderReflection(rd.ShaderStage.Pixel)
    if reflection is None:
        mark_result_failed(result, failure_message)
    return reflection


def read_constant_buffer_bytes(controller, descriptor, size):
    return bytes(controller.GetBufferData(
        descriptor.resource,
        int(descriptor.byteOffset),
        size
    ))[:size]


def write_deduplicated_cb(ctx, event_id, slot, descriptor, raw):
    content_id = hashlib.sha256(raw).hexdigest()
    file_path = ctx.cb_cache.get(content_id)
    if not file_path or not os.path.isfile(file_path):
        file_path = make_cb_data_path(
            ctx.paths,
            descriptor.resource,
            event_id,
            slot=slot,
            byte_offset=int(descriptor.byteOffset),
            byte_size=len(raw),
        )
        write_binary_file(file_path, raw)
        ctx.cb_cache[content_id] = file_path
    return file_path


def export_single_constant_buffer(ctx, draw_ctx, slot, block_index, block):
    descriptor = draw_ctx.pipe.GetConstantBlock(
        rd.ShaderStage.Pixel, block_index, 0
    ).descriptor
    if is_null_resource_id(descriptor.resource):
        raise RuntimeError("b{} 未绑定".format(slot))

    size = choose_constant_buffer_read_size(
        block,
        descriptor,
        ctx.options.data_width * 4
    )
    raw = read_constant_buffer_bytes(ctx.controller, descriptor, size)
    file_path = write_deduplicated_cb(ctx, draw_ctx.event_id, slot, descriptor, raw)
    log("[RDC2UE][CB] eid={} b{} -> reflectionIndex={} bind={} name={} res={} offset={} size={}".format(
        draw_ctx.event_id,
        slot,
        block_index,
        int(getattr(block, "fixedBindNumber", -1)),
        constant_block_name(block),
        descriptor.resource,
        int(descriptor.byteOffset),
        len(raw),
    ))
    return {
        "slot": slot,
        "filePath": file_path,
    }


def export_constant_buffers(ctx, draw_ctx, required_slots, cb_infos=None):
    """逐个导出当前 draw 所需的 CB，并按原始字节内容去重。"""
    slots = unique_int_values(required_slots)
    result = make_export_result(kind="cb")
    if not slots:
        return result

    reflection = get_pixel_reflection(
        draw_ctx.pipe,
        result,
        "Pixel Shader reflection 缺失，无法导出 CB",
    )
    if reflection is None:
        return result

    block_map = build_pixel_constant_block_map(reflection, slots, cb_infos)

    for slot in slots:
        try:
            if slot not in block_map:
                raise RuntimeError("Pixel Shader reflection 中找不到 b{}".format(slot))
            block_index, block = block_map[slot]
            add_result_item(
                result,
                export_single_constant_buffer(ctx, draw_ctx, slot, block_index, block),
            )
        except Exception as exception:
            message = "CB 导出失败 eid={} b{}: {}".format(
                draw_ctx.event_id,
                slot,
                exception
            )
            warn(message)
            mark_result_failed(result, message, missing="b{}".format(slot))

    return result


# =============================================================================
# 3. Buffer / StructuredBuffer 数据导出
# =============================================================================

def align_up(value, alignment):
    return ((value + alignment - 1) // alignment) * alignment

def find_pixel_readonly_buffer(reflection, slot):
    """将 HLSL tN 映射到 ShaderReflection.readOnlyResources。"""
    for resource_index, resource in enumerate(reflection.readOnlyResources):
        if (int(resource.fixedBindNumber) == slot and
                int(resource.fixedBindSetOrSpace) == 0 and
                not bool(resource.isTexture)):
            return resource_index, resource

    raise RuntimeError("Pixel Shader reflection 中找不到 Buffer t{}".format(slot))


def find_used_readonly_descriptor(pipe, resource_index):
    """根据 reflection index 找到当前 draw 的 SRV descriptor"""
    for used_descriptor in pipe.GetReadOnlyResources(rd.ShaderStage.Pixel):
        access = used_descriptor.access
        if int(access.index) == resource_index and int(access.arrayElement) == 0:
            return used_descriptor

    raise RuntimeError(
        "当前 draw 找不到 readOnlyResources[{}] 的 descriptor".format(resource_index)
    )


def collect_buffer_lengths(controller):
    return {
        str(buffer.resourceId): int(buffer.length)
        for buffer in controller.GetBuffers()
    }


def choose_buffer_view_size(descriptor, resource_length):
    bound_offset = int(descriptor.byteOffset)
    bound_size = int(descriptor.byteSize)
    available_size = resource_length - bound_offset

    if bound_size <= 0 or bound_size > available_size:
        return available_size
    return bound_size


def pack_buffer_data(raw_bytes, width):
    bytes_per_pixel = 4
    source_byte_length = len(raw_bytes)
    packed_source_length = align_up(source_byte_length, bytes_per_pixel)
    row_byte_length = width * bytes_per_pixel
    height = max(
        1,
        (packed_source_length + row_byte_length - 1) // row_byte_length
    )
    byte_length = width * height * bytes_per_pixel

    packed_bytes = bytearray(byte_length)
    packed_bytes[:source_byte_length] = raw_bytes

    return packed_bytes, height, byte_length


def normalize_required_buffer_inputs(required_inputs):
    """按 slot 去重并保留 layout 中的 buffer 需求信息。"""
    return list({
        int(item["slot"]): dict(item)
        for item in required_inputs
    }.values())


def read_buffer_view_bytes(controller, descriptor, size):
    return bytes(controller.GetBufferData(
        descriptor.resource,
        int(descriptor.byteOffset),
        size
    ))[:size]


def export_single_buffer_resource(ctx, draw_ctx, reflection, lengths, input_info):
    slot = int(input_info.get("slot", -1))
    resource_index, _ = find_pixel_readonly_buffer(reflection, slot)
    descriptor = find_used_readonly_descriptor(draw_ctx.pipe, resource_index).descriptor
    resource_length = lengths.get(str(descriptor.resource))
    if resource_length is None:
        raise RuntimeError("t{} 不是可读取 Buffer".format(slot))

    size = choose_buffer_view_size(descriptor, resource_length)
    if size <= 0:
        raise RuntimeError("SRV view 大小为 0")

    raw = read_buffer_view_bytes(ctx.controller, descriptor, size)
    packed, _, _ = pack_buffer_data(raw, ctx.options.data_width)
    file_path = make_buffer_data_path(ctx.paths, draw_ctx.event_id, slot)
    write_binary_file(file_path, packed)
    return {
        "slot": slot,
        "filePath": file_path,
    }


def export_buffer_resources(ctx, draw_ctx, required_inputs):
    """导出 converter 需要的 Buffer/StructuredBuffer 数据。"""
    inputs = normalize_required_buffer_inputs(required_inputs)
    result = make_export_result(kind="buffer")
    if not inputs:
        return result

    reflection = get_pixel_reflection(
        draw_ctx.pipe,
        result,
        "Pixel Shader reflection 缺失，无法导出 Buffer SRV",
    )
    if reflection is None:
        return result

    lengths = collect_buffer_lengths(ctx.controller)
    for input_info in inputs:
        slot = int(input_info.get("slot", -1))
        try:
            add_result_item(
                result,
                export_single_buffer_resource(ctx, draw_ctx, reflection, lengths, input_info),
            )
        except Exception as exception:
            message = "Buffer 导出失败 eid={} T{}Data: {}".format(
                draw_ctx.event_id,
                slot,
                exception
            )
            warn(message)
            mark_result_failed(result, message, missing="T{}Data".format(slot))
    return result


# =============================================================================
# 4. Texture / Sampler 反射与绑定解析
# =============================================================================

def collect_texture_descriptions(controller):
    """收集所有 Texture 描述"""
    return {
        str(texture.resourceId): texture
        for texture in controller.GetTextures()
    }


def find_pixel_readonly_texture(reflection, slot):
    """将 HLSL tN 映射到 Pixel Shader 的 Texture resource"""
    for resource_index, resource in enumerate(reflection.readOnlyResources):
        if (int(resource.fixedBindNumber) == slot and
                int(resource.fixedBindSetOrSpace) == 0 and
                bool(resource.isTexture)):
            return resource_index, resource

    raise RuntimeError("Pixel Shader reflection 中找不到 Texture t{}".format(slot))


def is_mobile_context(ctx):
    """mobile/Vulkan 的 sampler binding 与 D3D/PC 不同，单独处理。"""
    return str(ctx.profile.get("platform", "")).lower() == "mobile"


def find_pixel_sampler(reflection, slot):
    """PC 路径：按 HLSL sN 精确匹配 reflection sampler。"""
    for sampler_index, sampler in enumerate(reflection.samplers):
        if int(sampler.fixedBindNumber) == slot and int(sampler.fixedBindSetOrSpace) == 0:
            return sampler_index, sampler

    raise RuntimeError("Pixel Shader reflection 中找不到 Sampler s{}".format(slot))


def find_used_sampler_descriptor(pipe, sampler_index):
    """PC 路径：根据 reflection sampler index 找到独立 sampler descriptor。"""
    for used_descriptor in pipe.GetSamplers(rd.ShaderStage.Pixel):
        access = used_descriptor.access
        if int(access.index) == sampler_index and int(access.arrayElement) == 0:
            return used_descriptor

    raise RuntimeError("当前 draw 找不到 samplers[{}] 的 descriptor".format(sampler_index))


def has_sampler_state(value):
    """判断对象本身是不是 RenderDoc sampler state。"""
    if value is None:
        return False
    return (
        hasattr(value, "addressU") and
        hasattr(value, "addressV") and
        hasattr(value, "addressW") and
        hasattr(value, "filter")
    )


def find_sampler_state_in_object(value, depth=0, visited=None):
    """从 RenderDoc descriptor/usedDescriptor 中递归寻找 sampler state。"""
    if value is None:
        return None

    if visited is None:
        visited = set()

    object_id = id(value)
    if object_id in visited:
        return None
    visited.add(object_id)

    if has_sampler_state(value):
        return value

    if depth >= 3:
        return None

    # 先查常见字段，避免 dir() 过度遍历。
    common_fields = (
        "sampler",
        "samplerState",
        "imageSampler",
        "textureSampler",
        "combinedSampler",
        "desc",
        "descriptor",
    )

    for field_name in common_fields:
        try:
            child = getattr(value, field_name, None)
        except Exception:
            continue

        sampler = find_sampler_state_in_object(child, depth + 1, visited)
        if sampler is not None:
            return sampler

    # RenderDoc Python 对象字段在不同版本可能不完全一致，做一层兜底扫描。
    if depth <= 1:
        try:
            names = dir(value)
        except Exception:
            names = []

        for name in names:
            if name.startswith("_") or name in common_fields:
                continue

            try:
                child = getattr(value, name)
            except Exception:
                continue

            if callable(child) or isinstance(child, (str, bytes, int, float, bool)):
                continue

            sampler = find_sampler_state_in_object(child, depth + 1, visited)
            if sampler is not None:
                return sampler

    return None


def collect_public_field_names(value):
    """用于报错时输出 RenderDoc 对象可见字段，方便继续定位。"""
    try:
        names = [
            name for name in dir(value)
            if not name.startswith("_") and not callable(getattr(value, name, None))
        ]
    except Exception:
        names = []
    return names[:40]


def resolve_pc_sampler_descriptor(draw_ctx, reflection, slot):
    """PC 原逻辑：sN -> reflection.samplers -> pipe.GetSamplers。"""
    sampler_index, shader_sampler = find_pixel_sampler(reflection, slot)
    descriptor = find_used_sampler_descriptor(draw_ctx.pipe, sampler_index)
    return sampler_index, shader_sampler, descriptor


def find_mobile_bound_sampler_by_access(pipe, sampler_slot):
    """mobile 独立 sampler：不依赖 reflection.samplers，直接从绑定表里按 access.index 找。"""
    for used_descriptor in pipe.GetSamplers(rd.ShaderStage.Pixel):
        access = used_descriptor.access
        if int(access.index) == int(sampler_slot) and int(access.arrayElement) == 0:
            sampler = find_sampler_state_in_object(used_descriptor)
            if sampler is not None:
                return -1, None, used_descriptor

    raise RuntimeError("GetSamplers 中找不到绑定 s{}".format(sampler_slot))


def find_mobile_texture_used_descriptor(draw_ctx, reflection, texture_slot):
    """mobile combined image sampler：按 texture slot 找 readOnly descriptor。"""
    resource_index, _ = find_pixel_readonly_texture(reflection, texture_slot)
    return find_used_readonly_descriptor(draw_ctx.pipe, resource_index)


def resolve_mobile_sampler_descriptor(draw_ctx, reflection, usage):
    """mobile sampler 单独映射。"""
    sampler_slot = int(usage["sampler"])

    texture_candidates = []
    for key in ("texture", "owner"):
        value = usage.get(key)
        if value is None:
            continue
        value = int(value)
        if value not in texture_candidates:
            texture_candidates.append(value)

    errors = []

    # A. mobile 独立 sampler：直接从 pipe.GetSamplers 的实际绑定里找 sN。
    try:
        return find_mobile_bound_sampler_by_access(draw_ctx.pipe, sampler_slot)
    except Exception as exception:
        errors.append(str(exception))

    # B. mobile combined image sampler：从本次使用的 texture descriptor 中找 sampler state。
    for texture_slot in texture_candidates:
        try:
            used_descriptor = find_mobile_texture_used_descriptor(draw_ctx, reflection, texture_slot)
            sampler = find_sampler_state_in_object(used_descriptor)
            if sampler is not None:
                return -1, None, sampler

            sampler = find_sampler_state_in_object(getattr(used_descriptor, "descriptor", None))
            if sampler is not None:
                return -1, None, sampler

            errors.append(
                "Texture t{} descriptor 中找不到 sampler state，可见字段 used={} desc={}".format(
                    texture_slot,
                    collect_public_field_names(used_descriptor),
                    collect_public_field_names(getattr(used_descriptor, "descriptor", None)),
                )
            )
        except Exception as exception:
            errors.append("Texture t{}: {}".format(texture_slot, exception))

    raise RuntimeError(
        "Mobile Sampler s{} 映射失败：{}".format(
            sampler_slot,
            "；".join(errors)
        )
    )


def resolve_sampler_descriptor(ctx, draw_ctx, reflection, usage, requested_slots):
    """按平台解析 sampler descriptor。"""
    slot = int(usage["sampler"])

    if is_mobile_context(ctx):
        return resolve_mobile_sampler_descriptor(draw_ctx, reflection, usage)

    return resolve_pc_sampler_descriptor(draw_ctx, reflection, slot)


# =============================================================================
# 5. Texture 文件导出与元数据
# =============================================================================

def save_texture(
    controller,
    texture_id,
    texture_path,
    mip,
    slice_index
):
    """保存纹理到文件"""
    if os.path.isfile(texture_path):
        return texture_path

    os.makedirs(os.path.dirname(texture_path), exist_ok=True)

    texsave = rd.TextureSave()
    texsave.resourceId = texture_id
    texsave.mip = mip
    texsave.slice.sliceIndex = slice_index
    texsave.alpha = rd.AlphaMapping.Preserve
    texsave.destType = rd.FileType.PNG

    controller.SaveTexture(texsave, texture_path)

    if not os.path.isfile(texture_path):
        raise RuntimeError(
            "RenderDoc 未生成纹理文件: {}".format(texture_path)
        )

    return texture_path


def enum_tail(value):
    """把 RenderDoc 枚举或字符串收敛成稳定小写 token。"""
    return str(value or "").split(".")[-1].strip().lower()


def normalize_filter_token(value):
    token = enum_tail(value)
    if token in ("point", "nearest"):
        return "point"
    if token in ("linear", "bilinear", "trilinear"):
        return "linear"
    if token in ("anisotropic", "aniso"):
        return "anisotropic"
    if token in ("normal", "comparison", "minimum", "maximum"):
        return token
    return token or "linear"


def normalize_address_token(value):
    token = enum_tail(value)
    if token in ("wrap", "repeat"):
        return "wrap"
    if token in ("clamp", "clamptoedge", "clampedge"):
        return "clamp"
    if token in ("mirror", "mirroredrepeat"):
        return "mirror"
    if token in ("mirroronce", "mirroredonce"):
        return "mirror_once"
    if token == "border":
        return "border"
    return token or "wrap"


def sampler_filter_json(texture_filter):
    """统一 PC/Mobile sampler filter 字符串。"""
    return [
        normalize_filter_token(texture_filter.minify),
        normalize_filter_token(texture_filter.magnify),
        normalize_filter_token(texture_filter.mip),
        normalize_filter_token(texture_filter.filter),
    ]


def sampler_address_json(sampler):
    """统一 PC/Mobile sampler address 字符串。"""
    return [
        normalize_address_token(sampler.addressU),
        normalize_address_token(sampler.addressV),
        normalize_address_token(sampler.addressW),
    ]


def sampler_metadata_from_sampler(sampler):
    """转为 UE 导入侧需要的最小 sampler 信息，枚举已归一化。"""
    return {
        "filter": sampler_filter_json(sampler.filter),
        "address": sampler_address_json(sampler),
    }


def make_sampler_metadata(slot, sampler_index, shader_sampler, descriptor):
    """保存 sampler 数据。"""
    sampler = find_sampler_state_in_object(descriptor)
    if sampler is None:
        raise RuntimeError("descriptor 中找不到 sampler state")

    data = sampler_metadata_from_sampler(sampler)
    data.update({
        "type": "sampler",
        "slot": slot,
        "anisotropy": float(getattr(sampler, "maxAnisotropy", 1.0) or 1.0),
    })
    return data


def format_is_srgb(resource_format):
    """判断 RenderDoc ResourceFormat 是否使用 sRGB 读取。"""
    if resource_format is None:
        return False

    try:
        return bool(resource_format.SRGBCorrected())
    except Exception:
        return "srgb" in str(resource_format).lower()


def default_texture_sampler_metadata():
    """Texture-default 模式兜底采样器；PC/Mobile 正常路径均优先使用 separate sampler。"""
    return {
        "filter": ["linear", "linear", "point", "normal"],
        "address": ["wrap", "wrap", "wrap"],
    }


def make_texture_metadata(
    requirement,
    descriptor,
    texture_description,
    texture_path,
    include_sampler=False,
    force_no_mipmaps=False,
):
    srgb = (
        format_is_srgb(descriptor.format) or
        format_is_srgb(texture_description.format)
    )

    data = {
        "type": "texture",
        "slot": int(requirement["slot"]),
        "filePath": texture_path,
        "srgb": srgb,
    }
    if force_no_mipmaps:
        data["noMipmaps"] = True
    if include_sampler:
        data["sampler"] = default_texture_sampler_metadata()
    return data


def collect_sampler_usages_by_slot(sampler_uses):
    """每个 sN 保留一条带 texture/owner 上下文的 usage。"""
    result = {}
    for usage in sampler_uses or []:
        if usage.get("sampler") is None:
            continue
        slot = int(usage["sampler"])
        result.setdefault(slot, dict(usage))
    return result


def make_texture_result(sampler_uses):
    return make_export_result(
        kind="texture",
        data={"samplerUses": list(sampler_uses)},
    )


def normalize_required_texture_inputs(texture_inputs):
    """按 slot 去重 texture 需求，保留 converter layout 给出的字段。"""
    return list({
        int(item["slot"]): dict(item)
        for item in texture_inputs
    }.values())


def export_single_texture2d(ctx, draw_ctx, reflection, descriptions, requirement, include_sampler):
    slot = int(requirement["slot"])
    resource_index, _ = find_pixel_readonly_texture(reflection, slot)
    descriptor = find_used_readonly_descriptor(draw_ctx.pipe, resource_index).descriptor
    description = descriptions.get(str(descriptor.resource))
    if description is None:
        raise RuntimeError("纹理描述不存在")

    mip = int(descriptor.firstMip)
    slice_index = int(descriptor.firstSlice)
    texture_path = make_texture_path(ctx.paths, descriptor.resource, mip, slice_index)
    save_texture(ctx.controller, descriptor.resource, texture_path, mip, slice_index)

    force_no_mipmaps = bool(
        is_mobile_context(ctx) and (
            requirement.get("usesSampleGrad") or requirement.get("sampleGrad")
        )
    )

    return make_texture_metadata(
        requirement,
        descriptor,
        description,
        texture_path,
        include_sampler=include_sampler,
        force_no_mipmaps=force_no_mipmaps,
    )


def export_texture2d_items(ctx, draw_ctx, texture_inputs, include_sampler):
    """只导出 Texture2D PNG；include_sampler=True 只作为旧 texture_default 模式兜底。"""
    inputs = normalize_required_texture_inputs(texture_inputs)
    result = make_texture_result([])
    if not inputs:
        return result

    reflection = get_pixel_reflection(
        draw_ctx.pipe,
        result,
        "Pixel Shader reflection 缺失，无法导出 Texture",
    )
    if reflection is None:
        return result

    descriptions = collect_texture_descriptions(ctx.controller)
    for requirement in inputs:
        slot = int(requirement["slot"])
        try:
            add_result_item(
                result,
                export_single_texture2d(
                    ctx,
                    draw_ctx,
                    reflection,
                    descriptions,
                    requirement,
                    include_sampler,
                ),
            )
        except Exception as exception:
            message = "纹理导出失败 eid={} T{}: {}".format(
                draw_ctx.event_id,
                slot,
                exception,
            )
            warn(message)
            mark_result_failed(result, message, missing="T{}".format(slot))
    return result


def export_sampler_items(ctx, draw_ctx, sampler_uses, result):
    """导出 sampler 状态，并复用 PC 的 texture variant 链路。"""
    result["data"]["samplerUses"] = list(sampler_uses)

    usage_by_slot = collect_sampler_usages_by_slot(sampler_uses)
    sampler_slots = sorted(usage_by_slot)
    if not sampler_slots:
        return result

    reflection = get_pixel_reflection(
        draw_ctx.pipe,
        result,
        "Pixel Shader reflection 缺失，无法导出 Sampler",
    )
    if reflection is None:
        return result

    for slot in sampler_slots:
        try:
            sampler_index, shader_sampler, descriptor = resolve_sampler_descriptor(
                ctx,
                draw_ctx,
                reflection,
                usage_by_slot[slot],
                sampler_slots,
            )
            add_result_item(
                result,
                make_sampler_metadata(slot, sampler_index, shader_sampler, descriptor),
            )
        except Exception as exception:
            message = "Sampler 导出失败 eid={} s{}: {}".format(
                draw_ctx.event_id,
                slot,
                exception,
            )
            warn(message)
            mark_result_failed(result, message, missing="s{}".format(slot))
    return result


# =============================================================================
# 6. 资源导出公共入口
# =============================================================================

def should_include_default_sampler(ctx):
    return ctx.profile.get("samplerMode", "separate") == "texture_default"


def should_export_separate_samplers(ctx):
    return ctx.profile.get("samplerMode", "separate") == "separate"


def export_texture_resources(ctx, draw_ctx, texture_inputs, sampler_uses):
    """导出 Texture2D PNG，并按平台 profile 处理 sampler。"""
    result = export_texture2d_items(
        ctx,
        draw_ctx,
        texture_inputs,
        include_sampler=should_include_default_sampler(ctx),
    )

    if not should_export_separate_samplers(ctx):
        return result

    return export_sampler_items(ctx, draw_ctx, sampler_uses, result)
