import json
import os

from .rdc2ue_export_core import EXTENSION_DIR

# =============================================================================
# RDC2UE 设置
# =============================================================================

SETTINGS_FILENAME = "rdc2ue_settings.json"
DEFAULT_SETTINGS_PATH = os.path.join(EXTENSION_DIR, SETTINGS_FILENAME)

# 默认值
DEFAULT_START_EVENT_ID = 5641
DEFAULT_END_EVENT_ID = 6117
DEFAULT_OUTPUT_DIR = os.path.join(EXTENSION_DIR, "ExportResults")
DEFAULT_DATA_WIDTH = 8192
DEFAULT_FLIP_WINDING = False
DEFAULT_NEUTRALIZE_GBUFFER = True
DEFAULT_GBUFFER_NEUTRAL_RGBA = [
    (0, 0, 0, 255),
    (128, 128, 128, 255),
    (0, 0, 0, 255),
]

DEFAULT_PLATFORM = "pc"

DEFAULT_VP_MODE = "auto"
DEFAULT_VP_CB_FLOAT4_ROWS = 122
DEFAULT_VP_ROW_OFFSET = 8
DEFAULT_MANUAL_VIEW_PROJ = None


def _normalize_output_dir(output_dir):
    """配置里允许写绝对路径，也允许写相对 extension 目录的路径。"""
    if not output_dir:
        output_dir = DEFAULT_OUTPUT_DIR

    output_dir = os.fspath(output_dir)
    if not os.path.isabs(output_dir):
        output_dir = os.path.join(EXTENSION_DIR, output_dir)

    return os.path.abspath(os.path.normpath(output_dir))


def _normalize_platform(value):
    """平台只允许 pc/mobile。"""
    platform = str(value or DEFAULT_PLATFORM).strip().lower()
    if platform not in ("pc", "mobile"):
        raise ValueError("platform 只能是 pc 或 mobile")
    return platform


def _normalize_matrix(value):
    """把 JSON 中的手动 VP 转成 4x4 float 矩阵；无效则返回 None。"""
    if value is None:
        return None

    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("viewProj.manual 必须是 4x4 数组，或 null")

    matrix = []
    for row in value:
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            raise ValueError("viewProj.manual 必须是 4x4 数组，或 null")
        matrix.append([float(item) for item in row])
    return matrix


def _normalize_rgba_list(value):
    """GBuffer 中性色：配置允许 list[list[int]]，内部统一成 tuple。"""
    if value is None:
        value = DEFAULT_GBUFFER_NEUTRAL_RGBA

    result = []
    for rgba in value:
        if not isinstance(rgba, (list, tuple)) or len(rgba) != 4:
            raise ValueError("gbufferNeutralRGBA 必须是 3 个 RGBA 数组")
        result.append(tuple(max(0, min(255, int(channel))) for channel in rgba))

    if len(result) != 3:
        raise ValueError("gbufferNeutralRGBA 必须包含 3 个 RGBA 值")

    return result


