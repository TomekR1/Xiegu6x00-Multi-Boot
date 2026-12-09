"""The radios a card can be made for: the X6100 and the X6200.

Both have the same SoC (Allwinner R16), panel (Jinglitai JLT4013A, ST7701S), PMIC (AXP223), front-panel
key matrix (F1..F5 at the same rows and columns, the same key codes in their GUIs) and base board power-off
(0x72 on PH2/PH3, register 12, bit 0x10000). What differs: the device tree, so the menu's U-Boot, the
kernel each system brings, and the Xiegu system on the eMMC. A card holds systems of one radio only.
"""
import re

MODELS = {
    "x6100": {
        "label": "X6100",
        "fdtfile": "sun8i-r16-x6100.dtb",
        "uboot": "u-boot-x6100-menu.bin",
        "title": "X6100 MULTIBOOT",
        # Xiegu's system on the eMMC: mmc 1 in the menu's U-Boot (no mmc2 alias), as Xiegu's installer writes it
        "xiegu": {
            "xiegu_dev": "1",
            "xiegu_part": "1",
            "xiegu_kernel": "zImage",
            "xiegu_fdt": "sun8i-r16-x6100.dtb",
            "xiegu_args": "console=ttyS0,115200 root=/dev/mmcblk2p2 rootwait panic=10 fbcon=rotate:3 video=VGA:480x800",
            "xiegu_script": "",
        },
    },
    "x6200": {
        "label": "X6200",
        "fdtfile": "sun8i-r16-x6200.dtb",
        "uboot": "u-boot-x6200-menu.bin",
        "title": "X6200 MULTIBOOT",
        # From Xiegu's X6200 update 1.0.8 (x6200udimg-260820001.zip, /usr/share/emmc_sources of its installer):
        # install_emmc.sh copies zImage, sun8i-r16-x6200.dtb, boot.scr and logo.bmp to the eMMC's FAT p1 and
        # the system to p2; that boot.scr loads them from mmc 1:1 with these bootargs. Xiegu's kernel calls the
        # eMMC mmcblk1 (the X6100's calls it mmcblk2), and it is given cma=256M.
        "xiegu": {
            "xiegu_dev": "1",
            "xiegu_part": "1",
            "xiegu_kernel": "zImage",
            "xiegu_fdt": "sun8i-r16-x6200.dtb",
            "xiegu_args": "console=ttyS0,115200 root=/dev/mmcblk1p2 rootwait cma=256M panic=10 fbcon=rotate:3 video=VGA:480x800",
            # its own boot.scr first (it loads logo.bmp, zImage and ${fdtfile} from mmc 1:1), the values above
            # when it is not there or does not start
            "xiegu_script": "boot.scr",
        },
    },
}
DEFAULT = "x6100"


def check(model):
    if model not in MODELS:
        raise ValueError("radio: %s (known: %s)" % (model, ", ".join(MODELS)))
    return model


def from_bytes(data):
    """The radio a device tree or a U-Boot binary is for (its compatible string, else the device
    tree's file name in it), or None"""
    if not data:
        return None
    m = re.search(rb"xiegu,(x6[12]00)\b", data)
    if m:
        return m.group(1).decode()
    m = re.search(rb"sun8i-r16-(x6[12]00)", data)
    return m.group(1).decode() if m else None


def from_name(name):
    """The radio a file name says it is for (x6100/x6200 in it), or None"""
    m = re.search(r"x6([12])00", (name or "").lower())
    return "x6%s00" % m.group(1) if m else None


def of_systems(systems, model=None):
    """The radio a card of these systems is for: model when given, else the one their images say (the
    default when none says). Raises ValueError for images of two radios, or of another radio than model."""
    seen = {getattr(x, "model", None) for x in systems} - {None}
    if model:
        check(model)
        other = seen - {model}
        if other:
            raise ValueError("%s image on a %s card" % (MODELS[other.pop()]["label"], MODELS[model]["label"]))
        return model
    if len(seen) > 1:
        raise ValueError("images of two radios (%s): a card is for one radio" %
                         " and ".join(MODELS[m]["label"] for m in sorted(seen)))
    return seen.pop() if seen else DEFAULT
