import hashlib
import json
import re
import os
import subprocess

import renderdoc as rd

from .rdc2ue_export_core import (
    HLSL_DECOMPILER_EXE,
    SPIRV_CROSS_EXE,
    add_result_item,
    make_export_result,
    mark_result_failed,
    result_data,
    result_ok,
    warn,
    write_binary_file,
)
from .rdc2ue_module_loader import load_sibling_module, reload_module_safely
from .rdc2ue_export_paths import (
    make_decompiled_hlsl_path,
    make_mobile_original_hlsl_path,
    make_shared_shader_dir,
    make_shader_bytecode_path,
    make_shader_spirv_path,
)

_CONVERTER = None

# =============================================================================
# Shader 导出
# =============================================================================


# -----------------------------------------------------------------------------
# 1. Shader blob extraction

def get_shader_blob(pipe, stage):
    """读取当前管线指定 stage 的 shader 原始字节。"""
    reflection = pipe.GetShaderReflection(stage)
    if reflection is None:
        raise RuntimeError("当前 draw 没有 shader reflection")

    raw = bytes(reflection.rawBytes)
    if not raw:
        raise RuntimeError("Shader 原始字节为空")

    return {
        "rawBytes": raw,
        "shaderHash": hashlib.sha256(raw).hexdigest(),
        "resourceId": pipe.GetShader(stage),
    }


def get_pixel_shader_blob(pipe):
    """获取 PC Pixel Shader DXBC 字节。"""
    reflection = pipe.GetShaderReflection(rd.ShaderStage.Pixel)
    if reflection is None:
        raise RuntimeError("当前 draw 没有 Pixel Shader reflection")
    if "DXBC" not in str(reflection.encoding).upper():
        raise RuntimeError("当前仅支持 DXBC Pixel Shader")

    raw = bytes(reflection.rawBytes)
    if not raw:
        raise RuntimeError("Pixel Shader 原始字节为空")

    return {
        "rawBytes": raw,
        "shaderHash": hashlib.sha256(raw).hexdigest(),
        "resourceId": pipe.GetShader(rd.ShaderStage.Pixel),
    }


def get_fragment_shader_spirv_blob(pipe):
    """获取 Vulkan Fragment Shader SPIR-V 字节。"""
    return get_shader_blob(pipe, rd.ShaderStage.Pixel)


# -----------------------------------------------------------------------------
# 2. Raw shader file writing

def write_pixel_shader_bytecode(shader_dir, raw_bytes):
    bytecode_path = make_shader_bytecode_path(shader_dir)
    write_binary_file(bytecode_path, raw_bytes)
    return bytecode_path


def write_fragment_shader_spirv(shader_dir, raw_bytes):
    spirv_path = make_shader_spirv_path(shader_dir)
    write_binary_file(spirv_path, raw_bytes)
    return spirv_path


# -----------------------------------------------------------------------------
# 3. Source generation: DXBC/SPIR-V -> HLSL

