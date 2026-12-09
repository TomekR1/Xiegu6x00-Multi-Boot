"""Source card images: what is on them (MBR, Allwinner U-Boot, the boot script, kernel, rootfs)."""
import os
from .i18n import t
import re
import shutil
import struct
import tempfile
import time
import zipfile
import zlib

from .fat import FatError, FatReader
from . import models

SECTOR = 512
UBOOT_OFFSET = 8 * 1024          # Allwinner's boot ROM reads the SPL from here
UBOOT_END = 1024 * 1024          # first partitions start at 1 MiB
FAT_TYPES = (0x01, 0x04, 0x06, 0x0B, 0x0C, 0x0E)
EXTENDED = (0x05, 0x0F, 0x85)
DEFAULT_FDTFILE = models.MODELS[models.DEFAULT]["fdtfile"]   # U-Boot's ${fdtfile}, unless the image says another radio


class ImageError(Exception):
    pass


# --------------------------------------------------------------------------------------------
# MBR
# --------------------------------------------------------------------------------------------
def read_mbr(f):
    """[(number, type, start_lba, sectors, bootable)] with logical partitions numbered from 5"""
    f.seek(0)
    mbr = f.read(SECTOR)
    if len(mbr) < SECTOR or mbr[510:512] != b"\x55\xaa":
        raise ImageError("no MBR partition table (is this a card image?)")
    parts = []
    for i in range(4):
        e = mbr[446 + 16 * i:462 + 16 * i]
        boot, ptype = e[0], e[4]
        start, count = struct.unpack_from("<II", e, 8)
        if ptype == 0 or count == 0:
            continue
        if ptype == 0xEE:
            raise ImageError("GPT images are not supported")
        if ptype in EXTENDED:
            n = 5
            ebr_lba = start
            for _ in range(128):
                f.seek(ebr_lba * SECTOR)
                ebr = f.read(SECTOR)
                if ebr[510:512] != b"\x55\xaa":
                    break
                t1 = ebr[446 + 4]
                s1, c1 = struct.unpack_from("<II", ebr, 446 + 8)
                if t1 and c1:
                    parts.append((n, t1, ebr_lba + s1, c1, False))
                    n += 1
                t2 = ebr[462 + 4]
                s2, _ = struct.unpack_from("<II", ebr, 462 + 8)
                if not t2:
                    break
                ebr_lba = start + s2
            continue
        parts.append((i + 1, ptype, start, count, boot == 0x80))
    return parts


def _entry(ptype, start, count, boot=False):
    return struct.pack("<B3sB3sII", 0x80 if boot else 0, b"\xfe\xff\xff", ptype, b"\xfe\xff\xff", start, count)


def make_mbr(primary, disk_id):
    """primary: up to 4 (type, start_lba, sectors, bootable) or None"""
    mbr = bytearray(SECTOR)
    struct.pack_into("<I", mbr, 440, disk_id)
    for i, p in enumerate(primary):
        if p:
            mbr[446 + 16 * i:462 + 16 * i] = _entry(p[0], p[1], p[2], p[3])
    mbr[510:512] = b"\x55\xaa"
    return bytes(mbr)


def make_ebr(part_type, rel_start, count, next_rel=None, next_count=0):
    ebr = bytearray(SECTOR)
    ebr[446:462] = _entry(part_type, rel_start, count)
    if next_rel is not None:
        ebr[462:478] = _entry(0x05, next_rel, next_count)
    ebr[510:512] = b"\x55\xaa"
    return bytes(ebr)


# --------------------------------------------------------------------------------------------
# U-Boot legacy script images (mkimage -T script)
# --------------------------------------------------------------------------------------------
IH_MAGIC = 0x27051956


