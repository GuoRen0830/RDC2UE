# RenderDoc -> UE 导出参数窗口

import re
import traceback

from .rdc2ue_export_core import error
from .rdc2ue_exporter import export_from_plugin
from .rdc2ue_settings import ExportOptions, load_export_options, save_export_options


def _matrix_to_text(matrix):
    """把 4x4 VP 矩阵转成便于复制/修改的四行文本。"""
    if not matrix:
        return ""

    lines = []
    for row in matrix:
        lines.append(" ".join("{:.9g}".format(float(value)) for value in row))
    return "\n".join(lines)


def _parse_matrix_text(text):
    """从文本中解析 16 个浮点数，允许带括号、逗号、换行。"""
    text = str(text or "").strip()
    if not text:
        raise ValueError("Manual VP 为空")

    number_re = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
    values = [float(item) for item in re.findall(number_re, text)]

    if len(values) != 16:
        raise ValueError("Manual VP 需要正好 16 个数字，当前解析到 {} 个".format(len(values)))

    return [values[i * 4:(i + 1) * 4] for i in range(4)]


def _make_label(mqt, text):
    label = mqt.CreateLabel()
    mqt.SetWidgetText(label, str(text))
    return label


def _make_textbox(mqt, text="", single_line=True, changed=None):
    textbox = mqt.CreateTextBox(bool(single_line), changed or (lambda *args: None))
    mqt.SetWidgetText(textbox, str(text or ""))
    return textbox


def _make_button(mqt, text, callback):
    button = mqt.CreateButton(callback)
    mqt.SetWidgetText(button, str(text))
    return button


def _make_checkbox(mqt, text, checked=False, changed=None):
    checkbox = mqt.CreateCheckbox(changed or (lambda *args: None))
    mqt.SetWidgetText(checkbox, str(text))
    mqt.SetWidgetChecked(checkbox, bool(checked))
    return checkbox


def _create_toplevel(mqt, title):
    """兼容不同 RenderDoc 版本的 CreateToplevelWidget 参数数量。"""
    try:
        return mqt.CreateToplevelWidget(title, lambda *args: None)
    except TypeError:
        return mqt.CreateToplevelWidget(title)


def _message_dialog(pyrenderdoc, title, message):
    """使用 RenderDoc 扩展管理器弹出消息；失败时退回日志。"""
    try:
        pyrenderdoc.Extensions().MessageDialog(str(message), str(title))
    except Exception:
        error("{}\n{}".format(title, message))