def run_spirv_cross(spirv_path, shader_dir):
    """调用插件目录下的 spirv-cross.exe 将 SPIR-V 转成 HLSL。"""
    if not os.path.isfile(SPIRV_CROSS_EXE):
        raise FileNotFoundError("未找到 spirv-cross.exe: {}".format(SPIRV_CROSS_EXE))
    hlsl_path = make_mobile_original_hlsl_path(shader_dir)
    if os.path.isfile(hlsl_path):
        os.remove(hlsl_path)

    completed = subprocess.run(
        [SPIRV_CROSS_EXE, spirv_path, "--hlsl", "--shader-model", "50", "--output", hlsl_path],
        cwd=shader_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if completed.returncode != 0:
        output = completed.stdout.decode(errors="replace").strip()
        raise RuntimeError("spirv-cross 返回码 {}: {}".format(completed.returncode, output or "无输出"))

    if not os.path.isfile(hlsl_path):
        raise RuntimeError("spirv-cross 未生成文件: {}".format(hlsl_path))

    return hlsl_path


def run_hlsl_decompiler(bytecode_path, shader_dir):
    """运行 HLSLDecompiler 反编译 Pixel Shader。"""
    if not os.path.isfile(HLSL_DECOMPILER_EXE):
        raise FileNotFoundError("未找到 HLSLDecompiler: {}".format(HLSL_DECOMPILER_EXE))

    generated_path = os.path.splitext(bytecode_path)[0] + ".hlsl"
    output_path = make_decompiled_hlsl_path(shader_dir)

    for path in {generated_path, output_path}:
        if os.path.isfile(path):
            os.remove(path)

    completed = subprocess.run(
        [HLSL_DECOMPILER_EXE, "-D", bytecode_path],
        cwd=os.path.dirname(HLSL_DECOMPILER_EXE),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    output_text = completed.stdout.decode(errors="replace").strip()
    if completed.returncode != 0:
        raise RuntimeError("HLSLDecompiler 返回码 {}: {}".format(completed.returncode, output_text or "无输出"))

    if not os.path.isfile(generated_path):
        raise RuntimeError("HLSLDecompiler 未生成文件: {}".format(generated_path))

    os.replace(generated_path, output_path)
    return output_path


# -----------------------------------------------------------------------------
# 4. Converter invocation

def reload_converter():
    """重新加载统一 converter 入口，并清除旧模块状态。"""
    global _CONVERTER
    converter = load_sibling_module(
        __file__,
        "rdc2ue_converter",
        caller_package=__package__,
        required_names=("convert_hlsl_file",),
    )
    _CONVERTER = reload_module_safely(converter)
    return _CONVERTER


def reload_hlsl_converter():
    """旧接口兼容。"""
    return reload_converter()


def get_converter_module():
    """获取统一 converter 入口。"""
    if _CONVERTER is None:
        return reload_converter()
    return _CONVERTER


def run_converter(input_hlsl_path, shader_dir, data_width, platform="pc"):
    """运行 Converter，并直接使用其返回的 compact layout。"""
    converter = get_converter_module()
    converter_output = converter.convert_hlsl_file(
        os.path.abspath(os.path.normpath(input_hlsl_path)),
        shader_dir,
        data_width,
        platform=platform,
    )

    return {
        "hlslPath": converter_output.get("hlslPath") or os.path.join(shader_dir, "ue_custom_shader.hlsl"),
        "layoutPath": converter_output.get("layoutPath") or os.path.join(shader_dir, "ue_custom_layout.json"),
        "layout": converter_output.get("layout") or {},
    }


# -----------------------------------------------------------------------------
# 5. Shader result building

def make_empty_shader_layout(ctx):
    """构造失败时也能被后续阶段安全读取的空 layout。"""
    return {
        "width": int(ctx.options.data_width),
        "platform": ctx.profile["platform"],
        "shaderFormat": ctx.profile["shaderFormat"],
        "materialMode": ctx.profile.get("materialMode", "pc_gbuffer"),
        "cb": [],
        "buffers": [],
        "textures": [],
        "samplers": [],
        "varyings": [],
        "systems": [],
        "fallbacks": [],
        "flags": {},
    }


def make_shader_data(ctx, blob=None, raw_path=None, source_path=None, converted=None):
    """统一 shader result 的 data 字段。"""
    converted = converted or {}
    blob = blob or {}
    return {
        "platform": ctx.profile["platform"],
        "shaderFormat": ctx.profile["shaderFormat"],
        "resourceId": str(blob.get("resourceId") or ""),
        "shaderHash": blob.get("shaderHash"),
        "rawPath": raw_path,
        "sourcePath": source_path,
        "hlslPath": converted.get("hlslPath"),
        "layoutPath": converted.get("layoutPath"),
        "layout": converted.get("layout") or make_empty_shader_layout(ctx),
    }


def make_failed_shader_result(ctx, message, missing):
    """失败 shader 也返回同一套字段，避免调用侧判断平台。"""
    return make_export_result(
        kind="shader",
        ok=False,
        warnings=[message],
        missing=[missing],
        data=make_shader_data(ctx),
    )



# -----------------------------------------------------------------------------
# 6. Mobile constant-varying fold patch

def _format_hlsl_scalar(value, scalar_type):
    """把 folded varying 常量写成 HLSL 字面量。"""
    scalar_type = str(scalar_type or "float").lower()
    if scalar_type == "uint":
        return "{}u".format(int(round(float(value))))
    if scalar_type == "int":
        return str(int(round(float(value))))
    if scalar_type == "bool":
        return "true" if bool(value) else "false"

    number = float(value)
    if abs(number) < 1.0e-12:
        return "0.0"
    text = "{:.9g}".format(number)
    if "e" not in text.lower() and "." not in text:
        text += ".0"
    return text


def _zero_hlsl_scalar(scalar_type):
    scalar_type = str(scalar_type or "float").lower()
    if scalar_type == "uint":
        return "0u"
    if scalar_type == "int":
        return "0"
    if scalar_type == "bool":
        return "false"
    return "0.0"


def _parse_hlsl_vector_type(type_name):
    match = re.fullmatch(r"(float|half|double|int|uint|bool)([1-4])?", str(type_name or "float4").strip())
    if not match:
        return "float", 4
    return match.group(1), int(match.group(2) or "1")


def _pin_component(input_name, packed_index, packed_count, scalar_type):
    value = input_name if packed_count == 1 else "{}.{}".format(input_name, "xyzw"[packed_index])
    scalar_type = str(scalar_type or "float").lower()
    if scalar_type == "uint":
        return "(uint)round({})".format(value)
    if scalar_type == "int":
        return "(int)round({})".format(value)
    if scalar_type == "bool":
        return "(round({}) != 0.0)".format(value)
    return value


def _constant_map_by_input(constant_varyings):
    result = {}
    for item in constant_varyings or []:
        channels = str(item.get("channels") or "")
        values = list(item.get("values") or [])
        result[str(item.get("input") or "")] = {
            "type": item.get("type", "float"),
            "channels": {
                "xyzw".index(channel): values[index]
                for index, channel in enumerate(channels)
                if channel in "xyzw" and index < len(values)
            },
        }
    return result


def _dynamic_channels_by_input(varyings):
    result = {}
    for item in varyings or []:
        channels = ["xyzw".index(channel) for channel in str(item.get("channels") or "") if channel in "xyzw"]
        result[str(item.get("input") or "")] = channels
    return result


def _build_folded_input_setup_line(indent, local_type, variable_name, input_name, dynamic_channels, constant_info):
    base_type, declared_count = _parse_hlsl_vector_type(local_type)
    constant_channels = dict((constant_info or {}).get("channels") or {})
    scalar_type = str((constant_info or {}).get("type") or base_type)

    values = []
    for source_component in range(declared_count):
        if source_component in constant_channels:
            values.append(_format_hlsl_scalar(constant_channels[source_component], scalar_type))
            continue

        if source_component in dynamic_channels:
            packed_index = dynamic_channels.index(source_component)
            values.append(_pin_component(input_name, packed_index, len(dynamic_channels), scalar_type))
            continue

        values.append(_zero_hlsl_scalar(scalar_type))

    expression = values[0] if declared_count == 1 else "{}({})".format(local_type, ", ".join(values))
    return "{}{} {} = {};".format(indent, local_type, variable_name, expression)


def patch_mobile_shader_varying_setup(hlsl, original_varyings, folded_varyings, constant_varyings):
    """按 mesh 常量折叠结果重写 mobile Custom HLSL 顶部 input setup 行。"""
    dynamic_by_input = _dynamic_channels_by_input(folded_varyings)
    constants_by_input = _constant_map_by_input(constant_varyings)
    result = hlsl

    for varying in original_varyings or []:
        input_name = str(varying.get("input") or "")
        if not input_name:
            continue
        if input_name not in constants_by_input and input_name not in dynamic_by_input:
            continue

        line_re = re.compile(
            r"(?m)^(?P<indent>\s*)(?P<type>(?:float|half|double|int|uint|bool)(?:[1-4])?)\s+"
            r"(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*[^;]*\b{}\b[^;]*;".format(re.escape(input_name))
        )
        match = line_re.search(result)
        if not match:
            continue

        new_line = _build_folded_input_setup_line(
            match.group("indent"),
            match.group("type"),
            match.group("var"),
            input_name,
            dynamic_by_input.get(input_name, []),
            constants_by_input.get(input_name, {}),
        )
        result = result[:match.start()] + new_line + result[match.end():]

    return result


def make_draw_shader_dir(ctx, event_id):
    """Mobile 常量折叠是 draw-specific，必须写到单 draw 目录，避免污染共享 shader。"""
    return os.path.join(ctx.paths["shaders"], "mobile_eid_{}".format(event_id))


# -----------------------------------------------------------------------------
# 函数说明：write_mobile_folded_shader_files
# 职责：把当前阶段结果写入磁盘或日志缓存，保证导出结果可以被后续 UE 导入端读取。
# 参数：ctx，draw_ctx，shader_result，mesh_result。
# 返回：主要通过副作用更新文件、日志、缓存或结果结构，返回值沿用原实现。
# 注意：这里只补充说明，不改变原有流程、导出文件结构或 UE 导入契约。
# -----------------------------------------------------------------------------
def write_mobile_folded_shader_files(ctx, draw_ctx, shader_result, mesh_result):
    """Mobile 专用：把恒定 varying 分量折叠进 draw-specific HLSL/Layout。"""
    if ctx.profile.get("platform") != "mobile":
        return shader_result
    if not result_ok(shader_result) or not result_ok(mesh_result):
        return shader_result

    shader_data = result_data(shader_result)
    mesh_data = result_data(mesh_result)
    fold = mesh_data.get("varyingFold") or {}
    if not fold or int(fold.get("foldedScalarCount") or 0) <= 0:
        return shader_result

    hlsl_path = shader_data.get("hlslPath")
    layout = dict(shader_data.get("layout") or {})
    if not hlsl_path or not os.path.isfile(hlsl_path):
        return shader_result

    with open(hlsl_path, "r", encoding="utf-8-sig") as file:
        hlsl = file.read()

    folded_hlsl = patch_mobile_shader_varying_setup(
        hlsl,
        layout.get("varyings") or [],
        fold.get("varyings") or [],
        fold.get("constantVaryings") or [],
    )

    flags = dict(layout.get("flags") or {})
    flags.update({
        "constantVaryingFold": True,
        "originalVaryingScalars": int(fold.get("originalScalarCount") or 0),
        "finalVaryingScalars": int(fold.get("finalScalarCount") or 0),
        "foldedVaryingScalars": int(fold.get("foldedScalarCount") or 0),
    })
    layout["varyings"] = list(fold.get("varyings") or [])
    layout["constantVaryings"] = list(fold.get("constantVaryings") or [])
    layout["flags"] = flags

    draw_shader_dir = make_draw_shader_dir(ctx, draw_ctx.event_id)
    os.makedirs(draw_shader_dir, exist_ok=True)
    folded_hlsl_path = os.path.join(draw_shader_dir, "ue_custom_shader.hlsl")
    folded_layout_path = os.path.join(draw_shader_dir, "ue_custom_layout.json")

    with open(folded_hlsl_path, "w", encoding="utf-8", newline="\n") as file:
        file.write(folded_hlsl.rstrip() + "\n")
    with open(folded_layout_path, "w", encoding="utf-8", newline="\n") as file:
        json.dump(layout, file, indent=2, ensure_ascii=False)
        file.write("\n")

    updated_data = dict(shader_data)
    updated_data.update({
        "hlslPath": folded_hlsl_path,
        "layoutPath": folded_layout_path,
        "layout": layout,
    })
    updated = dict(shader_result)
    updated["data"] = updated_data
    updated.setdefault("warnings", [])
    return updated


# -----------------------------------------------------------------------------
# 7. Platform shader export entries

# -----------------------------------------------------------------------------
# 函数说明：run_shader_backend
# 职责：调用外部工具或 pipeline 子步骤，并把返回结果纳入当前导出流程。
# 参数：ctx，draw_ctx，blob_getter，raw_writer，source_builder，failure_missing，failure_label。
# 返回：返回值沿用原实现；该注释只解释职责，不改变函数行为。
# 注意：这里只补充说明，不改变原有流程、导出文件结构或 UE 导入契约。
# -----------------------------------------------------------------------------
def run_shader_backend(ctx, draw_ctx, blob_getter, raw_writer, source_builder, failure_missing, failure_label):
    """PC/Mobile 共用的 shader 导出骨架。"""
    event_id = draw_ctx.event_id

    try:
        blob = blob_getter(draw_ctx.pipe)
    except Exception as exception:
        message = "Shader 提取失败 eid={}: {}".format(event_id, exception)
        warn(message)
        return make_failed_shader_result(ctx, message, failure_missing)

    shader_hash = blob["shaderHash"]
    if shader_hash in ctx.shader_cache:
        return ctx.shader_cache[shader_hash]

    raw_path = None
    source_path = None
    converted = None
    result = make_export_result(kind="shader", ok=False, data=make_shader_data(ctx, blob))
    shader_dir = make_shared_shader_dir(ctx.paths, blob["resourceId"])
    os.makedirs(shader_dir, exist_ok=True)

    try:
        raw_path = raw_writer(shader_dir, blob["rawBytes"])
        result["data"] = make_shader_data(ctx, blob=blob, raw_path=raw_path)

        source_path = source_builder(raw_path, shader_dir)
        result["data"] = make_shader_data(
            ctx,
            blob=blob,
            raw_path=raw_path,
            source_path=source_path,
        )

        converted = run_converter(
            source_path,
            shader_dir,
            ctx.options.data_width,
            ctx.profile["platform"],
        )
        result["ok"] = True
        result["data"] = make_shader_data(
            ctx,
            blob=blob,
            raw_path=raw_path,
            source_path=source_path,
            converted=converted,
        )
        add_result_item(result, dict(result["data"]))
    except Exception as exception:
        result["data"] = make_shader_data(
            ctx,
            blob=blob,
            raw_path=raw_path,
            source_path=source_path,
            converted=converted,
        )
        message = "{} eid={}: {}".format(failure_label, event_id, exception)
        warn(message)
        mark_result_failed(result, message, missing="shader_conversion")

    ctx.shader_cache[shader_hash] = result
    return result


# -----------------------------------------------------------------------------
# 函数说明：export_mobile_fragment_shader
# 职责：执行导出步骤，把 RenderDoc 当前 draw 的数据转换成 RDC2UE 的中间文件。
# 参数：ctx，draw_ctx。
# 返回：返回构建/解析后的对象、字典、路径或阶段结果；失败处理保持原逻辑。
# 注意：这里只补充说明，不改变原有流程、导出文件结构或 UE 导入契约。
# -----------------------------------------------------------------------------
def export_mobile_fragment_shader(ctx, draw_ctx):
    """Mobile：SPIR-V -> spirv-cross HLSL -> UE Custom HLSL/Layout。"""
    return run_shader_backend(
        ctx,
        draw_ctx,
        blob_getter=get_fragment_shader_spirv_blob,
        raw_writer=write_fragment_shader_spirv,
        source_builder=lambda raw_path, shader_dir: run_spirv_cross(raw_path, shader_dir),
        failure_missing="fragment_shader",
        failure_label="Mobile Shader 处理失败",
    )


# -----------------------------------------------------------------------------
# 函数说明：export_pc_pixel_shader
# 职责：执行导出步骤，把 RenderDoc 当前 draw 的数据转换成 RDC2UE 的中间文件。
# 参数：ctx，draw_ctx。
# 返回：返回构建/解析后的对象、字典、路径或阶段结果；失败处理保持原逻辑。
# 注意：这里只补充说明，不改变原有流程、导出文件结构或 UE 导入契约。
# -----------------------------------------------------------------------------
def export_pc_pixel_shader(ctx, draw_ctx):
    """PC：DXBC -> HLSLDecompiler HLSL -> UE Custom HLSL/Layout。"""
    return run_shader_backend(
        ctx,
        draw_ctx,
        blob_getter=get_pixel_shader_blob,
        raw_writer=write_pixel_shader_bytecode,
        source_builder=run_hlsl_decompiler,
        failure_missing="pixel_shader",
        failure_label="Shader 处理失败",
    )


# -----------------------------------------------------------------------------
# 函数说明：export_pixel_shader
# 职责：执行导出步骤，把 RenderDoc 当前 draw 的数据转换成 RDC2UE 的中间文件。
# 参数：ctx，draw_ctx。
# 返回：返回构建/解析后的对象、字典、路径或阶段结果；失败处理保持原逻辑。
# 注意：这里只补充说明，不改变原有流程、导出文件结构或 UE 导入契约。
# -----------------------------------------------------------------------------
def export_pixel_shader(ctx, draw_ctx):
    """按平台 profile 选择 shader 后端。"""
    if ctx.profile.get("shaderFormat") == "spirv":
        return export_mobile_fragment_shader(ctx, draw_ctx)
    return export_pc_pixel_shader(ctx, draw_ctx)