def parse_script_image(data):
    if len(data) < 64:
        raise ImageError("boot.scr too short")
    magic, _hcrc, _time, size, _load, _ep, _dcrc, _os, _arch, itype, _comp = \
        struct.unpack_from(">IIIIIIIBBBB", data, 0)
    if magic != IH_MAGIC:
        # A plain text script (some images keep boot.cmd only)
        return data.decode("utf-8", "replace")
    if itype != 6:
        raise ImageError("boot.scr is not a script image")
    body = data[64:64 + size]
    # Multi-file layout: lengths, a zero, then the first file (the script)
    first, = struct.unpack_from(">I", body, 0)
    off = 4
    while struct.unpack_from(">I", body, off - 4)[0] != 0:
        off += 4
    text = body[off:off + first]
    return text.decode("utf-8", "replace").rstrip("\x00")


def make_script_image(text, name="X6100 boot menu"):
    payload = text.encode("utf-8")
    body = struct.pack(">II", len(payload), 0) + payload
    hdr = bytearray(struct.pack(">IIIIIIIBBBB32s", IH_MAGIC, 0, int(time.time()), len(body), 0, 0,
                                zlib.crc32(body) & 0xFFFFFFFF, 5, 2, 6, 0, name.encode()[:31]))
    struct.pack_into(">I", hdr, 4, zlib.crc32(bytes(hdr)) & 0xFFFFFFFF)
    return bytes(hdr) + body


# --------------------------------------------------------------------------------------------
# A source image
# --------------------------------------------------------------------------------------------
_ZEROS = bytes(4 << 20)


def _put(dst, d):
    """d onto dst; an all-zero piece (most of a card image) only skipped over: much less to write"""
    if d == _ZEROS[:len(d)]:
        dst.seek(len(d), 1)
    else:
        dst.write(d)


def _unxz(path, cache_dir, progress=None):
    import lzma
    os.makedirs(cache_dir, exist_ok=True)
    st = os.stat(path)
    base = re.sub(r"\.xz$", "", os.path.basename(path), flags=re.I)
    out = os.path.join(cache_dir, f"{base}.{int(st.st_mtime)}.{st.st_size}")
    if os.path.exists(out):
        return out
    tmp = out + ".part"
    with open(path, "rb") as raw, lzma.open(raw) as src, open(tmp, "wb") as dst:
        while True:
            d = src.read(4 << 20)
            if not d:
                break
            _put(dst, d)
            if progress:
                progress(raw.tell(), st.st_size)
        dst.truncate()          # the end, if it was skipped zeros
    os.replace(tmp, out)
    return out


def _card_in_zip(z, imgs, path, model=None):
    """The card image among several in a zip (1KO125 1.2 put two in its .zip): one that starts with a
    partition table, the radio's (by its name: the X6100's unless model says another) before any other
    and never another radio's, else the largest; whatever the project calls its files"""
    model = model or models.DEFAULT
    def has_table(info):
        try:
            with z.open(info) as f:
                return f.read(SECTOR)[510:512] == b"\x55\xaa"
        except Exception:
            return False
    cards = [i for i in imgs if has_table(i)]
    others = [m for m in models.MODELS if m != model]
    mine = [i for i in cards if not any(o in i.filename.lower() for o in others)]
    pool = mine or cards
    if not pool:
        raise ImageError(f"{os.path.basename(path)}: none of the {len(imgs)} images inside the zip is a card image")

    def rank(i):
        n = os.path.basename(i.filename).lower()
        return (0 if model in n else 1, 0 if "sdcard" in n or "card" in n else 1, -i.file_size)
    return sorted(pool, key=rank)[0]


