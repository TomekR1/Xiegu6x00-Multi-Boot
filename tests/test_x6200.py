"""The X6200: images told apart from the X6100's, a card for one radio, its eMMC entry and catalog,
and the names systems give themselves.

    python -m unittest discover -s tests
"""
import os
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_compose import fake_card                         # noqa: E402
from x6100mb import catalog, models                         # noqa: E402
from x6100mb.compose import ComposeError, compose, env_file  # noqa: E402
from x6100mb.fat import FatReader                           # noqa: E402
from x6100mb.image import SECTOR, SourceSystem, name_from, open_source, read_mbr  # noqa: E402
from x6100mb.writer import write_image_file                 # noqa: E402

X6200_SCRIPT = """echo "------------ X6200 boot script ------------"
setenv bootargs console=ttyS0,115200 root=/dev/mmcblk0p2 rootwait panic=10 fbcon=rotate:3 video=VGA:480x800
fatload mmc 0:1 0x46000000 zImage
fatload mmc 0:1 0x49000000 x6200.dtb
bootz 0x46000000 - 0x49000000
"""


def fake_x6200(path):
    # a device tree that says it is the X6200's, as sun8i-r16-x6200.dtb does
    fake_card(path, script=X6200_SCRIPT, extra={"X6200.DTB": b"\0compatible\0xiegu,x6200\0allwinner,sun8i-r16\0"})


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_detection(self):
        self.assertEqual(models.from_bytes(b"..xiegu,x6200\0.."), "x6200")
        self.assertEqual(models.from_bytes(b"..sun8i-r16-x6100.."), "x6100")
        self.assertIsNone(models.from_bytes(b"sun8i-r16-parrot"))
        self.assertEqual(models.from_name("OpenX6X00-x6200-v0.3.14-sdcard.img.zip"), "x6200")
        self.assertIsNone(models.from_name("sdcard.img.zip"))

    def test_x6200_image(self):
        a = os.path.join(self.tmp, "sdcard.img")
        fake_x6200(a)
        s = SourceSystem(a, a)
        self.assertEqual(s.model, "x6200")
        self.assertEqual(s.fdt_file.lower(), "x6200.dtb")
        b = os.path.join(self.tmp, "b.img")
        fake_card(b)
        self.assertNotEqual(SourceSystem(b, b).model, "x6200")

    def test_card_for_the_x6200(self):
        a, b = os.path.join(self.tmp, "a.img"), os.path.join(self.tmp, "b.img")
        fake_x6200(a)
        fake_x6200(b)
        sa, sb = SourceSystem(a, a), SourceSystem(b, b)
        plan = compose([{"kind": "sd", "name": "A", "sys": sa}, {"kind": "sd", "name": "B", "sys": sb},
                        {"kind": "xiegu", "name": "Xiegu"}], timeout_s=10, data_mb=64, uboot_from=sa)
        self.assertEqual(plan.info["model"], "x6200")
        self.assertIn("X6200 multiboot menu", plan.script)
        # Xiegu's X6200 system: its own kernel calls the eMMC mmcblk1 and takes cma=256M
        self.assertIn('setenv xiegu_fdt "sun8i-r16-x6200.dtb"', plan.script)
        self.assertIn("root=/dev/mmcblk1p2 rootwait cma=256M", plan.script)
        self.assertIn('setenv xiegu_script "boot.scr"', plan.script)
        xiegu = next(l for l in plan.script.splitlines() if l.startswith("setenv bm_boot3 "))
        # quiet while it loads: the screen only after both ways failed
        self.assertTrue(xiegu.startswith("setenv bm_boot3 'setenv stdout serial; "))
        self.assertLess(xiegu.index("source ${scriptaddr}"), xiegu.index("vidconsole"))
        out = os.path.join(self.tmp, "out.img")
        write_image_file(plan, out)
        with open(out, "rb") as f:
            parts = {p[0]: p for p in read_mbr(f)}
            env = FatReader(f, parts[1][2] * SECTOR).read_file("bootmenu.env").decode()
        self.assertIn("xiegu_fdt=sun8i-r16-x6200.dtb", env)
        self.assertIn("bm_secs=10", env)
        # the menu still marks itself, so that a multiboot card is not taken as a system
        self.assertIn("x6100-multiboot", plan.script)

    def test_one_radio_per_card(self):
        a, b = os.path.join(self.tmp, "a.img"), os.path.join(self.tmp, "b.img")
        fake_x6200(a)
        fake_card(b, script=X6200_SCRIPT.replace("x6200.dtb", "sun8i-r16-x6100.dtb"),
                  extra={"SUN8I-R16-X6100.DTB": b"xiegu,x6100"})
        sa, sb = SourceSystem(a, a), SourceSystem(b, b)
        self.assertEqual(sb.model, "x6100")
        with self.assertRaises(ComposeError):
            compose([{"kind": "sd", "name": "A", "sys": sa}, {"kind": "sd", "name": "B", "sys": sb}],
                    data_mb=64, uboot_from=sa)
        with self.assertRaises(ComposeError):           # asked for the X6100, given the X6200's
            compose([{"kind": "sd", "name": "A", "sys": sa}], data_mb=64, uboot_from=sa, model="x6100")

    def test_no_extras_on_the_x6200(self):
        a = os.path.join(self.tmp, "a.img")
        fake_x6200(a)
        sa = SourceSystem(a, a)
        with self.assertRaises(ComposeError):
            compose([{"kind": "sd", "name": "A", "sys": sa},
                     {"kind": "sd", "name": "DOOM", "extra": "doom", "sys": sa}], data_mb=64, uboot_from=sa)

    def test_x6100_unchanged(self):
        b = os.path.join(self.tmp, "b.img")
        fake_card(b)
        sb = SourceSystem(b, b)
        plan = compose([{"kind": "sd", "name": "B", "sys": sb}, {"kind": "xiegu", "name": "Xiegu"}],
                       data_mb=64, uboot_from=sb)
        self.assertEqual(plan.info["model"], "x6100")
        script = plan.script
        self.assertIn("X6100 multiboot menu", script)
        self.assertIn('setenv xiegu_args "console=ttyS0,115200 root=/dev/mmcblk2p2 rootwait panic=10', script)
        self.assertIn(b"xiegu_fdt=sun8i-r16-x6100.dtb", env_file(0, 5))

    def test_zip_with_both_radios(self):
        a, b = os.path.join(self.tmp, "a.img"), os.path.join(self.tmp, "b.img")
        fake_x6200(a)
        fake_card(b)
        z = os.path.join(self.tmp, "both.img.zip")
        with zipfile.ZipFile(z, "w") as f:
            f.write(a, "fw-x6200-sdcard.img")
            f.write(b, "fw-x6100-sdcard.img")
        self.assertIn("x6100", os.path.basename(open_source(z, os.path.join(self.tmp, "c1"))))
        self.assertIn("x6200", os.path.basename(open_source(z, os.path.join(self.tmp, "c2"), model="x6200")))


