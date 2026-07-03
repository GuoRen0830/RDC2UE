import os

from .rdc2ue_export_core import (
    DrawContext,
    ExportContext,
    flush_export_log_file,
    error,
    log,
    make_export_result,
    print_exception,
    reset_export_log_file,
    result_data,
    result_items,
    result_ok,
    warn,
)
from .rdc2ue_export_mesh import export_mesh
from .rdc2ue_export_resources import (
    export_buffer_resources,
    export_constant_buffers,
    export_texture_resources,
    find_gbuffer_resource_ids,
    replace_gbuffer_textures,
)
from .rdc2ue_export_scene import export_material, write_scene_json
from .rdc2ue_export_shader import (
    export_pixel_shader,
    write_mobile_folded_shader_files,
)
from .rdc2ue_export_vp import format_mat4, resolve_view_proj
from .rdc2ue_settings import load_export_options


# =============================================================================
# Drawcall 查找：只收集真正有几何数据的 Drawcall
# =============================================================================

def get_draw_actions(controller, start_eid, end_eid=None):
    """收集 [start_eid, end_eid] 内有 index 和 instance 的 drawcall。"""
    if end_eid is None:
        end_eid = start_eid

    result = []

    def visit(actions):
        for action in actions:
            if start_eid <= action.eventId <= end_eid:
                if action.numIndices > 0 and action.numInstances > 0:
                    result.append(action)
            visit(action.children)

    visit(controller.GetRootActions())
    result.sort(key=lambda item: item.eventId)
    return result

# =============================================================================
# 单 Draw 调度
# =============================================================================

def should_export_buffers(ctx):
    """是否导出 Buffer/StructuredBuffer，由平台 profile 决定。"""
    return bool(ctx.profile.get("exportBuffers"))


def export_buffers_for_draw(ctx, draw_ctx, layout):
    """按平台导出 buffer。"""
    if not should_export_buffers(ctx):
        return make_export_result(kind="buffer", ok=True)
    return export_buffer_resources(ctx, draw_ctx, layout.get("buffers", []))


def export_draw(ctx, draw):
    """统一单 draw 导出流程。"""
    draw_ctx = DrawContext(ctx, draw)
    layout = {}

    shader = export_pixel_shader(ctx, draw_ctx)
    if result_ok(shader):
        layout = result_data(shader).get("layout") or {}

    cb = export_constant_buffers(
        ctx,
        draw_ctx,
        layout.get("cb", []),
        layout.get("cbuffers", []) or layout.get("constantBuffers", []),
    )
    buffers = export_buffers_for_draw(ctx, draw_ctx, layout)
    textures = export_texture_resources(
        ctx,
        draw_ctx,
        layout.get("textures", []),
        layout.get("samplers", []),
    )

    # mesh 导出不因为 varying 数量超过 UE 当前承载容量而跳过；
    # 找不到的 varying 只记录 missing/warning，mesh 仍然写出。
    mesh = export_mesh(ctx, draw_ctx, layout.get("varyings", []))
    shader = write_mobile_folded_shader_files(ctx, draw_ctx, shader, mesh)
    material = export_material(
        ctx,
        draw_ctx,
        textures,
        shader,
        mesh,
        cb,
        buffers,
    )

    platform = ctx.profile["platform"]
    event_id = draw_ctx.event_id
    return make_export_result(
        kind="draw",
        ok=result_ok(mesh),
        data={
            "eventId": event_id,
            "platform": platform,
            "mesh": mesh,
            "shader": shader,
            "cb": cb,
            "buffers": buffers,
            "textures": textures,
            "material": material,
        },
        items=[{
            "type": "draw",
            "eventId": event_id,
            "platform": platform,
        }],
    )

# =============================================================================
# 导出统计：统一 PC/Mobile 汇总字段
# =============================================================================


def build_export_stats(ctx):
    """统计导出结果。"""
    texture_count = 0
    mesh_count = 0

    for result in ctx.results:
        data = result_data(result)

        if result_ok(data.get("mesh")):
            mesh_count += 1

        for item in result_items(data.get("textures")):
            if item.get("type") == "texture":
                texture_count += 1

    return {
        "meshCount": mesh_count,
        "materialCount": ctx.material_count(),
        "textureCount": texture_count,
        "uniqueShaderCount": sum(1 for item in ctx.shader_cache.values() if result_ok(item)),
        "meshOnlyCount": ctx.mesh_only_count(),
        "failedCount": len(ctx.failed),
    }


def maybe_reload_converter(ctx):
    """按平台配置决定是否热重载 converter。"""
    if not (ctx.profile.get("reloadConverter") or ctx.profile.get("reloadHlslConverter")):
        return

    from . import rdc2ue_export_shader as shader_module
    reload_func = getattr(shader_module, "reload_converter", None)
    if reload_func is None:
        reload_func = getattr(shader_module, "reload_hlsl_converter", None)
    if reload_func is not None:
        reload_func()


