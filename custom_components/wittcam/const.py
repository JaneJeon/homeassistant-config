DOMAIN = "wittcam"
CONF_API_TOKEN = "api_token"

IMAGE_LEVEL_FIELDS = ("brightness", "contrast", "saturation")
RESOLUTION_LABELS = {
    13: "UXGA (1600×1200)",
    12: "SXGA (1280×1024)",
    10: "XGA (1024×768)",
    9: "SVGA (800×600)",
    8: "VGA (640×480)",
    6: "CIF (400×296)",
    5: "QVGA (320×240)",
    3: "HQVGA (240×176)",
    1: "QQVGA (160×120)",
}
SETTING_VALUES = {
    **{field: (-2, -1, 0, 1, 2) for field in IMAGE_LEVEL_FIELDS},
    "h_mirror": (0, 1),
    "v_flip": (0, 1),
    "resolution": tuple(RESOLUTION_LABELS),
}
