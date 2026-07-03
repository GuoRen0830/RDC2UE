# RDC2UE RenderDoc 插件入口

try:
    import qrenderdoc as qrd
except Exception:
    qrd = None


def _export_dialog_callback(pyrenderdoc, data):
    from .rdc2ue_export_ui import show_export_dialog
    return show_export_dialog(pyrenderdoc, data)


def register(version, pyrenderdoc):
    if qrd is None:
        print("[RDC2UE][Exporter][Error] qrenderdoc module is not available; UI menu was not registered")
        return

    pyrenderdoc.Extensions().RegisterWindowMenu(
        qrd.WindowMenu.Tools,
        ["RDC2UE", "Export Scene..."],
        _export_dialog_callback,
    )

    print("[RDC2UE][Exporter] Plugin registered")


def unregister():
    pass