def collect_gbuffer_ids_if_needed(ctx, controller, start_eid):
    """PC GBuffer 中性化只在配置允许且用户启用时执行。"""
    if ctx.profile.get("allowGBufferNeutralize") and ctx.options.neutralize_gbuffer:
        ctx.gbuffer_ids = find_gbuffer_resource_ids(controller, start_eid)
    else:
        ctx.gbuffer_ids = []


def resolve_view_proj_if_needed(ctx, controller, draws):
    """平台需要 VP 时解析一次；失败时返回 False 让上层中止。"""
    if not ctx.profile.get("needsViewProj"):
        return True

    view_proj = resolve_view_proj(controller, draws, ctx.options)
    if view_proj is None:
        error("VP 矩阵自动识别失败且无人工输入，已停止导出")
        return False

    ctx.apply_view_proj(view_proj)
    log("使用的 VP 矩阵：\n{}".format(format_mat4(view_proj)))
    return True


def export_all_draws(ctx, draws):
    """逐 draw 导出；单个 draw 失败不影响后续 draw。"""
    for draw in draws:
        try:
            result = export_draw(ctx, draw)
            ctx.add_result(result)
            log("Exported eid {}".format(draw.eventId))
        except Exception as exception:
            ctx.add_failure(draw.eventId)
            warn("导出失败 eid={}, 原因：{}".format(draw.eventId, exception))


def neutralize_gbuffer_if_needed(ctx):
    """导出完成后统一覆盖已识别到的 GBuffer 纹理。"""
    if ctx.profile.get("allowGBufferNeutralize") and ctx.options.neutralize_gbuffer:
        replace_gbuffer_textures(
            ctx.paths,
            ctx.gbuffer_ids,
            ctx.options.gbuffer_neutral_rgba,
        )


def log_export_finished(stats):
    """输出统一完成日志。"""
    log("导出完成：mesh={} material={} texture={} uniqueshader={}  meshOnly={} failed={}".format(
        stats["meshCount"],
        stats["materialCount"],
        stats["textureCount"],
        stats["uniqueShaderCount"],
        stats["meshOnlyCount"],
        stats["failedCount"],
    ))


def export_draw_range(controller, start_eid, end_eid, output_dir, options=None):
    """导出一个 eventId 范围。"""
    ctx = ExportContext(controller, start_eid, end_eid, output_dir, options)
    ctx.reset_output_dir()
    reset_export_log_file(ctx.paths.get("export_log"))

    maybe_reload_converter(ctx)
    collect_gbuffer_ids_if_needed(ctx, controller, start_eid)

    draws = get_draw_actions(controller, start_eid, end_eid)
    log("导出范围: {}-{}，共 {} 个 drawcall".format(start_eid, end_eid, len(draws)))

    if not resolve_view_proj_if_needed(ctx, controller, draws):
        flush_export_log_file()
        return {
            "aborted": True,
            "reason": "view_proj_unresolved",
            "outputDir": ctx.paths["range"],
            "logPath": ctx.paths.get("export_log"),
        }

    export_all_draws(ctx, draws)
    write_scene_json(ctx.paths["scene"], ctx.results, ctx.profile["platform"])
    neutralize_gbuffer_if_needed(ctx)

    stats = build_export_stats(ctx)
    log_export_finished(stats)
    flush_export_log_file()

    return {
        "outputDir": ctx.paths["range"],
        "scenePath": ctx.paths["scene"],
        "logPath": ctx.paths.get("export_log"),
        "uniqueShaderCount": stats["uniqueShaderCount"],
        "textureCount": stats["textureCount"],
        "meshCount": stats["meshCount"],
        "materialCount": stats["materialCount"],
        "meshOnlyCount": stats["meshOnlyCount"],
        "failedCount": stats["failedCount"],
        "failed": ctx.failed,
    }

# =============================================================================
# 插件入口：RenderDoc UI 调用 export_from_plugin
# =============================================================================

def export_from_plugin(ctx, start_eid=None, end_eid=None, output_dir=None, options=None):
    """RenderDoc 插件入口。"""
    if options is None:
        options = load_export_options()

    options = options.copy_with_overrides(
        start_event_id=start_eid,
        end_event_id=end_eid,
        output_dir=output_dir,
    )

    os.makedirs(options.output_dir, exist_ok=True)

    result_holder = {"result": None}

    def replay_task(controller):
        result_holder["result"] = export_draw_range(
            controller,
            options.start_event_id,
            options.end_event_id,
            options.output_dir,
            options,
        )

    try:
        ctx.Replay().BlockInvoke(replay_task)
    except Exception:
        print_exception("导出失败")
        flush_export_log_file()

    return result_holder["result"]
