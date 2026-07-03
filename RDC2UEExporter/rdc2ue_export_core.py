import os
import re
import shutil
import traceback

import renderdoc as rd

# =============================================================================
# 基础路径与固定语义
# =============================================================================

EXTENSION_DIR = os.path.dirname(os.path.abspath(__file__))
HLSL_DECOMPILER_EXE = os.path.join(EXTENSION_DIR, "cmd_Decompiler.exe")
SPIRV_CROSS_EXE = os.path.join(EXTENSION_DIR, "spirv-cross.exe")

# 针对三角洲 PC 端的 VSOUT 固定语义
MESH_SEMANTICS = {
    "position": "SV_POSITION",
    "tangent": "TEXCOORD10",
    "normal": "TEXCOORD11",
    "uv0": "TEXCOORD0",
}

# =============================================================================
# 日志工具
# =============================================================================

_EXPORT_LOG_LINES = []
_EXPORT_LOG_PATH = None

_ALLOWED_EXPORT_LOG_PREFIXES = (
    "[RDC2UE] 导出范围:",
    "[RDC2UE] 使用的 VP 矩阵：",
    "[RDC2UE][error] VP 矩阵自动识别失败且无人工输入，已停止导出",
    "[RDC2UE] Exported eid",
    "[RDC2UE][warn] 导出失败 eid=",
    "[RDC2UE] 导出完成：",
    "[RDC2UE][warn] 未识别到 3RT + Depth，跳过 GBuffer 中性化替换",
    "[RDC2UE] 已中性化替换 GBuffer",
)


def reset_export_log_file(path=None):
    global _EXPORT_LOG_LINES, _EXPORT_LOG_PATH
    _EXPORT_LOG_LINES = []
    _EXPORT_LOG_PATH = path


def flush_export_log_file():
    """把导出的白名单日志写到导出根目录。"""
    if not _EXPORT_LOG_PATH:
        return
    os.makedirs(os.path.dirname(_EXPORT_LOG_PATH), exist_ok=True)
    with open(_EXPORT_LOG_PATH, "w", encoding="utf-8") as file:
        file.write("\n".join(_EXPORT_LOG_LINES))
        if _EXPORT_LOG_LINES:
            file.write("\n")


def _format_log_line(prefix, message):
    text = str(message)
    if text.startswith("[RDC2UE]"):
        return text
    return "{} {}".format(prefix, text)


def _is_allowed_export_log(line):
    return any(line.startswith(prefix) for prefix in _ALLOWED_EXPORT_LOG_PREFIXES)


def _emit_export_log(prefix, message):
    line = _format_log_line(prefix, message)
    if not _is_allowed_export_log(line):
        return
    print(line)
    _EXPORT_LOG_LINES.append(line)


def log(message):
    _emit_export_log("[RDC2UE]", message)


def warn(message):
    _emit_export_log("[RDC2UE][warn]", message)


def error(message):
    _emit_export_log("[RDC2UE][error]", message)


def print_exception(prefix="Exception"):
    error(prefix)

# =============================================================================
# 统一结果结构
# =============================================================================

def make_export_result(kind="", ok=True, items=None, warnings=None, missing=None, data=None):
    """创建统一阶段结果。

    约定字段：
    - kind：阶段类型，例如 shader / cb / texture / mesh / material / draw；
    - ok：该阶段是否完整成功；
    - items：该阶段产出的对象列表，适合遍历和统计；
    - warnings：阶段内部的非致命问题；
    - missing：缺失的资源、输入或文件；
    - data：阶段的结构化详情，适合主流程和 scene/material 写入读取。

    """
    result = {
        "ok": bool(ok),
        "items": list(items or []),
        "warnings": list(warnings or []),
        "missing": list(missing or []),
        "data": dict(data or {}),
    }
    if kind:
        result["kind"] = kind
    return result


def result_ok(result):
    return bool(result and result.get("ok", False))


def result_data(result):
    return result.get("data", {}) if result else {}


def result_items(result):
    return result.get("items", []) if result else []


def add_result_item(result, item):
    result.setdefault("items", []).append(item)
    return item


def add_result_warning(result, message):
    if message:
        result.setdefault("warnings", []).append(str(message))


def add_result_missing(result, value):
    if value:
        result.setdefault("missing", []).append(value)


def mark_result_failed(result, message=None, missing=None):
    result["ok"] = False
    if message:
        add_result_warning(result, message)
    if missing:
        add_result_missing(result, missing)
    return result

# =============================================================================
# 通用 RenderDoc / 文件工具
# =============================================================================

def is_null_resource_id(resource_id):
    """RenderDoc ResourceId 的空值在不同绑定中可能有不同字符串表现。"""
    return str(resource_id) in ("", "0", "ResourceId::0", "ResourceId()")


