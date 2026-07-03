# =============================================================================
# 平台配置：集中管理 PC/Mobile 差异
# =============================================================================

PLATFORM_PROFILES = {
    "pc": {
        "platform": "pc",
        "shaderFormat": "dxbc",
        "exportBuffers": True,
        "useDepthMasked": True,
        "allowGBufferNeutralize": True,
        "samplerMode": "separate",
        "meshLayout": "pc",
        "exportSurfaceAttributes": True,
        "materialMode": "pc_gbuffer",
        "needsViewProj": True,
        "reloadConverter": True,
        "reloadHlslConverter": True,
    },
    "mobile": {
        "platform": "mobile",
        "shaderFormat": "spirv",
        "exportBuffers": False,
        "useDepthMasked": True,
        "allowGBufferNeutralize": False,
        "samplerMode": "separate",
        "meshLayout": "mobile",
        "exportSurfaceAttributes": True,
        "materialMode": "mobile_final_color",
        "needsViewProj": True,
        "reloadConverter": True,
        "reloadHlslConverter": True,

    },
}


def get_platform_profile(platform):
    """返回平台 profile 副本。"""
    key = str(platform or "pc").strip().lower()
    if key not in PLATFORM_PROFILES:
        raise ValueError("未知平台: {}".format(platform))
    return dict(PLATFORM_PROFILES[key])