class X6200modTest(unittest.TestCase):
    """X6200mod's script serves the card and the eMMC: root=${rootpart}, set from ${devnum}"""
    SCRIPT = """echo "------------ Xiegu X6200 (mainline) ------------"
if test -z "${devnum}"; then setenv devnum 0; fi
if test "${devnum}" = "1"; then setenv rootpart /dev/mmcblk2p2; else setenv rootpart /dev/mmcblk0p2; fi
setenv bootargs console=ttyS0,115200 root=${rootpart} rootwait panic=10 vt.global_cursor_default=0
fatload mmc ${devnum}:1 0x46000000 zImage
fatload mmc ${devnum}:1 0x49000000 x6200.dtb
bootz 0x46000000 - 0x49000000
"""

    def test_on_a_card(self):
        tmp = tempfile.mkdtemp()
        a = os.path.join(tmp, "x6200mod-beta-1.0-sdcard.img")
        fake_card(a, script=self.SCRIPT, extra={"X6200.DTB": b"xiegu,x6200"})
        s = SourceSystem(a, a)
        self.assertEqual((s.name, s.version, s.model, s.root_number), ("X6200mod", "1.0", "x6200", 2))
        self.assertIn("root=/dev/mmcblk0p6 rootwait", s.bootargs_for(6))
        plan = compose([{"kind": "sd", "name": s.name, "sys": s}, {"kind": "xiegu", "name": "Xiegu"}],
                       data_mb=64, uboot_from=s)
        # installed on the eMMC, its script needs ${devnum} to find itself there
        self.assertIn("setenv devnum ${xiegu_dev}; source ${scriptaddr}", plan.script)

    def test_listed_to_download(self):
        self.assertEqual([m["id"] for m in catalog.manual("x6200")], ["x6200mod"])
        self.assertEqual(catalog.manual("x6100"), [])