def open_source(path, cache_dir, progress=None, model=None):
    """The raw image's path: a .zip or .xz is unpacked into cache_dir first (once). model: the radio
    whose image to take from a .zip that holds several"""
    with open(path, "rb") as f:
        head = f.read(6)
    if head == b"\xfd7zXZ\x00":
        return _unxz(path, cache_dir, progress)
    if not zipfile.is_zipfile(path):
        return path
    with zipfile.ZipFile(path) as z:
        # (a Mac's Finder adds __MACOSX/._name next to each file: no image, left out)
        imgs = [i for i in z.infolist() if not i.is_dir() and i.filename.lower().endswith((".img", ".bin", ".raw"))
                and not i.filename.startswith("__MACOSX/") and not os.path.basename(i.filename).startswith("._")]
        if not imgs:
            raise ImageError(f"{os.path.basename(path)}: no .img inside the zip")
        info = imgs[0] if len(imgs) == 1 else _card_in_zip(z, imgs, path, model)
        os.makedirs(cache_dir, exist_ok=True)
        st = os.stat(path)
        out = os.path.join(cache_dir, f"{os.path.basename(info.filename)}.{int(st.st_mtime)}.{st.st_size}")
        if os.path.exists(out) and os.path.getsize(out) == info.file_size:
            return out
        tmp = out + ".part"
        done = 0
        with z.open(info) as src, open(tmp, "wb") as dst:
            while True:
                d = src.read(4 << 20)
                if not d:
                    break
                _put(dst, d)
                done += len(d)
                if progress:
                    progress(done, info.file_size)
            dst.truncate()
        os.replace(tmp, out)
        return out


