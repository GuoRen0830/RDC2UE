import struct

import renderdoc as rd

from .rdc2ue_export_core import (
    is_null_resource_id,
    log,
    warn,
    error,
)
from .rdc2ue_settings import (
    DEFAULT_MANUAL_VIEW_PROJ,
    DEFAULT_VP_CB_FLOAT4_ROWS,
    DEFAULT_VP_MODE,
    DEFAULT_VP_ROW_OFFSET,
)

# 运行时填充：导出开始前由 resolve_view_proj 确定并经 set_view_proj 算出逆矩阵。
INV_VIEW_PROJ = None

# =============================================================================
# VP 矩阵与世界坐标重建：SV_POSITION -> clip -> world
# =============================================================================

def inverse_mat4(m):
    a = [[float(m[r][c]) for c in range(4)] for r in range(4)]
    inv = [[1.0 if r == c else 0.0 for c in range(4)] for r in range(4)]

    for col in range(4):
        pivot = col

        for row in range(col + 1, 4):
            if abs(a[row][col]) > abs(a[pivot][col]):
                pivot = row

        if pivot != col:
            a[col], a[pivot] = a[pivot], a[col]
            inv[col], inv[pivot] = inv[pivot], inv[col]

        pivot_value = a[col][col]

        for j in range(4):
            a[col][j] /= pivot_value
            inv[col][j] /= pivot_value

        for row in range(4):
            if row == col:
                continue

            factor = a[row][col]

            for j in range(4):
                a[row][j] -= factor * a[col][j]
                inv[row][j] -= factor * inv[col][j]

    return inv


def transpose_mat4(m):
    return [
        [m[0][0], m[1][0], m[2][0], m[3][0]],
        [m[0][1], m[1][1], m[2][1], m[3][1]],
        [m[0][2], m[1][2], m[2][2], m[3][2]],
        [m[0][3], m[1][3], m[2][3], m[3][3]],
    ]


def format_mat4(m):
    return "\n".join(
        "  [{: .6f}, {: .6f}, {: .6f}, {: .6f}]".format(*row)
        for row in m
    )


def set_view_proj(view_proj):
    """记录 VP 矩阵并算出反算世界坐标用的逆矩阵。"""
    global INV_VIEW_PROJ
    INV_VIEW_PROJ = inverse_mat4(transpose_mat4(view_proj))


def mul_mat4_vec4(m, v):
    x, y, z, w = v

    return (
        m[0][0] * x + m[0][1] * y + m[0][2] * z + m[0][3] * w,
        m[1][0] * x + m[1][1] * y + m[1][2] * z + m[1][3] * w,
        m[2][0] * x + m[2][1] * y + m[2][2] * z + m[2][3] * w,
        m[3][0] * x + m[3][1] * y + m[3][2] * z + m[3][3] * w,
    )


def clip_to_world_with_inv(inv_view_proj, clip_pos):
    """用传入的逆 VP 将 clip space 位置还原到世界空间。"""
    world_h = mul_mat4_vec4(inv_view_proj, clip_pos)

    if world_h[3] == 0.0:
        return world_h[:3]

    inv_w = 1.0 / world_h[3]
    return (world_h[0] * inv_w, world_h[1] * inv_w, world_h[2] * inv_w)


def constant_block_float4_rows(block):
    """估算一个 constant block 占用的 float4 行数（按字节大小 / 16）。"""
    return int(block.byteSize) // 16


def detect_view_proj_matrix(controller, draw, options=None):
    """从指定 draw 的 VS 中，按经验规则尝试取出 VP 矩阵。

    成功条件：
    1. 当前 draw 有 VS reflection；
    2. VS 中存在配置指定行数的 constant buffer；
    3. 该 constant buffer 当前已绑定；
    4. 能从配置指定 rowOffset 读取 4 行矩阵。
    """
    vp_rows = int(getattr(options, "vp_cb_float4_rows", DEFAULT_VP_CB_FLOAT4_ROWS))
    row_offset = int(getattr(options, "vp_row_offset", DEFAULT_VP_ROW_OFFSET))

    controller.SetFrameEvent(draw.eventId, True)

    pipe = controller.GetPipelineState()
    reflection = pipe.GetShaderReflection(rd.ShaderStage.Vertex)
    if reflection is None:
        raise RuntimeError("eid={} 没有 Vertex Shader reflection".format(draw.eventId))

    matched = [
        (index, block)
        for index, block in enumerate(reflection.constantBlocks)
        if constant_block_float4_rows(block) == vp_rows
    ]

    if len(matched) != 1:
        raise RuntimeError(
            "eid={} 的 VS 中含 {} 行 float4 的 cb 有 {} 个，无法唯一确定 VP".format(
                draw.eventId,
                vp_rows,
                len(matched)
            )
        )

    block_index, _ = matched[0]

    descriptor = pipe.GetConstantBlock(
        rd.ShaderStage.Vertex,
        block_index,
        0
    ).descriptor

    if is_null_resource_id(descriptor.resource):
        raise RuntimeError("eid={} 的 VP 所在 cb 未绑定".format(draw.eventId))

    byte_offset = int(descriptor.byteOffset) + row_offset * 16
    raw = bytes(controller.GetBufferData(
        descriptor.resource,
        byte_offset,
        64
    ))[:64]

    if len(raw) < 64:
        raise RuntimeError(
            "eid={} 的 VP 数据读取不足 64 字节，实际 {} 字节".format(
                draw.eventId,
                len(raw)
            )
        )

    rows = [
        list(struct.unpack_from("<4f", raw, row_index * 16))
        for row_index in range(4)
    ]

    return rows


def resolve_view_proj(controller, draws, options=None):
    """决定最终使用的 VP 矩阵：强制人工 / 范围内自动扫描 / 人工回退。

    自动识别逻辑：
    从导出范围第一个 draw 开始向后扫描；
    某个 draw 符合 VP 经验规则就立即使用；
    只有整个范围都没找到，才认为自动识别失败。
    """
    vp_mode = str(getattr(options, "vp_mode", DEFAULT_VP_MODE)).lower()
    manual_view_proj = getattr(options, "manual_view_proj", DEFAULT_MANUAL_VIEW_PROJ)
    vp_rows = int(getattr(options, "vp_cb_float4_rows", DEFAULT_VP_CB_FLOAT4_ROWS))

    if vp_mode == "manual":
        if manual_view_proj is not None:
            log("VP 矩阵：使用 settings 中的人工输入")
            return manual_view_proj

        error("viewProj.mode=manual，但 manual 为空")
        return None

    last_exception = None

    for draw in draws:
        try:
            view_proj = detect_view_proj_matrix(controller, draw, options)
            log("VP 矩阵：自动识别成功（eid={}）".format(draw.eventId))
            return view_proj
        except Exception as exception:
            last_exception = exception

    if draws:
        warn(
            "VP 矩阵自动识别失败：范围内 {} 个 draw 都没有找到符合条件的 {} 行 float4 cb。最后一次失败原因：{}".format(
                len(draws),
                vp_rows,
                last_exception
            )
        )
    else:
        warn("VP 矩阵自动识别失败：导出范围内没有 draw")

    if manual_view_proj is not None:
        log("VP 矩阵：自动识别失败，回退使用 settings.manual")
        return manual_view_proj

    return None
