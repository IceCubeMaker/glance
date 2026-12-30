import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from glance import preview, tools


class PreviewKind(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def p(self, name, data=b""):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            p.write_text(data)
        else:
            p.write_bytes(data)
        return str(p)

    def test_extensions(self):
        cases = {
            "a.png": "image", "a.JPG": "image", "a.jpeg": "image", "a.gif": "image",
            "a.webp": "image", "a.bmp": "image", "a.ico": "image", "a.avif": "image",
            "a.svg": "svg",
            "a.stl": "model", "a.obj": "model", "a.ply": "model", "a.gltf": "model", "a.glb": "model",
            "a.pdf": "pdf",
            "a.mp4": "video", "a.mkv": "video", "a.webm": "video", "a.mov": "video", "a.avi": "video", "a.m4v": "video",
            "a.mp3": "audio", "a.ogg": "audio", "a.opus": "audio", "a.flac": "audio", "a.wav": "audio", "a.m4a": "audio",
            "a.ttf": "font", "a.otf": "font", "a.woff": "font", "a.woff2": "font",
            "a.docx": "office", "a.doc": "office", "a.odt": "office", "a.xlsx": "office",
            "a.xls": "office", "a.ods": "office", "a.pptx": "office", "a.ppt": "office",
            "a.odp": "office", "a.rtf": "office",
        }
        for name, kind in cases.items():
            self.assertEqual(preview.kind_of(self.p(name, b"x")), kind, name)

    def test_utf8_text_without_extension(self):
        p = self.p("README", "hello\nünicode\n")
        self.assertEqual(preview.kind_of(p), "text")

    def test_binary_with_nul(self):
        p = self.p("blob", b"abc\x00def")
        self.assertEqual(preview.kind_of(p), "binary")

    def test_empty_file(self):
        p = self.p("empty", b"")
        self.assertEqual(preview.kind_of(p), "text")

    def test_cut_multibyte_at_8kb_boundary(self):
        # 8191 ASCII bytes + first 2 bytes of a 3-byte UTF-8 char = invalid at end only
        data = b"a" * 8191 + "€".encode("utf-8")[:2]
        self.assertEqual(len(data), 8193)
        # sniff reads first 8192 bytes: b'a'*8191 + first byte of euro
        p = self.p("cut", data)
        self.assertEqual(preview.kind_of(p), "text")

    def test_invalid_utf8_not_at_end(self):
        data = b"a" * 100 + b"\xff" + b"b" * 100
        p = self.p("bad", data)
        self.assertEqual(preview.kind_of(p), "binary")


class PreviewText(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        os.environ["GLANCE_STATE"] = os.path.join(self.tmp.name, "state")

    def tearDown(self):
        self.tmp.cleanup()

    def p(self, name, text):
        p = self.root / name
        p.write_text(text)
        return str(p)

    def test_text_preview_basic(self):
        p = self.p("a.txt", "hello\nworld\n")
        r = preview.text_preview(p)
        self.assertEqual(r["kind"], "text")
        self.assertEqual(r["lines"], ["hello", "world"])
        self.assertFalse(r["truncated"])
        self.assertEqual(r["size"], len("hello\nworld\n".encode()))

    def test_tabs_expanded_and_long_lines_cut(self):
        p = self.p("t.txt", "\tindented\n" + ("x" * 500) + "\n")
        r = preview.text_preview(p)
        self.assertEqual(r["lines"][0], "    indented")
        self.assertEqual(len(r["lines"][1]), 400)
        self.assertTrue(r["truncated"])

    def test_truncation_by_lines_and_bytes(self):
        p = self.p("big.txt", "\n".join("line%d" % i for i in range(500)))
        r = preview.text_preview(p, max_bytes=65536, max_lines=10)
        self.assertEqual(len(r["lines"]), 10)
        self.assertTrue(r["truncated"])

        p2 = self.p("big2.txt", "a" * 100)
        r2 = preview.text_preview(p2, max_bytes=10, max_lines=400)
        self.assertTrue(r2["truncated"])
        self.assertTrue(len(r2["lines"]) >= 1)


class PreviewMarks(unittest.TestCase):
    def test_marks_two_sessions_relative_and_absolute_and_overlap(self):
        root = "/proj"
        target = "/proj/src/a.py"
        evs = [
            {"kind": "write", "phase": "start", "id": "w1", "session": "s1",
             "target": "src/a.py", "data": {"root": root}},
            {"kind": "write", "phase": "end", "id": "w1", "session": "s1", "exit": 0,
             "data": {"diff": "@@ -1,0 +1,3 @@\n+one\n+two\n+three\n"}},
            {"kind": "write", "phase": "start", "id": "w2", "session": "s2",
             "target": target, "data": {}},
            {"kind": "write", "phase": "end", "id": "w2", "session": "s2", "exit": 0,
             "data": {"diff": "@@ -2,0 +2,2 @@\n+TWO\n+THREE\n"}},
            # failed write ignored
            {"kind": "write", "phase": "start", "id": "w3", "session": "s3",
             "target": target, "data": {}},
            {"kind": "write", "phase": "end", "id": "w3", "session": "s3", "exit": 1,
             "data": {"diff": "@@ -1,0 +1,1 @@\n+bad\n"}},
            # relative without root skipped
            {"kind": "write", "phase": "start", "id": "w4", "session": "s4",
             "target": "src/a.py", "data": {}},
            {"kind": "write", "phase": "end", "id": "w4", "session": "s4", "exit": 0,
             "data": {"diff": "@@ -1,0 +1,1 @@\n+nope\n"}},
        ]
        m = preview.marks(target, evs)
        # line 1 owned by s1, lines 2-3 overwritten by s2
        self.assertEqual(m, [
            {"session": "s1", "lines": [1]},
            {"session": "s2", "lines": [2, 3]},
        ])

    def test_marks_use_the_absolute_path_a_write_recorded(self):
        # an agent started without a project folder: no root, its target is relative to its working folder
        evs = [{"kind": "write", "phase": "start", "id": "w1", "session": "s1", "target": "hello.py", "data": {"root": None}},
               {"kind": "write", "phase": "end", "id": "w1", "session": "s1", "exit": 0,
                "data": {"diff": "@@ -0,0 +1 @@\n+print(1)", "path": "/work/hello.py"}}]
        self.assertEqual(preview.marks("/work/hello.py", evs), [{"session": "s1", "lines": [1]}])
        self.assertEqual(preview.marks("/other/hello.py", evs), [])

    def test_marks_ignores_malformed_diff(self):
        target = "/proj/x.txt"
        evs = [
            {"kind": "write", "phase": "start", "id": "w1", "session": "s1",
             "target": target, "data": {}},
            {"kind": "write", "phase": "end", "id": "w1", "session": "s1", "exit": 0,
             "data": {"diff": "not a diff at all\n+but weird"}},
        ]
        self.assertEqual(preview.marks(target, evs), [])

    def test_marks_uses_last_writer_for_same_line(self):
        target = "/p/f.py"
        evs = [
            {"kind": "write", "phase": "start", "id": "a", "session": "sa", "target": target, "data": {}},
            {"kind": "write", "phase": "end", "id": "a", "session": "sa", "exit": 0,
             "data": {"diff": "@@ -0,0 +1,2 @@\n+A\n+B\n"}},
            {"kind": "write", "phase": "start", "id": "b", "session": "sb", "target": target, "data": {}},
            {"kind": "write", "phase": "end", "id": "b", "session": "sb", "exit": 0,
             "data": {"diff": "@@ -1,0 +1,1 @@\n+A2\n"}},
        ]
        # sa added 1,2 then sb added 1 (so line 1 now belongs to sb, line 2 still sa)
        self.assertEqual(preview.marks(target, evs), [
            {"session": "sa", "lines": [2]},
            {"session": "sb", "lines": [1]},
        ])


class PreviewCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        os.environ["GLANCE_STATE"] = os.path.join(self.tmp.name, "state")

    def tearDown(self):
        self.tmp.cleanup()

    def p(self, name, data=b"x"):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_refuses_directory(self):
        d = self.root / "adir"
        d.mkdir()
        with self.assertRaises(tools.ToolError):
            preview.check(str(d))

    def test_refuses_protected_path(self):
        home = self.root / "home"
        ssh = home / ".ssh"
        ssh.mkdir(parents=True)
        secret = ssh / "id_rsa"
        secret.write_bytes(b"SECRET")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            with self.assertRaises(tools.ToolError):
                preview.check(str(secret))

    def test_refuses_symlink_to_protected_file(self):
        home = self.root / "home2"
        ssh = home / ".ssh"
        ssh.mkdir(parents=True)
        secret = ssh / "id"
        secret.write_bytes(b"SECRET")
        link = self.root / "link.txt"
        link.symlink_to(secret)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            with self.assertRaises(tools.ToolError):
                preview.check(str(link))

    def test_refuses_network_mount(self):
        f = self.p("mnt/file.txt", b"data")
        mount = str(self.root / "mnt")
        with mock.patch("glance.tools.net_mounts", return_value={mount}):
            with self.assertRaises(tools.ToolError):
                preview.check(str(f))

    def test_refuses_file_inside_network_mount_via_realpath(self):
        real_dir = self.root / "real"
        real_dir.mkdir()
        f = real_dir / "file.txt"
        f.write_bytes(b"data")
        link = self.root / "linkdir"
        link.symlink_to(real_dir)
        with mock.patch("glance.tools.net_mounts", return_value={str(real_dir)}):
            with self.assertRaises(tools.ToolError):
                preview.check(str(link / "file.txt"))

    def test_allows_regular_file(self):
        f = self.p("ok.txt", b"hello")
        real = preview.check(str(f))
        self.assertEqual(real, os.path.realpath(str(f)))

    def test_refuses_large_file(self):
        f = self.p("big.bin", b"x")
        with mock.patch("os.path.getsize", return_value=preview.MAX_SIZE + 1):
            with mock.patch("os.path.isfile", return_value=True):
                with self.assertRaises(tools.ToolError):
                    preview.check(str(f))


class PreviewThumbnail(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.state = self.root / "state"
        os.environ["GLANCE_STATE"] = str(self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def p(self, name, data=b"x"):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            p.write_bytes(data.encode())
        else:
            p.write_bytes(data)
        return str(p)

    def test_thumbnail_caches_and_reuses(self):
        img = self.p("pic.png", b"\x89PNG fake")
        calls = []

        def fake_run(cmd, stdin=None, stdout=None, stderr=None, timeout=None):
            calls.append(cmd)
            # create output file (last arg is png:<out> for magick image case)
            out = cmd[-1]
            if out.startswith("png:"):
                out = out[4:]
            pathlib.Path(out).write_bytes(b"PNGOUT")
            return mock.Mock(returncode=0, stderr=b"")

        with mock.patch("glance.preview.subprocess.run", side_effect=fake_run) as run:
            out1 = preview.thumbnail(img, max_px=200)
            self.assertTrue(out1.endswith(".png"))
            self.assertTrue(os.path.exists(out1))
            self.assertEqual(os.path.getsize(out1), 6)
            self.assertEqual(run.call_count, 1)
            cmd = calls[0]
            self.assertEqual(cmd[0], "magick")
            self.assertIn(img + "[0]", cmd)
            self.assertIn("-thumbnail", cmd)
            self.assertIn("200x200>", cmd)

            out2 = preview.thumbnail(img, max_px=200)
            self.assertEqual(out1, out2)
            self.assertEqual(run.call_count, 1)  # reused cache

    def test_thumbnail_missing_binary_raises_toolerror(self):
        img = self.p("pic.jpg", b"\xff\xd8fake")
        with mock.patch("glance.preview.subprocess.run", side_effect=FileNotFoundError("magick")):
            with self.assertRaises(tools.ToolError) as ctx:
                preview.thumbnail(img)
            self.assertIn("missing", str(ctx.exception).lower())

    def test_thumbnail_failure_raises_toolerror(self):
        img = self.p("pic.webp", b"fake")
        def fake_run(cmd, stdin=None, stdout=None, stderr=None, timeout=None):
            return mock.Mock(returncode=1, stderr=b"boom")
        with mock.patch("glance.preview.subprocess.run", side_effect=fake_run):
            with self.assertRaises(tools.ToolError):
                preview.thumbnail(img)

    def test_pdf_uses_pdftoppm(self):
        pdf = self.p("doc.pdf", b"%PDF-1.4 fake")
        calls = []
        def fake_run(cmd, stdin=None, stdout=None, stderr=None, timeout=None):
            calls.append(cmd)
            # pdftoppm writes base + .png
            base = cmd[-1]
            pathlib.Path(base + ".png").write_bytes(b"png")
            return mock.Mock(returncode=0, stderr=b"")
        with mock.patch("glance.preview.subprocess.run", side_effect=fake_run):
            out = preview.thumbnail(pdf, max_px=400)
            self.assertTrue(os.path.exists(out))
        cmd = calls[0]
        self.assertEqual(cmd[0], "pdftoppm")
        self.assertIn("-scale-to", cmd)
        self.assertIn("400", cmd)
        self.assertIn("-singlefile", cmd)

    def test_video_falls_back_to_ss0(self):
        vid = self.p("v.mp4", b"fakevideo")
        calls = []
        def fake_run(cmd, stdin=None, stdout=None, stderr=None, timeout=None):
            calls.append(cmd)
            if len(calls) == 1:
                return mock.Mock(returncode=1, stderr=b"no frame")
            # second succeeds
            out = cmd[-1]
            pathlib.Path(out).write_bytes(b"png")
            return mock.Mock(returncode=0, stderr=b"")
        with mock.patch("glance.preview.subprocess.run", side_effect=fake_run):
            out = preview.thumbnail(vid, max_px=320)
            self.assertTrue(os.path.exists(out))
        self.assertEqual(len(calls), 2)
        self.assertIn("-ss", calls[0])
        self.assertIn("3", calls[0])
        self.assertIn("0", calls[1])

    def test_svg_adds_background_none(self):
        svg = self.p("i.svg", b"<svg></svg>")
        calls = []
        def fake_run(cmd, stdin=None, stdout=None, stderr=None, timeout=None):
            calls.append(cmd)
            out = cmd[-1][4:] if cmd[-1].startswith("png:") else cmd[-1]
            pathlib.Path(out).write_bytes(b"png")
            return mock.Mock(returncode=0, stderr=b"")
        with mock.patch("glance.preview.subprocess.run", side_effect=fake_run):
            preview.thumbnail(svg)
        cmd = calls[0]
        self.assertIn("-background", cmd)
        self.assertIn("none", cmd)

    def test_audio_uses_showwavespic(self):
        aud = self.p("a.mp3", b"fake")
        calls = []
        def fake_run(cmd, stdin=None, stdout=None, stderr=None, timeout=None):
            calls.append(cmd)
            out = cmd[-1]
            pathlib.Path(out).write_bytes(b"png")
            return mock.Mock(returncode=0, stderr=b"")
        with mock.patch("glance.preview.subprocess.run", side_effect=fake_run):
            preview.thumbnail(aud, max_px=800)
        cmd = calls[0]
        self.assertEqual(cmd[0], "ffmpeg")
        joined = " ".join(cmd)
        self.assertIn("showwavespic", joined)
        self.assertIn("800x200", joined)

    def test_font_uses_magick_annotate(self):
        font = self.p("f.ttf", b"fakefont")
        calls = []
        def fake_run(cmd, stdin=None, stdout=None, stderr=None, timeout=None):
            calls.append(cmd)
            out = cmd[-1]
            pathlib.Path(out).write_bytes(b"png")
            return mock.Mock(returncode=0, stderr=b"")
        with mock.patch("glance.preview.subprocess.run", side_effect=fake_run):
            preview.thumbnail(font, max_px=600)
        cmd = calls[0]
        self.assertEqual(cmd[0], "magick")
        self.assertIn("-font", cmd)
        self.assertIn(font, cmd)
        self.assertIn("Aa Bb Cc 123", cmd)


class PreviewRawOk(unittest.TestCase):
    def test_raw_ok(self):
        self.assertTrue(preview.raw_ok("x.png"))
        self.assertTrue(preview.raw_ok("x.jpg"))
        self.assertFalse(preview.raw_ok("x.svg"))
        self.assertFalse(preview.raw_ok("x.pdf"))
        self.assertFalse(preview.raw_ok("x.txt"))


class PreviewRealImage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        os.environ["GLANCE_STATE"] = str(self.root / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def test_real_image_thumbnail_if_magick_exists(self):
        import shutil
        magick = shutil.which("magick")
        if not magick:
            self.skipTest("magick not installed")
        # make a tiny real image using magick
        src = self.root / "in.png"
        proc = subprocess.run([magick, "-size", "10x10", "xc:red", str(src)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode != 0 or not src.exists():
            self.skipTest("magick could not create test image")
        out = preview.thumbnail(str(src), max_px=64)
        self.assertTrue(os.path.exists(out))
        self.assertGreater(os.path.getsize(out), 0)
        # cache reuse
        out2 = preview.thumbnail(str(src), max_px=64)
        self.assertEqual(out, out2)


if __name__ == "__main__":
    unittest.main()