class SourceSystem:
    """One system from a card image: its kernel, device tree, boot arguments and root filesystem"""

    def __init__(self, path, raw_path):
        self.path = path
        self.raw = raw_path
        self.name = re.sub(r"(-sdcard)?\.img(\.zip)?$", "", os.path.basename(path), flags=re.I)
        if self.name.lower() in ("sdcard", "image", "disk", ""):
            self.name = os.path.basename(os.path.dirname(os.path.abspath(path))) or self.name
        self.warnings = []
        with open(raw_path, "rb") as f:
            self.parts = read_mbr(f)
            f.seek(UBOOT_OFFSET)
            spl = f.read(UBOOT_END - UBOOT_OFFSET)
            self.has_uboot = spl[4:12] == b"eGON.BT0"
            m = re.search(rb"U-Boot SPL (\d{4}\.\d{2}[^ ]*)", spl)
            self.uboot_version = m.group(1).decode() if m else None
            self.uboot = spl if self.has_uboot else None
            # The radio, as far as the U-Boot and the file name tell before the device tree is read
            self.model = (models.from_bytes(spl) if self.has_uboot else None) or models.from_name(path)

            boots = [p for p in self.parts if p[1] in FAT_TYPES]
            if not boots:
                raise ImageError("no FAT boot partition")
            self.boot_part = boots[0]
            # Xiegu's update card: booting it flashes the radio's eMMC. Never a menu entry.
            for p in boots[1:]:
                try:
                    if FatReader(f, p[2] * SECTOR).find("rootfs.tar"):
                        raise ImageError(t("to obraz instalacyjny Xiegu (wgrywa system do eMMC radia), nie system "
                                           "do uruchamiania z karty. Dodaj pozycję \"Xiegu z eMMC\"."))
                except FatError:
                    pass
            fat = FatReader(f, self.boot_part[2] * SECTOR)
            self.boot_files = [e[0] for e in fat.listdir()]
            script = None
            for cand in ("boot.scr", "boot.cmd"):
                if fat.find(cand):
                    script = parse_script_image(fat.read_file(cand))
                    break
            if script is None:
                raise ImageError("no boot.scr on the boot partition (extlinux / uEnv not supported)")
            self.script = script
            if "x6100-multiboot" in script or "X6100 multiboot menu" in script:
                raise ImageError(t("to już karta multiboot (z tej aplikacji); dodaj obrazy pojedynczych systemów"))
            if fat.find("ab.env") is not None and "PARTUUID=58363130" in script:
                # IU1WXY 0.2.4+ ("X6100 Link"): its system is found by the card's disk signature, and once
                # started it puts its own boot.scr and boot loader on the card: the multi-boot menu's would go
                raise ImageError(t("IU1WXY 0.2.4 i nowsze (X6100 Link) zmieniły sposób startu i nie działają jeszcze na "
                                   "karcie multiboot (po pierwszym starcie nadpisałyby menu). Dodaj IU1WXY 0.2.3: "
                                   "na karcie można go potem zaktualizować z radia."))
            self.is_ab = (
                fat.find("ab.env") is not None
                and fat.find("ab.bak") is not None
                and "${rootp}" in script
                and "/boot/zImage" in script
                and "bootz 0x46000000 - 0x49000000" in script
            )
            if self.is_ab:
                self.ab_env = fat.read_file("ab.env")
                self.ab_bak = fat.read_file("ab.bak")
                self.ab_script = make_script_image(self.script, "IU1WXY A/B boot")
                self._parse_ab_script()
            else:
                self._parse_script(fat)

        root_parts = [p for p in self.parts if p[0] == self.root_number]
        if not root_parts:
            raise ImageError(f"the boot script boots partition {self.root_number}, which the image has not")
        rp = root_parts[0]
        self.root_offset = rp[2] * SECTOR
        self.root_size = rp[3] * SECTOR
        self.root_type = rp[1]
        if os.path.getsize(raw_path) < self.root_offset + self.root_size:
            raise ImageError("the image ends before its root partition does")
        with open(raw_path, "rb") as f:
            f.seek(self.root_offset + 1024)
            sb = f.read(1024)
        self.root_is_ext = sb[56:58] == b"\x53\xef"
        if not self.root_is_ext:
            self.warnings.append("root partition is not ext2/3/4")
        self.os_release = None
        self.version = None
        # A file called sdcard.img says nothing: the system itself says what it is (a name that names a
        # known project, as 1KO125's does, stays: 1KO125 carries OpenX6100's strings inside)
        if self.root_is_ext and not getattr(self, "is_ab", False):
            from .catalog import source_for
            src = source_for(self.name)
            if src is not None:
                # named as the catalog names what it fetches: the project, and the version apart
                m = re.search(r"v?(\d+(?:\.\d+)+)", self.name)
                self.name, self.version = src["name"], (m.group(1) if m else None)
            else:
                try:
                    found = identify(raw_path, self.root_offset)
                except Exception:
                    found = None
                if found:
                    self.name, self.version = found

    def _parse_ab_script(self):
        """Parse the IU1WXY 0.2.2+ A/B boot layout."""
        parts = {p[0]: p for p in self.parts}
        if 2 not in parts or 4 not in parts:
            raise ImageError("IU1WXY A/B image requires partitions p2 and p4")

        self.ab_slots = {}
        for slot, number in (("a", 2), ("b", 4)):
            part = parts[number]
            self.ab_slots[slot] = {
                "number": number,
                "type": part[1],
                "offset": part[2] * SECTOR,
                "size": part[3] * SECTOR,
            }

        kernel = re.search(
            r"ext4load\s+mmc\s+0:\$\{rootp\}\s+(\S+)\s+([^;\s]*zImage)",
            self.script,
        )
        fdt = re.search(
            r"ext4load\s+mmc\s+0:\$\{rootp\}\s+(\S+)\s+([^;\s]+\.dtb)",
            self.script,
        )
        bootargs = re.search(
            r"setenv\s+bootargs\s+([^\n]+)",
            self.script,
        )

        if not kernel:
            raise ImageError("IU1WXY A/B kernel load not found")
        if not fdt:
            raise ImageError("IU1WXY A/B device-tree load not found")
        if not bootargs:
            raise ImageError("IU1WXY A/B bootargs not found")

        self.boot_cmd = "bootz"
        self.kernel_addr = kernel.group(1)
        self.kernel_file = kernel.group(2)
        self.initrd_addr = None
        self.initrd_file = None
        self.fdt_addr = fdt.group(1)
        self.fdt_file = fdt.group(2)
        self.files = {}
        self.model = models.from_name(self.fdt_file) or self.model

        # p2 is metadata compatibility only.
        # The original IU1WXY boot script dynamically selects p2 or p4.
        self.root_number = 2
        self.bootargs = bootargs.group(1).strip().strip('"').strip("'")

    def _parse_script(self, fat):
        text = self.script
        text = re.sub(r"\\\s*\n", " ", text)      # lines continued with a backslash
        lines = [l.strip() for l in text.splitlines()]
        args = None
        loads = {}
        boot = None
        env = {"fdtfile": models.MODELS[self.model or models.DEFAULT]["fdtfile"]}
        for l in lines:
            if not l or l.startswith("#"):
                continue
            m = re.match(r"setenv\s+bootargs\s+(.*)$", l)
            if m:
                args = m.group(1).strip().strip('"').strip("'")
                continue
            m = re.match(r"setenv\s+(\w+)\s+(\S+)$", l)
            if m:
                env[m.group(1)] = m.group(2).strip('"')
            m = re.search(r"(?:fat|ext[24])?load\s+mmc\s+\S+\s+(\S+)\s+([^;\s]+)", l)
            if m:
                loads[m.group(1)] = m.group(2)
                continue
            m = re.match(r"(bootz|bootm)\s+(\S+)(?:\s+(\S+))?(?:\s+(\S+))?", l)
            if m:
                boot = m.groups()
        if args is None:
            raise ImageError("the boot script sets no bootargs")
        if boot is None:
            raise ImageError("the boot script has no bootz/bootm")

        def resolve(name):
            return re.sub(r"\$\{(\w+)\}|\$(\w+)", lambda m: env.get(m.group(1) or m.group(2), ""), name)

        cmd, kaddr, raddr, faddr = boot
        if kaddr not in loads:
            raise ImageError(f"the boot script boots {kaddr}, which it loads nothing to")
        self.boot_cmd = cmd
        self.kernel_addr, self.kernel_file = kaddr, resolve(loads[kaddr])
        self.initrd_addr = raddr if raddr and raddr != "-" else None
        self.initrd_file = resolve(loads[raddr]) if self.initrd_addr in loads else None
        self.fdt_addr = faddr
        self.fdt_file = resolve(loads[faddr]) if faddr in loads else None
        if self.fdt_file and not fat.find(self.fdt_file):
            dtbs = [n for n in self.boot_files if n.lower().endswith(".dtb")]
            if len(dtbs) == 1:
                self.fdt_file = dtbs[0]
        self.files = {}
        for key, fname in (("kernel", self.kernel_file), ("initrd", self.initrd_file), ("fdt", self.fdt_file)):
            if fname:
                e = fat.find(fname)
                if not e or e[1]:
                    raise ImageError(f"{fname} (in the boot script) is not on the boot partition")
                self.files[key] = fat.read_file(fname)
        # The radio: the device tree's compatible string says it best
        self.model = (models.from_bytes(self.files.get("fdt")) or models.from_name(self.fdt_file)
                      or self.model)
        m = re.search(r"\broot=(\S+)", args)
        if not m:
            raise ImageError("bootargs have no root=")
        root = m.group(1)
        v = re.match(r"\$\{?(\w+)\}?$", root)
        if v:
            # a script for the card and the eMMC both (X6200mod: rootpart from ${devnum}): the card's value
            on_card = re.findall(r"setenv\s+%s\s+(/dev/mmcblk0p\d+)" % v.group(1), text)
            if on_card:
                root = on_card[0]
        mm = re.match(r"/dev/mmcblk0p(\d+)$", root)
        if not mm:
            raise ImageError(f"root={root}: only /dev/mmcblk0pN is supported")
        self.root_number = int(mm.group(1))
        self.bootargs = args

    def bootargs_for(self, partition_number):
        return re.sub(r"\broot=\S+", f"root=/dev/mmcblk0p{partition_number}", self.bootargs)

    def summary(self):
        mb = 1024 * 1024
        if getattr(self, "is_ab", False):
            a = self.ab_slots["a"]["size"] // mb
            b = self.ab_slots["b"]["size"] // mb
            return (f"IU1WXY A/B, kernel {self.kernel_file}, dtb {self.fdt_file}, "
                    f"slot A {a} MB, slot B {b} MB, "
                    f"U-Boot {self.uboot_version or ('yes' if self.has_uboot else 'none')}")
        radio = f"{models.MODELS[self.model]['label']}, " if self.model else ""
        return (radio + f"kernel {self.kernel_file} ({len(self.files['kernel']) // 1024} KB), "
                f"dtb {self.fdt_file}, rootfs {self.root_size // mb} MB, "
                f"U-Boot {self.uboot_version or ('yes' if self.has_uboot else 'none')}")