class Rdc2UEExportDialog(object):
    """基于 RenderDoc MiniQtHelper 的导出窗口。"""

    def __init__(self, pyrenderdoc, options):
        self.pyrenderdoc = pyrenderdoc
        self.options = options
        self.result_options = None

        self.manager = pyrenderdoc.Extensions()
        self.mqt = self.manager.GetMiniQtHelper()

        self.window = None
        self.start_edit = None
        self.end_edit = None
        self.output_edit = None
        self.pc_checkbox = None
        self.mobile_checkbox = None
        self._platform_updating = False
        self.manual_checkbox = None
        self.manual_text = None
        self.manual_hint = None

        self._build_ui()
        self._load_options(options)

    def _build_ui(self):
        mqt = self.mqt

        self.window = _create_toplevel(mqt, "RDC2UE Exporter")
        root = mqt.CreateVerticalContainer()

        def add_text_row(label_text, textbox):
            row = mqt.CreateHorizontalContainer()
            mqt.AddWidget(row, _make_label(mqt, label_text))
            mqt.AddWidget(row, textbox)
            mqt.AddWidget(root, row)

        self.start_edit = _make_textbox(mqt, "", True)
        add_text_row("Start EventId", self.start_edit)

        self.end_edit = _make_textbox(mqt, "", True)
        add_text_row("End EventId", self.end_edit)

        self.output_edit = _make_textbox(mqt, "", True)
        add_text_row("Output Directory", self.output_edit)

        platform_row = mqt.CreateHorizontalContainer()
        self.pc_checkbox = _make_checkbox(mqt, "PC", True, self._on_pc_platform_changed)
        self.mobile_checkbox = _make_checkbox(mqt, "Mobile", False, self._on_mobile_platform_changed)
        mqt.AddWidget(platform_row, _make_label(mqt, "Platform"))
        mqt.AddWidget(platform_row, self.pc_checkbox)
        mqt.AddWidget(platform_row, self.mobile_checkbox)
        mqt.AddWidget(root, platform_row)

        self.manual_checkbox = _make_checkbox(
            mqt,
            "Manual ViewProj Matrix",
            False,
            self._on_manual_changed,
        )
        mqt.AddWidget(root, self.manual_checkbox)

        self.manual_hint = None
        self.manual_text = _make_textbox(
            mqt,
            "m00 m01 m02 m03\n"
            "m10 m11 m12 m13\n"
            "m20 m21 m22 m23\n"
            "m30 m31 m32 m33",
            False,
        )
        mqt.AddWidget(root, self.manual_text)

        buttons = mqt.CreateHorizontalContainer()
        mqt.AddWidget(buttons, _make_button(mqt, "Export", self._accept_export))
        mqt.AddWidget(buttons, _make_button(mqt, "Cancel", self._cancel))
        mqt.AddWidget(root, buttons)

        mqt.AddWidget(self.window, root)

    def _load_options(self, options):
        mqt = self.mqt
        mqt.SetWidgetText(self.start_edit, str(options.start_event_id))
        mqt.SetWidgetText(self.end_edit, str(options.end_event_id))
        mqt.SetWidgetText(self.output_edit, str(options.output_dir))
        self._set_platform(options.platform)
        mqt.SetWidgetChecked(self.manual_checkbox, options.vp_mode == "manual" or options.platform == "mobile")
        mqt.SetWidgetText(self.manual_text, _matrix_to_text(options.manual_view_proj))
        self._update_platform_enabled()

    def _set_platform(self, platform):
        self._platform_updating = True
        self.mqt.SetWidgetChecked(self.pc_checkbox, platform == "pc")
        self.mqt.SetWidgetChecked(self.mobile_checkbox, platform == "mobile")
        self._platform_updating = False

    def _on_pc_platform_changed(self, *args):
        if self._platform_updating:
            return
        if self.mqt.IsWidgetChecked(self.pc_checkbox):
            self._set_platform("pc")
        elif not self.mqt.IsWidgetChecked(self.mobile_checkbox):
            self._set_platform("pc")
        self._update_platform_enabled()

    def _on_mobile_platform_changed(self, *args):
        if self._platform_updating:
            return
        if self.mqt.IsWidgetChecked(self.mobile_checkbox):
            self._set_platform("mobile")
        elif not self.mqt.IsWidgetChecked(self.pc_checkbox):
            self._set_platform("mobile")
        self._update_platform_enabled()

    def _is_mobile_platform(self):
        return bool(self.mqt.IsWidgetChecked(self.mobile_checkbox))

    def _update_platform_enabled(self):
        # Mobile 需要用 SV_POSITION + 手动 VP 反推世界坐标，不能走自动 VP。
        if self._is_mobile_platform():
            self.mqt.SetWidgetChecked(self.manual_checkbox, True)
            self.mqt.SetWidgetEnabled(self.manual_checkbox, False)
        else:
            self.mqt.SetWidgetEnabled(self.manual_checkbox, True)
        self._update_manual_enabled()

    def _on_manual_changed(self, *args):
        if self._is_mobile_platform():
            self.mqt.SetWidgetChecked(self.manual_checkbox, True)
        self._update_manual_enabled()

    def _update_manual_enabled(self):
        enabled = bool(self.mqt.IsWidgetChecked(self.manual_checkbox))
        if self.manual_hint is not None:
            self.mqt.SetWidgetEnabled(self.manual_hint, enabled)
        self.mqt.SetWidgetEnabled(self.manual_text, enabled)

    def _warning(self, message):
        _message_dialog(self.pyrenderdoc, "RDC2UE Exporter", str(message))

    def _cancel(self, *args):
        self.result_options = None
        self.mqt.CloseCurrentDialog(False)

    def _accept_export(self, *args):
        mqt = self.mqt

        try:
            start_event_id = int(mqt.GetWidgetText(self.start_edit).strip())
            end_event_id = int(mqt.GetWidgetText(self.end_edit).strip())
        except Exception:
            self._warning("Start/End EventId 必须是整数")
            return

        if end_event_id < start_event_id:
            self._warning("End EventId 不能小于 Start EventId")
            return

        output_dir = mqt.GetWidgetText(self.output_edit).strip()
        if not output_dir:
            self._warning("Output Directory 不能为空")
            return

        pc_checked = bool(mqt.IsWidgetChecked(self.pc_checkbox))
        mobile_checked = bool(mqt.IsWidgetChecked(self.mobile_checkbox))
        if pc_checked == mobile_checked:
            self._warning("Platform 必须在 PC 和 Mobile 中二选一")
            return
        platform = "mobile" if mobile_checked else "pc"

        vp_mode = "manual" if platform == "mobile" or mqt.IsWidgetChecked(self.manual_checkbox) else "auto"
        manual_view_proj = self.options.manual_view_proj
        if vp_mode == "manual":
            try:
                manual_view_proj = _parse_matrix_text(mqt.GetWidgetText(self.manual_text))
            except Exception as exception:
                self._warning(exception)
                return

        payload = self.options.to_dict()
        payload["startEventId"] = start_event_id
        payload["endEventId"] = end_event_id
        payload["outputDir"] = output_dir
        payload["platform"] = platform
        payload.setdefault("viewProj", {})["mode"] = vp_mode
        payload.setdefault("viewProj", {})["manual"] = manual_view_proj

        try:
            self.result_options = ExportOptions.from_dict(payload)
        except Exception as exception:
            self._warning(exception)
            return

        self.mqt.CloseCurrentDialog(True)

    def exec(self):
        self.mqt.ShowWidgetAsDialog(self.window)
        return self.result_options


def show_export_dialog(pyrenderdoc, _data=None):
    """菜单回调：显示导出参数窗口，确认后保存 settings 并执行导出。"""
    try:
        options = load_export_options()
        dialog = Rdc2UEExportDialog(pyrenderdoc, options)
        selected_options = dialog.exec()
        if selected_options is None:
            return None

        save_export_options(selected_options)
        return export_from_plugin(pyrenderdoc, options=selected_options)
    except Exception:
        message = traceback.format_exc()
        error("UI 导出失败\n{}".format(message))
        _message_dialog(pyrenderdoc, "RDC2UE Export Failed", message)
        return None