def write_binary_file(path, data):
    """写二进制文件，并自动创建父目录。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as file:
        file.write(data)

# =============================================================================
# 导出上下文
# =============================================================================

class ExportContext:
    """一次范围导出的共享上下文。"""

    def __init__(self, controller, start_eid, end_eid, output_dir, options=None):
        from .rdc2ue_export_paths import create_export_paths
        from .rdc2ue_platform import get_platform_profile

        self.controller = controller
        self.start_eid = int(start_eid)
        self.end_eid = int(end_eid)
        self.output_dir = os.path.abspath(os.path.normpath(output_dir))

        if options is None:
            from .rdc2ue_settings import ExportOptions
            options = ExportOptions(
                start_event_id=self.start_eid,
                end_event_id=self.end_eid,
                output_dir=self.output_dir,
            )
        self.options = options
        self.profile = get_platform_profile(self.options.platform)

        self.paths = create_export_paths(
            self.output_dir,
            self.start_eid,
            self.end_eid,
            self.profile["platform"],
        )

        # 内容去重缓存。shader_cache 按 PS bytecode hash 去重；cb_cache 按 CB 原始字节 hash 去重。
        self.shader_cache = {}
        self.cb_cache = {}

        # GBuffer ID 在导出前识别，导出完成后统一中性化覆盖。
        self.gbuffer_ids = []

        # VP 矩阵只在范围开始时解析一次；mesh 反推世界坐标时复用。
        self.view_proj = None
        self.inv_view_proj = None

        self.results = []
        self.failed = []

    def reset_output_dir(self):
        """清空并重建本次 range_x_y 输出目录。"""
        from .rdc2ue_export_paths import ensure_export_dirs

        if os.path.isdir(self.paths["range"]):
            shutil.rmtree(self.paths["range"])
        ensure_export_dirs(self.paths)

    def apply_view_proj(self, view_proj):
        """记录 VP，并同步更新 VP 模块中的逆矩阵缓存。"""
        from . import rdc2ue_export_vp as vp

        self.view_proj = view_proj
        vp.set_view_proj(view_proj)
        self.inv_view_proj = vp.INV_VIEW_PROJ

    def add_result(self, result):
        self.results.append(result)

    def add_failure(self, event_id):
        self.failed.append(event_id)

    def material_count(self):
        count = 0
        for result in self.results:
            material = result_data(result).get("material")
            if result_ok(material):
                count += 1
        return count

    def mesh_only_count(self):
        return len(self.results) - self.material_count()


# =============================================================================
# DepthFunc == Equal masked 判断工具
# =============================================================================

def _get_member(obj, names):
    """按多个候选名读取 RenderDoc 不同 API 的状态字段。"""
    for name in names:
        if obj is not None and hasattr(obj, name):
            try:
                return getattr(obj, name)
            except Exception:
                pass
    return None


def _compare_is_equal(value):
    """RenderDoc 各后端的 compare enum 名称不同，严格判断 Equal。"""
    try:
        if value == rd.CompareFunction.Equal:
            return True
    except Exception:
        pass

    text = str(value or "").strip().lower()
    if not text:
        return False

    letters_only = re.sub(r"[^a-z]", "", text)
    if not letters_only:
        return False

    for wrong in (
        "notequal",
        "lessequal",
        "lessorequal",
        "greaterequal",
        "greaterorequal",
    ):
        if wrong in letters_only:
            return False

    tokens = [item for item in re.split(r"[^a-z]+", text) if item]
    if tokens and tokens[-1] == "equal":
        return True

    return (
        letters_only.endswith("comparisonfuncequal")
        or letters_only.endswith("compareopequal")
    )


def _bool_state(value, default=False):
    if value is None:
        return default
    try:
        return bool(value)
    except Exception:
        return default


def _depth_state_is_masked(depth_state):
    """根据深度状态判定 masked 材质：Depth Test 开启且 Func 为 Equal。"""
    if depth_state is None:
        return False

    depth_enable = _get_member(depth_state, [
        "depthEnable",
        "depthTestEnable",
        "depthTest",
        "enable",
    ])
    depth_func = _get_member(depth_state, [
        "depthFunction",
        "depthCompareOp",
        "compareOp",
        "func",
        "function",
    ])

    return _bool_state(depth_enable, True) and _compare_is_equal(depth_func)


def is_masked_by_depth_state(pipe_state):
    """兼容 D3D12/Vulkan/通用 PipeState 的 Depth Equal 判断。"""
    candidates = []

    output_merger = _get_member(pipe_state, ["outputMerger", "om"])
    candidates.append(_get_member(output_merger, ["depthStencilState", "depthStencil"]))

    graphics = _get_member(pipe_state, ["graphics"])
    candidates.append(_get_member(graphics, ["depthStencil", "depthStencilState"]))

    pipeline = _get_member(graphics, ["pipeline"])
    candidates.append(_get_member(pipeline, ["depthStencil", "depthStencilState"]))

    candidates.append(_get_member(pipe_state, ["depthStencil", "depthStencilState", "depthState"]))

    try:
        get_depth_state = getattr(pipe_state, "GetDepthState", None)
        if get_depth_state is not None:
            candidates.append(get_depth_state())
    except Exception:
        pass

    return any(_depth_state_is_masked(item) for item in candidates if item is not None)


class DrawContext:
    """单个 draw 的运行时状态。"""

    def __init__(self, export_context, draw):
        self.export_context = export_context
        self.controller = export_context.controller
        self.draw = draw
        self.event_id = draw.eventId

        self.controller.SetFrameEvent(self.event_id, True)
        self.pipe = self.controller.GetPipelineState()

        self.d3d12_pipe = None
        self.is_depth_equal = False
        self.is_masked = False  # 兼容旧字段；这里仅表示 DepthFunc 精确 Equal。
        if export_context.profile.get("useDepthMasked"):
            # 先尝试通用 PipeState；失败再按后端状态对象兜底。
            try:
                self.is_depth_equal = is_masked_by_depth_state(self.pipe)
            except Exception:
                self.is_depth_equal = False

            if not self.is_depth_equal:
                for getter_name in ("GetD3D12PipelineState", "GetVulkanPipelineState"):
                    try:
                        getter = getattr(self.controller, getter_name, None)
                        if getter is None:
                            continue
                        api_pipe = getter()
                        if getter_name == "GetD3D12PipelineState":
                            self.d3d12_pipe = api_pipe
                        if is_masked_by_depth_state(api_pipe):
                            self.is_depth_equal = True
                            break
                    except Exception:
                        pass

            self.is_masked = self.is_depth_equal