# What a system calls itself, from its root filesystem: (regex on a string in its GUI program, name or
# None for the regex's first group, the group with the version); first match wins
_GUI_NAMES = [
    (rb"^(OpenX6X00(?:-[A-Za-z0-9]+)?) - v(\d+(?:\.\d+)+)$", None, 2),      # OpenX6X00, its CX8ANM edition
    (rb"^(OpenX6100) [\w ]*?v(\d+(?:\.\d+)+)$", None, 2),                   # OpenX6100 (its ADIF program name)
    (rb"^X6[12]00 de (R1CBU) v(\d+(?:\.\d+)+)$", None, 2),                    # R1CBU's GUI, X6100 and X6200 ports
    (rb"^([A-Za-z0-9][\w-]{1,24}) - v(\d+(?:\.\d+)+)$", None, 2),            # another of OpenX6X00's kind
]
_GUI_PROGRAMS = ("/usr/sbin/x6100_gui", "/usr/sbin/x6200_gui", "/usr/bin/x6100_gui", "/usr/bin/x6200_gui")


def identify(raw_path, root_offset):
    """(name, version or None) a system gives itself in its root filesystem, or None: the name and
    version its GUI program shows, else what /etc/openx6x00-image or /etc/issue say"""
    from .ext4 import Ext4
    with open(raw_path, "rb") as f:
        fs = Ext4(f, root_offset)
        strings = []
        for prog in _GUI_PROGRAMS:
            data = fs.read(prog)
            if data:
                strings += re.findall(rb"[\x20-\x7e]{6,60}", data)
        return name_from(strings, fs.read("/etc/openx6x00-image"), fs.read("/etc/issue"))


