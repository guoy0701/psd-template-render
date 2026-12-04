"""python -m unittest discover -s tests -v   (offline, ~20 s)"""
import base64
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import make_samples  # noqa: E402
from engine import Template, diff, fit_image  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="psdtr_"))
S = make_samples.build(TMP / "samples")
MARKS = json.loads((S / "marks.json").read_text(encoding="utf-8"))
REPS = json.loads((S / "replacements.json").read_text(encoding="utf-8"))
NAMES = list(make_samples.SAMPLES)
MAX_DIFF_PCT = 1.5  # % of pixels whose max channel error > 16/255


def load(name, cache=None):
    return Template(S / f"{name}.psd", marks=MARKS[name], cache_dir=cache)


def ids(t):
    return {l.name: k for k, l in t.layers.items()}


class EngineTest(unittest.TestCase):
    def test_rerender_matches_merged(self):
        for n in NAMES:
            with self.subTest(n):
                im, warns = load(n).render()
                pct, mean, _ = diff(Image.open(S / f"{n}_merged.png"), im)
                self.assertLess(pct, MAX_DIFF_PCT, f"{n}: {pct:.3f}%")
                self.assertLess(mean, 1.0)
                self.assertEqual(warns, [])

    def test_cache_equals_live(self):
        for n in NAMES:
            t = load(n, cache=TMP / "cache" / n)
            self.assertGreaterEqual(t.prerender(), 1)
            a, _ = t.render(use_cache=True)
            b, _ = load(n).render(use_cache=False)
            self.assertLess(diff(a, b, tol=2)[0], 0.01, n)
            self.assertTrue(any((TMP / "cache" / n).glob("run*.png")))

    def test_layer_info(self):
        info = load("poster_sale").info()
        by = {l["name"]: l for l in info["layers"]}
        self.assertEqual(by["替换图_主图"]["role"], "image")
        self.assertEqual(by["替换图_主图"]["frame"]["w"], 580)
        self.assertTrue(by["替换图_主图"]["has_mask"])
        t = by["标题"]["text"]
        self.assertEqual((t["font"], t["size"], t["justify"]), ("NotoSansSC-Black", 84, "center"))
        self.assertEqual(sorted(by["标题"]["effects"]), ["DropShadow", "GradientOverlay", "Stroke"])
        self.assertEqual(by["光斑"]["blend_mode"], "SCREEN")
        self.assertEqual(by["底部说明"]["role"], "fixed")  # admin mark overrides the type-layer guess
        card = {l["name"]: l for l in load("event_card").info()["layers"]}
        self.assertTrue(card["替换图_头像"]["clipping"])
        self.assertEqual(card["主题"]["text"]["font"], "NotoSerifSC-Bold")
        box = {l["name"]: l for l in load("product_main").info()["layers"]}["卖点文案"]["text"]["box"]
        self.assertEqual(box, [660.0, 130.0])

    def test_replace_changes_only_dynamic_regions(self):
        t = load("poster_sale")
        i = ids(t)
        orig, _ = t.render()
        new, warns = t.render(images={i["替换图_主图"]: Image.open(S / "rep_food.png")},
                              texts={i["价格"]: "¥99"})
        self.assertEqual(new.size, orig.size)
        frame = (100, 340, 640, 730)
        self.assertGreater(diff(orig.crop(frame), new.crop(frame))[0], 50)
        for box in [(0, 0, 60, 60), (0, 1000, 750, 1100), (60, 100, 700, 280)]:  # bg, footer, title untouched
            self.assertLess(diff(orig.crop(box), new.crop(box), tol=2)[0], 0.01, box)

    def test_mask_and_clipping_respected(self):
        t = load("event_card")
        i = ids(t)
        red = Image.new("RGB", (500, 500), (255, 0, 0))
        im, _ = t.render(images={i["替换图_头像"]: red})
        self.assertEqual(im.getpixel((240, 304))[:3], (255, 0, 0))   # centre of the circle
        self.assertNotEqual(im.getpixel((96, 160))[:3], (255, 0, 0))  # square corner clipped away
        t = load("poster_sale")
        i = ids(t)
        im, _ = t.render(images={ids(t)["替换图_主图"]: red})
        self.assertEqual(im.getpixel((375, 535))[:3], (255, 0, 0))
        self.assertNotEqual(im.getpixel((86, 321))[:3], (255, 0, 0))   # rounded-mask corner

    def test_text_shrink_and_wrap(self):
        t = load("poster_sale")
        k = ids(t)["标题"]
        _im, warns = t.render(texts={k: "这是一个非常非常长的标题文字用于测试自动缩小"})
        self.assertTrue(any("自动缩小" in w for w in warns))
        p = load("product_main")
        k = ids(p)["卖点文案"]
        im, warns = p.render(texts={k: "很长的卖点" * 30})
        a = im.crop((40, 600, 760, 770))
        self.assertTrue(any("自动缩小" in w for w in warns))
        # nothing drawn outside the box column on the right
        self.assertLess(diff(load("product_main").render()[0].crop((735, 600, 760, 770)),
                             im.crop((735, 600, 760, 770)), tol=8)[0], 0.5)
        self.assertEqual(a.size, (720, 170))

    def test_text_color_override(self):
        t = load("event_card")
        k = ids(t)["头衔"]
        im, _ = t.render(texts={k: {"text": "■■■■", "color": "#ff0000", "fit": "none"}})
        px = [im.getpixel((x, 310))[:3] for x in range(455, 560)]
        self.assertIn((255, 0, 0), px)

    def test_fit_image(self):
        src = Image.new("RGB", (1600, 900))
        src.paste((255, 0, 0), (0, 0, 800, 900))
        self.assertEqual(fit_image(src, 300, 300).size, (300, 300))
        self.assertEqual(fit_image(src, 300, 300, focus=(0.0, 0.5)).getpixel((250, 150))[:3], (255, 0, 0))
        self.assertEqual(fit_image(src, 300, 300, focus=(1.0, 0.5)).getpixel((100, 150))[:3], (0, 0, 0))
        self.assertEqual(fit_image(src, 300, 300, focus=(1.0, 0.5)).getpixel((20, 150))[:3], (255, 0, 0))
        c = fit_image(src, 300, 300, "contain")
        self.assertEqual(c.getpixel((150, 5))[3], 0)

    def test_mark_validation(self):
        t = load("poster_sale")
        i = ids(t)
        with self.assertRaises(ValueError):
            t.set_marks({i["背景"]: "text"})
        with self.assertRaises(KeyError):
            t.set_marks({"999999": "image"})
        with self.assertRaises(ValueError):
            t.render(images={i["背景"]: Image.new("RGB", (9, 9))})


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["DATA_DIR"] = str(TMP / "data")
        import server
        server.DATA = TMP / "data"
        server.STORE = server.Store(server.DATA)
        server.API_KEY = "k123"
        cls.server = server
        cls.srv = server.make_server("127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def req(self, path, data=None, ctype="application/json", key="k123", raw=False):
        h = {"X-Api-Key": key} if key else {}
        if data is not None:
            h["Content-Type"] = ctype
            if not isinstance(data, bytes):
                data = json.dumps(data).encode()
        r = urllib.request.Request(self.base + path, data=data, headers=h, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                body = resp.read()
                return resp.status, (body if raw else json.loads(body)), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), e.headers

    def test_full_flow(self):
        psd = (S / "poster_sale.psd").read_bytes()
        code, info, _ = self.req("/api/templates", psd, "application/octet-stream")
        self.assertEqual(code, 200)
        tid = info["id"]
        by = {l["name"]: l["id"] for l in info["layers"]}
        marks = {k: v["role"] for k, v in MARKS["poster_sale"].items()}  # layer ids survive the upload
        code, info2, _ = self.req(f"/api/templates/{tid}/marks", {"layers": marks})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(info2["prerendered_runs"], 1)
        img = base64.b64encode((S / "rep_food.png").read_bytes()).decode()
        body = {"images": {by["替换图_主图"]: {"data": img, "fit": "cover"}}, "texts": {by["标题"]: "接口测试标题"}}
        code, png, hdr = self.req(f"/api/templates/{tid}/render", body, raw=True)
        self.assertEqual(code, 200)
        self.assertEqual(hdr["Content-Type"], "image/png")
        self.assertEqual(Image.open(io.BytesIO(png)).size, (750, 1100))
        body["return"], body["format"] = "base64", "jpg"
        code, js, _ = self.req(f"/api/templates/{tid}/render", body)
        self.assertEqual(js["content_type"], "image/jpeg")
        self.assertEqual(Image.open(io.BytesIO(base64.b64decode(js["image"]))).format, "JPEG")
        code, prev, _ = self.req(f"/api/templates/{tid}/preview.png", raw=True)
        self.assertEqual(Image.open(io.BytesIO(prev)).size, (750, 1100))
        # marks survive a restart (new store reads marks.json)
        self.server.STORE = self.server.Store(self.server.DATA)
        code, info3, _ = self.req(f"/api/templates/{tid}")
        self.assertEqual({l["id"]: l["role"] for l in info3["layers"]}[by["底部说明"]], "fixed")

    def test_multipart_upload(self):
        b = "----xyz"
        body = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.psd\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n").encode() + (S / "event_card.psd").read_bytes() + \
            f"\r\n--{b}--\r\n".encode()
        code, info, _ = self.req("/api/templates", body, f"multipart/form-data; boundary={b}")
        self.assertEqual(code, 200, info)
        self.assertEqual((info["width"], info["height"]), (1080, 608))

    def test_errors(self):
        self.assertEqual(self.req("/api/templates/0123456789abcdef")[0], 404)
        self.assertEqual(self.req("/api/templates/../../etc")[0], 404)
        self.assertEqual(self.req("/api/templates", b"hello", "application/octet-stream")[0], 400)
        self.assertEqual(self.req("/api/templates/0123456789abcdef", key="bad")[0], 401)
        code, info, _ = self.req("/api/templates", (S / "event_card.psd").read_bytes(), "application/octet-stream")
        bg = {l["name"]: l["id"] for l in info["layers"]}["背景"]
        code, err, _ = self.req(f"/api/templates/{info['id']}/render", {"texts": {bg: "x"}})
        self.assertEqual(code, 400)
        code, err, _ = self.req(f"/api/templates/{info['id']}/render", {"images": {bg: "not-base64!!"}})
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