class ExportOptions:
    """一次导出的配置对象。UI 只负责读写它，exporter 只读取它。"""

    def __init__(
        self,
        start_event_id=DEFAULT_START_EVENT_ID,
        end_event_id=DEFAULT_END_EVENT_ID,
        output_dir=DEFAULT_OUTPUT_DIR,
        data_width=DEFAULT_DATA_WIDTH,
        flip_winding=DEFAULT_FLIP_WINDING,
        neutralize_gbuffer=DEFAULT_NEUTRALIZE_GBUFFER,
        gbuffer_neutral_rgba=None,
        platform=DEFAULT_PLATFORM,
        vp_mode=DEFAULT_VP_MODE,
        vp_cb_float4_rows=DEFAULT_VP_CB_FLOAT4_ROWS,
        vp_row_offset=DEFAULT_VP_ROW_OFFSET,
        manual_view_proj=DEFAULT_MANUAL_VIEW_PROJ,
    ):
        self.start_event_id = int(start_event_id)
        self.end_event_id = int(end_event_id)
        self.output_dir = _normalize_output_dir(output_dir)
        self.data_width = int(data_width)
        self.flip_winding = bool(flip_winding)
        self.neutralize_gbuffer = bool(neutralize_gbuffer)
        self.gbuffer_neutral_rgba = _normalize_rgba_list(gbuffer_neutral_rgba)

        self.platform = _normalize_platform(platform)

        self.vp_mode = str(vp_mode or DEFAULT_VP_MODE).strip().lower()
        if self.vp_mode not in ("auto", "manual"):
            raise ValueError("viewProj.mode 只能是 auto 或 manual")
        if self.platform == "mobile":
            self.vp_mode = "manual"

        self.vp_cb_float4_rows = int(vp_cb_float4_rows)
        self.vp_row_offset = int(vp_row_offset)
        self.manual_view_proj = _normalize_matrix(manual_view_proj)

        if self.data_width <= 0:
            raise ValueError("dataWidth 必须大于 0")


    @classmethod
    def from_dict(cls, payload):
        payload = payload or {}
        view_proj = payload.get("viewProj") or {}

        return cls(
            start_event_id=payload.get("startEventId", DEFAULT_START_EVENT_ID),
            end_event_id=payload.get("endEventId", DEFAULT_END_EVENT_ID),
            output_dir=payload.get("outputDir", DEFAULT_OUTPUT_DIR),
            data_width=payload.get("dataWidth", DEFAULT_DATA_WIDTH),
            flip_winding=payload.get("flipWinding", DEFAULT_FLIP_WINDING),
            neutralize_gbuffer=payload.get("neutralizeGBuffer", DEFAULT_NEUTRALIZE_GBUFFER),
            gbuffer_neutral_rgba=payload.get("gbufferNeutralRGBA", DEFAULT_GBUFFER_NEUTRAL_RGBA),
            platform=payload.get("platform", DEFAULT_PLATFORM),
            vp_mode=view_proj.get("mode", DEFAULT_VP_MODE),
            vp_cb_float4_rows=view_proj.get("cbFloat4Rows", DEFAULT_VP_CB_FLOAT4_ROWS),
            vp_row_offset=view_proj.get("rowOffset", DEFAULT_VP_ROW_OFFSET),
            manual_view_proj=view_proj.get("manual", DEFAULT_MANUAL_VIEW_PROJ),
        )


    def to_dict(self):
        return {
            "startEventId": self.start_event_id,
            "endEventId": self.end_event_id,
            "outputDir": self.output_dir,
            "dataWidth": self.data_width,
            "flipWinding": self.flip_winding,
            "neutralizeGBuffer": self.neutralize_gbuffer,
            "gbufferNeutralRGBA": [list(rgba) for rgba in self.gbuffer_neutral_rgba],
            "platform": self.platform,
            "viewProj": {
                "mode": self.vp_mode,
                "cbFloat4Rows": self.vp_cb_float4_rows,
                "rowOffset": self.vp_row_offset,
                "manual": self.manual_view_proj,
            },
        }


    def copy_with_overrides(self, start_event_id=None, end_event_id=None, output_dir=None):
        """保留脚本直接调用时的临时覆盖能力。"""
        payload = self.to_dict()
        if start_event_id is not None:
            payload["startEventId"] = int(start_event_id)
        if end_event_id is not None:
            payload["endEventId"] = int(end_event_id)
        if output_dir is not None:
            payload["outputDir"] = output_dir
        return ExportOptions.from_dict(payload)


def default_settings_payload():
    return ExportOptions().to_dict()


def load_settings(settings_path=None):
    """读取 settings JSON；不存在时自动写入默认配置。"""
    path = os.path.abspath(os.path.normpath(settings_path or DEFAULT_SETTINGS_PATH))

    if not os.path.isfile(path):
        payload = default_settings_payload()
        save_settings(payload, path)
        return payload

    with open(path, "r", encoding="utf-8-sig") as file:
        return json.load(file)


def save_settings(payload, settings_path=None):
    path = os.path.abspath(os.path.normpath(settings_path or DEFAULT_SETTINGS_PATH))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        json.dump(payload, file, indent=2, ensure_ascii=False)
        file.write("\n")
    return path


def load_export_options(settings_path=None):
    return ExportOptions.from_dict(load_settings(settings_path))


def save_export_options(options, settings_path=None):
    return save_settings(options.to_dict(), settings_path)