def name_from(strings, openx6x00_image=None, issue=None):
    """identify()'s rules on what it read: the GUI program's strings, /etc/openx6x00-image, /etc/issue"""
    for pat, name, ver in _GUI_NAMES:
        rx = re.compile(pat)
        for st in strings:
            m = rx.match(st)
            if m:
                return (name or m.group(1).decode()), m.group(ver).decode()
    if openx6x00_image:
        kv = dict(l.split("=", 1) for l in openx6x00_image.decode("utf-8", "replace").splitlines() if "=" in l)
        return "OpenX6X00", kv.get("version")
    m = re.search(rb"\bde (\w+)", issue or b"")
    if m:
        return m.group(1).decode(), None
    return None


def bundled_uboot_path(model=None):
    """The menu's own U-Boot for the radio (uboot/build.sh: sets up its screen), if this build carries it"""
    import sys
    bases = [os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")]
    if hasattr(sys, "_MEIPASS"):
        bases.insert(0, os.path.join(sys._MEIPASS, "x6100mb", "data"))
    for b in bases:
        p = os.path.join(b, models.MODELS[model or models.DEFAULT]["uboot"])
        if os.path.isfile(p):
            return p
    return None


class UBoot:
    """A U-Boot from a file (the bundled one, or one given): what compose() puts at 8 KiB"""

    def __init__(self, path):
        with open(path, "rb") as f:
            data = f.read()
        if data[4:12] != b"eGON.BT0":
            raise ImageError(f"{os.path.basename(path)}: not an Allwinner U-Boot (no eGON header)")
        if len(data) > UBOOT_END - UBOOT_OFFSET:
            raise ImageError(f"{os.path.basename(path)}: U-Boot larger than {UBOOT_END - UBOOT_OFFSET} bytes")
        self.uboot = data + b"\x00" * ((-len(data)) % SECTOR)
        self.has_uboot = True
        m = re.search(rb"U-Boot SPL (\d{4}\.\d{2}[^ ]*)", data)
        self.uboot_version = (m.group(1).decode() if m else "?") + " (menu, ekran)"
        self.path = path
        self.model = models.from_bytes(data)


def cache_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "x6100-multiboot")