class CatalogTest(unittest.TestCase):
    ANSWER = [{"tag_name": "v0.3.14", "published_at": "2026-12-04T00:00:00Z", "assets": [
        {"name": "OpenX6X00-x6100-v0.3.14-sdcard.img.zip", "size": 1, "browser_download_url": "x6100"},
        {"name": "OpenX6X00-x6200-v0.3.14-sdcard.img.zip", "size": 2, "browser_download_url": "x6200"}]}]

    def test_each_radio_its_image(self):
        src = next(s for s in catalog.SOURCES if s["id"] == "openx6x00")
        self.assertEqual(catalog.releases(src, fetch=lambda u: self.ANSWER)[0]["url"], "x6100")
        self.assertEqual(catalog.releases(src, fetch=lambda u: self.ANSWER, model="x6200")[0]["url"], "x6200")

    def test_sources_per_radio(self):
        ids = [s["id"] for s in catalog.sources("x6200")]
        self.assertEqual(sorted(ids), ["cx8anm", "openx6x00", "r1cbu"])
        self.assertEqual(len(catalog.sources("x6100")), len(catalog.SOURCES))

    def test_own_repository_any_radio(self):
        src = catalog.own_source("me/fw")
        self.assertEqual(catalog.feeds(src, "x6200"), [("me/fw", None)])
        self.assertEqual(catalog.releases(src, fetch=lambda u: self.ANSWER, model="x6200")[0]["url"], "x6200")


class NameTest(unittest.TestCase):
    """What the systems call themselves (strings as found in their images, December 2026)"""

    def test_names(self):
        self.assertEqual(name_from([b"OpenX6X00 - v0.3.14"]), ("OpenX6X00", "0.3.14"))
        self.assertEqual(name_from([b"OpenX6X00-CX8ANM - v1.3.5"]), ("OpenX6X00-CX8ANM", "1.3.5"))
        self.assertEqual(name_from([b"X6200 de R1CBU v0.1.2"]), ("R1CBU", "0.1.2"))
        self.assertEqual(name_from([b"X6100 de R1CBU es Others v1.3.0", b"OpenX6100 JS8 v1.3.0"]),
                         ("OpenX6100", "1.3.0"))
        self.assertEqual(name_from([], b"model=x6200\nlevel=4\nversion=0.3.14\n"), ("OpenX6X00", "0.3.14"))
        self.assertEqual(name_from([], None, b"Welcome to the X6200 de R1CBU\n"), ("R1CBU", None))
        self.assertIsNone(name_from([], None, b"Welcome to XIEGU X6200!\n"))

    def test_file_named_after_its_project(self):
        a = os.path.join(self.tmp, "OpenX6X00-x6200-v0.3.14-sdcard.img")
        fake_x6200(a)
        s = SourceSystem(a, a)
        self.assertEqual((s.name, s.version), ("OpenX6X00", "0.3.14"))

    def setUp(self):
        self.tmp = tempfile.mkdtemp()


if __name__ == "__main__":
    unittest.main()