def clear_cache():
    shutil.rmtree(cache_dir(), ignore_errors=True)


def temp_dir():
    return tempfile.mkdtemp(prefix="x6100mb-")


class ExtraSystem:
    """A system of the app's own extras (the Doom easter egg): its root filesystem image, booted
    with the kernel and device tree of a system already on the card (the donor)"""

    def __init__(self, name, rootfs_path, donor, extra="doom"):
        if donor is None or not getattr(donor, "files", None) or "kernel" not in donor.files:
            if extra == "doom":
                raise ImageError(t("Doom potrzebuje na karcie także systemu z obrazu (np. OpenX6X00): "
                                   "uruchamia się z jego jądrem"))
            raise ImageError(t("Emulator NES potrzebuje na karcie także systemu z obrazu (np. OpenX6X00): "
                               "uruchamia się z jego jądrem"))
        self.extra = extra
        self.name = name
        self.path = rootfs_path
        self.raw = rootfs_path
        self.donor = donor
        self.warnings = []
        self.files = {k: v for k, v in donor.files.items() if k in ("kernel", "fdt")}
        self.boot_cmd = donor.boot_cmd
        self.kernel_addr, self.kernel_file = donor.kernel_addr, donor.kernel_file
        self.fdt_addr, self.fdt_file = donor.fdt_addr, donor.fdt_file
        self.initrd_addr = self.initrd_file = None
        self.root_offset = 0
        self.root_size = os.path.getsize(rootfs_path) // SECTOR * SECTOR
        self.root_type = 0x83
        self.has_uboot, self.uboot, self.uboot_version = False, None, None
        self.bootargs = re.sub(r"\binit=\S+", "", donor.bootargs).strip()

    donor_part = None     # the donor's root partition on the card (compose sets it)

    def bootargs_for(self, partition_number):
        args = re.sub(r"\broot=\S+", f"root=/dev/mmcblk0p{partition_number}", self.bootargs)
        args += " rootfstype=ext4"
        if self.donor_part:
            # its kernel's modules (the HOST port's USB driver) come from there
            args += f" doom_modules=/dev/mmcblk0p{self.donor_part}"
        return args

    def summary(self):
        return t("rootfs {mb} MB, jądro z: {name}", mb=self.root_size >> 20, name=self.donor.name)


def extra_rootfs(cache, xz_path=None, progress=None, name="doom-x6100-rootfs.ext4.xz"):
    """An extra's root filesystem (Doom's by default), unpacked into the cache (from xz_path, or
    the bundled one called name)"""
    import lzma
    if xz_path is None:
        import sys
        bases = [os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")]
        if hasattr(sys, "_MEIPASS"):
            bases.insert(0, os.path.join(sys._MEIPASS, "x6100mb", "data"))
        xz_path = next((os.path.join(b, name) for b in bases if os.path.isfile(os.path.join(b, name))), None)
        if xz_path is None:
            raise ImageError(t("ta wersja aplikacji nie ma w sobie Dooma") if name.startswith("doom")
                             else t("ta wersja aplikacji nie ma w sobie emulatora NES"))
    st = os.stat(xz_path)
    os.makedirs(cache, exist_ok=True)
    stem = os.path.basename(xz_path).split(".")[0]
    out = os.path.join(cache, f"{stem}.{int(st.st_mtime)}.{st.st_size}.ext4")
    if os.path.exists(out):
        return out
    with lzma.open(xz_path) as src, open(out + ".part", "wb") as dst:
        shutil.copyfileobj(src, dst, 4 << 20)
    os.replace(out + ".part", out)
    return out
