"""Synthesise layered sample PSDs + replacement images (all procedural, no third-party artwork).

    python make_samples.py [outdir]      # default: samples/

Each PSD gets a merged image painted by an independent reference painter written here
with plain Pillow ops (geometric strokes, Pillow's FreeType stroker, ImageChops blends).
That merged image plays the role of "what Photoshop saved"; engine.py never reads this
code, it only reads layers + layer-style descriptors back from the PSD and re-composites.
"""
from __future__ import annotations

import json
import math
import random
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter
from psd_tools import PSDImage
from psd_tools.constants import BlendMode, Tag

import psdsynth
from fonts import get_font

BM = {"normal": BlendMode.NORMAL, "multiply": BlendMode.MULTIPLY, "screen": BlendMode.SCREEN,
      "overlay": BlendMode.OVERLAY}


# ---------------------------------------------------------------- procedural art
def vgrad(w, h, top, bottom):
    im = Image.new("RGB", (1, h))
    for y in range(h):
        t = y / max(1, h - 1)
        im.putpixel((0, y), tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)))
    return im.resize((w, h))


def hgrad(w, h, left, right):
    return vgrad(h, w, left, right).transpose(Image.Transpose.ROTATE_90).transpose(Image.Transpose.FLIP_TOP_BOTTOM)


def landscape(w, h, seed=1, sky=((70, 130, 220), (250, 200, 160))):
    rnd = random.Random(seed)
    im = vgrad(w, h, *sky)
    d = ImageDraw.Draw(im)
    r = h * 0.12
    cx, cy = w * rnd.uniform(0.6, 0.8), h * 0.35
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 240, 200))
    for k, col in enumerate([(90, 140, 110), (60, 110, 85), (40, 80, 60)]):
        base = h * (0.55 + 0.13 * k)
        pts = [(0, h)]
        for x in range(0, w + 40, 40):
            pts.append((x, base - math.sin(x / w * math.pi * (2 + k) + seed) * h * 0.06 - rnd.uniform(0, h * 0.02)))
        pts.append((w, h))
        d.polygon(pts, fill=col)
    return im.convert("RGBA")


def product(w, h, body=(40, 40, 48), accent=(255, 120, 60)):
    im = Image.new("RGBA", (w, h), (236, 240, 246, 255))
    d = ImageDraw.Draw(im)
    bw, bh = w * 0.56, h * 0.42
    x0, y0 = (w - bw) / 2, (h - bh) / 2
    d.rounded_rectangle([x0 + 12, y0 + 18, x0 + bw + 12, y0 + bh + 18], radius=bh * 0.3, fill=(200, 205, 214))
    d.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], radius=bh * 0.3, fill=body)
    d.rounded_rectangle([x0 + bw * 0.08, y0 + bh * 0.1, x0 + bw * 0.92, y0 + bh * 0.3], radius=bh * 0.1,
                        fill=tuple(min(255, c + 40) for c in body))
    d.ellipse([w / 2 - bh * 0.07, y0 + bh * 0.62, w / 2 + bh * 0.07, y0 + bh * 0.76], fill=accent)
    return im


def avatar(w, h, bg=(120, 170, 230), skin=(240, 200, 170), shirt=(50, 60, 90)):
    im = Image.new("RGBA", (w, h), bg + (255,))
    d = ImageDraw.Draw(im)
    d.ellipse([w * 0.18, h * 0.66, w * 0.82, h * 1.3], fill=shirt)
    d.ellipse([w * 0.33, h * 0.2, w * 0.67, h * 0.62], fill=skin)
    d.chord([w * 0.31, h * 0.16, w * 0.69, h * 0.5], 180, 360, fill=(60, 40, 30))
    return im


# ---------------------------------------------------------------- reference painter
class Ref:
    def __init__(self, w, h):
        self.w, self.h = w, h
        self.c = Image.new("RGB", (w, h), (255, 255, 255))

    def full(self, img, x, y):
        out = Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0))
        out.paste(img, (x, y))
        return out

    def paint(self, color, alpha, blend="normal"):
        color = color.convert("RGB") if color.mode != "RGB" else color
        if blend == "multiply":
            color = ImageChops.multiply(self.c, color)
        elif blend == "screen":
            color = ImageChops.screen(self.c, color)
        elif blend == "overlay":
            color = ImageChops.overlay(self.c, color)
        self.c = Image.composite(color, self.c, alpha)

    @staticmethod
    def scale(alpha, k):
        return alpha.point(lambda v: int(round(v * k))) if k < 1 else alpha

    def styled(self, color, A, *, S=None, stroke_color=None, shadow=None, glow=None, gradient=None,
               blend="normal", opacity=1.0, mask=None):
        """Paint one layer with styles. A: fill alpha, S: outside-stroke alpha (includes fill)."""
        def m(a):
            a = self.scale(a, opacity)
            return ImageChops.multiply(a, mask) if mask is not None else a
        src = S if S is not None else A
        if shadow:
            sa = src.filter(ImageFilter.GaussianBlur(shadow["size"] / 2))
            ang = math.radians(shadow["angle"])
            dx, dy = round(-math.cos(ang) * shadow["distance"]), round(math.sin(ang) * shadow["distance"])
            sa = ImageChops.offset(sa, dx, dy)
            self.paint(Image.new("RGB", sa.size, shadow.get("color", (0, 0, 0))),
                       m(self.scale(sa, shadow.get("opacity", 75) / 100)), shadow.get("blend", "multiply"))
        if glow:
            ga = src.filter(ImageFilter.GaussianBlur(glow["size"] / 2))
            self.paint(Image.new("RGB", ga.size, glow["color"]), m(self.scale(ga, glow.get("opacity", 75) / 100)),
                       glow.get("blend", "screen"))
        if S is not None:
            self.paint(Image.new("RGB", S.size, stroke_color), m(S))
        if gradient:
            color = gradient_image(A.getbbox(), gradient, (self.w, self.h))
        self.paint(color, m(A), blend)


def gradient_image(bbox, g, size):
    """Linear gradient across bbox at PS angle (90 = first stop at bottom)."""
    l, t, r, b = bbox
    W, H = size
    ang = math.radians(g.get("angle", 90))
    dx, dy = math.cos(ang), -math.sin(ang)
    ext = abs((r - l) * dx) + abs((b - t) * dy)
    cx, cy = (l + r) / 2, (t + b) / 2
    im = Image.new("RGB", (W, H))
    px = im.load()
    stops = g["stops"]
    for y in range(t, b):
        for x in range(l, r):
            u = ((x + 0.5 - cx) * dx + (y + 0.5 - cy) * dy) / ext + 0.5
            u = min(1.0, max(0.0, u))
            for i in range(len(stops) - 1):
                (l0, c0), (l1, c1) = stops[i], stops[i + 1]
                if u <= l1 or i == len(stops) - 2:
                    k = 0 if l1 == l0 else min(1, max(0, (u - l0) / (l1 - l0)))
                    px[x, y] = tuple(int(round(c0[j] + (c1[j] - c0[j]) * k)) for j in range(3))
                    break
    return im


def text_alpha(spec, size, stroke=0):
    """Reference text rasteriser (independent of engine.py's layout code)."""
    font, _ = get_font(spec["font"], spec["size"])
    A = Image.new("L", size, 0)
    d = ImageDraw.Draw(A)
    lead = spec.get("leading") or spec["size"] * 1.2
    lines = spec["text"].split("\n")
    just = spec.get("justify", "left")
    if spec.get("box"):
        bw, _bh = spec["box"]
        x = spec["x"] + {"left": 0, "center": bw / 2, "right": bw}[just]
        y0 = spec["y"] + font.getmetrics()[0]
    else:
        x, y0 = spec["x"], spec["y"]
    anchor = {"left": "ls", "center": "ms", "right": "rs"}[just]
    for i, line in enumerate(lines):
        d.text((x, y0 + i * lead), line, font=font, fill=255, anchor=anchor, stroke_width=stroke)
    return A


# ---------------------------------------------------------------- PSD builder
class Builder:
    def __init__(self, w, h):
        self.psd = PSDImage.new("RGBA", (w, h), color=(255, 255, 255, 255))
        self.ref = Ref(w, h)
        self.w, self.h = w, h
        self.marks = {}
        self.next_id = 100

    def _layer(self, parent, name, img, x, y, blend="normal", opacity=255):
        L = (parent or self.psd).create_pixel_layer(img, name="L", top=y, left=x, opacity=opacity,
                                                     blend_mode=BM[blend])
        L.name = name
        if L.has_mask():  # frompil() turns the alpha into a user mask; keep alpha as transparency only
            L.remove_mask()
        self.next_id += 1
        L._record.tagged_blocks.set_data(Tag.LAYER_ID, self.next_id)
        return L

    def pixel(self, name, img, x, y, *, blend="normal", opacity=255, parent=None, mask=None, paint=True,
              shadow=None, stroke=None, role="fixed"):
        """mask: L image same size as img (stored as layer mask)."""
        L = self._layer(parent, name, img, x, y, blend, opacity)
        if mask is not None:
            L.create_mask(mask, top=y, left=x)
        if shadow or stroke:
            psdsynth.set_effects(L, shadow=shadow, stroke=stroke and {"size": stroke["size"], "color": stroke["color"]})
        self.marks[name] = role
        if paint:
            full = self.ref.full(img, x, y)
            A = full.getchannel("A")
            if mask is not None:
                fm = Image.new("L", (self.w, self.h), 0)
                fm.paste(mask, (x, y))
                A = ImageChops.multiply(A, fm)
            S = stroke.get("alpha") if stroke else None
            self.ref.styled(full, A, S=S, stroke_color=stroke and stroke["color"], shadow=shadow, blend=blend,
                            opacity=opacity / 255)
        return L

    def text(self, name, spec, *, shadow=None, stroke=None, gradient=None, glow=None, opacity=255, role="text"):
        A = text_alpha(spec, (self.w, self.h))
        bbox = A.getbbox()
        color = Image.new("RGB", (self.w, self.h), spec["color"])
        rgba = Image.merge("RGBA", (*color.split(), A)).crop(bbox)
        L = self._layer(None, name, rgba, bbox[0], bbox[1], "normal", opacity)
        psdsynth.set_text(L, spec["text"], font=spec["font"], size=spec["size"], color=spec["color"], x=spec["x"],
                          y=spec["y"], justify=spec.get("justify", "left"), box=spec.get("box"),
                          leading=spec.get("leading"))
        if shadow or stroke or gradient or glow:
            psdsynth.set_effects(L, shadow=shadow, stroke=stroke, gradient=gradient, glow=glow)
        S = text_alpha(spec, (self.w, self.h), stroke=stroke["size"]) if stroke else None
        self.ref.styled(color, A, S=S, stroke_color=stroke and stroke["color"], shadow=shadow, glow=glow,
                        gradient=gradient, opacity=opacity / 255)
        self.marks[name] = role
        return L

    def save(self, path):
        psdsynth.set_merged_image(self.psd, self.ref.c)
        self.psd.save(path)
        ids = {l.name: l.layer_id for l in PSDImage.open(path).descendants()}
        return {str(ids[n]): {"role": r} for n, r in self.marks.items() if n in ids}


def rounded_mask(w, h, r, feather=0):
    m = Image.new("L", (w, h), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, w - 1, h - 1], radius=r, fill=255)
    return m.filter(ImageFilter.GaussianBlur(feather)) if feather else m


def ellipse_mask(w, h, inset, feather):
    m = Image.new("L", (w, h), 0)
    ImageDraw.Draw(m).ellipse([inset, inset, w - inset, h - inset], fill=255)
    return m.filter(ImageFilter.GaussianBlur(feather))


# ---------------------------------------------------------------- templates
def poster(out: Path):
    W, H = 750, 1100
    b = Builder(W, H)
    b.pixel("背景", vgrad(W, H, (180, 20, 40), (250, 120, 50)).convert("RGBA"), 0, 0)
    grp = b.psd.create_group(name="G")
    grp.name = "装饰"
    b.next_id += 1
    grp._record.tagged_blocks.set_data(Tag.LAYER_ID, b.next_id)
    spots = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(spots)
    rnd = random.Random(7)
    for _ in range(14):
        r = rnd.randint(20, 90)
        x, y = rnd.randint(0, W), rnd.randint(0, H)
        d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 220, 120, rnd.randint(90, 200)))
    spots = spots.filter(ImageFilter.GaussianBlur(6))
    b.pixel("光斑", spots, 0, 0, blend="screen", opacity=180, parent=grp)
    stripes = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(stripes)
    for k in range(-H, W, 36):
        d.line([(k, 0), (k + H, H)], fill=(200, 200, 200, 255), width=10)
    b.pixel("斜纹", stripes, 0, 0, blend="multiply", opacity=60, parent=grp)
    frame = Image.new("RGBA", (620, 470), (0, 0, 0, 0))
    ImageDraw.Draw(frame).rounded_rectangle([0, 0, 619, 469], radius=30, fill=(255, 255, 255, 255))
    b.pixel("主图框", frame, 65, 300, shadow={"angle": 120, "distance": 10, "size": 18, "opacity": 45})
    ph = landscape(580, 430, seed=3)
    b.pixel("替换图_主图", ph, 85, 320, mask=rounded_mask(580, 430, 22), role="image")
    badge = Image.new("RGBA", (130, 130), (0, 0, 0, 0))
    bd = ImageDraw.Draw(badge)
    bd.ellipse([0, 0, 129, 129], fill=(255, 210, 0, 255))
    f, _ = get_font("NotoSansSC-Black", 34)
    bd.text((65, 65), "爆款", font=f, fill=(170, 20, 30, 255), anchor="mm")
    b.pixel("角标", badge.rotate(-12, resample=Image.Resampling.BICUBIC), 590, 255)
    b.text("标题", {"text": "双十二 限时特惠", "font": "NotoSansSC-Black", "size": 84, "color": (255, 255, 255),
                  "x": 375, "y": 190, "justify": "center"},
           stroke={"size": 5, "color": (120, 0, 20)},
           gradient={"angle": 90, "stops": [(0.0, (255, 200, 40)), (1.0, (255, 255, 230))]},
           shadow={"angle": 120, "distance": 7, "size": 10, "opacity": 60})
    b.text("副标题", {"text": "全场满 300 减 50 · 仅限三天", "font": "NotoSansSC-Medium", "size": 34,
                   "color": (255, 240, 200), "x": 375, "y": 256, "justify": "center"},
           shadow={"angle": 90, "distance": 3, "size": 6, "opacity": 50})
    cap = Image.new("RGBA", (420, 140), (0, 0, 0, 0))
    ImageDraw.Draw(cap).rounded_rectangle([0, 0, 419, 139], radius=70, fill=(110, 60, 60, 255))
    b.pixel("价格底", cap, 165, 830, blend="multiply")
    b.text("价格", {"text": "¥199", "font": "NotoSansSC-Bold", "size": 100, "color": (255, 225, 60), "x": 375,
                  "y": 936, "justify": "center"}, stroke={"size": 3, "color": (255, 255, 255)})
    b.text("底部说明", {"text": "活动时间 12.10—12.12 · 图片仅供参考", "font": "NotoSansSC-Regular", "size": 22,
                    "color": (255, 255, 255), "x": 375, "y": 1062, "justify": "center"}, opacity=204, role="fixed")
    return b.save(out)


def product_main(out: Path):
    W, H = 800, 800
    b = Builder(W, H)
    b.pixel("背景", vgrad(W, H, (255, 255, 255), (214, 228, 245)).convert("RGBA"), 0, 0)
    b.pixel("替换图_商品", product(600, 520), 100, 130, mask=ellipse_mask(600, 520, 10, 22), role="image")
    box = Image.new("RGBA", (720, 170), (0, 0, 0, 0))
    ImageDraw.Draw(box).rounded_rectangle([0, 0, 719, 169], radius=24, fill=(255, 255, 255, 255))
    b.pixel("卖点框", box, 40, 600, opacity=217)
    b.text("卖点文案", {"text": "轻薄机身 · 30 小时长续航\n支持快充，充 10 分钟用一天", "font": "NotoSansSC-Regular",
                    "size": 34, "color": (40, 44, 52), "x": 70, "y": 618, "box": (660, 130), "leading": 52})
    b.text("标签", {"text": "新品首发", "font": "NotoSansSC-Bold", "size": 56, "color": (230, 40, 40), "x": 60,
                  "y": 100}, glow={"color": (255, 200, 60), "size": 16, "opacity": 90})
    logo = Image.new("RGBA", (150, 64), (30, 34, 44, 255))
    f, _ = get_font("NotoSansSC-Bold", 30)
    ImageDraw.Draw(logo).text((75, 32), "LOGO", font=f, fill=(255, 255, 255, 255), anchor="mm")
    b.pixel("品牌角标", logo, 620, 40)
    return b.save(out)


def event_card(out: Path):
    W, H = 1080, 608
    b = Builder(W, H)
    b.pixel("背景", hgrad(W, H, (12, 28, 70), (30, 70, 140)).convert("RGBA"), 0, 0)
    grid = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(grid)
    for x in range(0, W, 48):
        d.line([(x, 0), (x, H)], fill=(160, 200, 255, 255), width=1)
    for y in range(0, H, 48):
        d.line([(0, y), (W, y)], fill=(160, 200, 255, 255), width=1)
    b.pixel("网格", grid, 0, 0, blend="overlay", opacity=128)
    D, x0, y0 = 300, 90, 154
    circ = Image.new("RGBA", (D, D), (0, 0, 0, 0))
    ImageDraw.Draw(circ).ellipse([0, 0, D - 1, D - 1], fill=(255, 255, 255, 255))
    s = 6
    ring = Image.new("L", (W, H), 0)
    ImageDraw.Draw(ring).ellipse([x0 - s, y0 - s, x0 + D - 1 + s, y0 + D - 1 + s], fill=255)
    shadow = {"angle": 120, "distance": 8, "size": 16, "opacity": 55}
    b.pixel("头像底", circ, x0, y0, stroke={"size": s, "color": (255, 255, 255), "alpha": ring}, shadow=shadow,
            paint=True)
    av = avatar(D, D)
    L = b.pixel("替换图_头像", av, x0, y0, paint=False, role="image")
    L.clipping = True
    full = b.ref.full(av, x0, y0)
    base = b.ref.full(circ, x0, y0).getchannel("A")
    b.ref.paint(full, ImageChops.multiply(full.getchannel("A"), base))
    b.text("姓名", {"text": "嘉宾姓名", "font": "NotoSansSC-Bold", "size": 72, "color": (255, 255, 255), "x": 450,
                  "y": 262}, shadow={"angle": 120, "distance": 5, "size": 8, "opacity": 60})
    b.text("头衔", {"text": "某某科技 · 产品负责人", "font": "NotoSansSC-Regular", "size": 34, "color": (168, 200, 255),
                  "x": 450, "y": 322})
    bar = Image.new("RGBA", (90, 8), (80, 220, 255, 255))
    b.pixel("装饰线", bar, 452, 352)
    b.text("主题", {"text": "AI 落地实战分享会", "font": "NotoSerifSC-Bold", "size": 50, "color": (255, 255, 255),
                  "x": 450, "y": 440},
           gradient={"angle": 0, "stops": [(0.0, (90, 230, 255)), (1.0, (255, 255, 255))]})
    return b.save(out)


SAMPLES = {"poster_sale": poster, "product_main": product_main, "event_card": event_card}

# replacement inputs used by tests/demo: (layer name -> image file), (layer name -> new text)
REPLACEMENTS = {
    "poster_sale": {"images": {"替换图_主图": "rep_food.png"},
                    "texts": {"标题": "年终大促 狂欢五折起", "副标题": "前 100 名下单再送定制礼盒", "价格": "¥99"}},
    "product_main": {"images": {"替换图_商品": "rep_product.png"},
                     "texts": {"卖点文案": "降噪升级，地铁里也能安静听歌；佩戴轻至 4.2 克，久戴不累耳朵，支持双设备同时连接",
                               "标签": "限时直降"}},
    "event_card": {"images": {"替换图_头像": "rep_avatar.png"},
                   "texts": {"姓名": "李工", "头衔": "独立开发者 · 自动化顾问", "主题": "小团队如何用好大模型"}},
}


def replacement_images(out: Path):
    # deliberately different aspect ratios from the frames, to exercise cover-crop
    bowl = landscape(1600, 900, seed=11, sky=((255, 230, 190), (250, 160, 90)))
    d = ImageDraw.Draw(bowl)
    d.ellipse([560, 300, 1040, 700], fill=(250, 250, 245, 255))
    d.ellipse([610, 340, 990, 640], fill=(200, 70, 40, 255))
    for k in range(9):
        x, y = 660 + (k % 3) * 100, 380 + (k // 3) * 80
        d.ellipse([x, y, x + 60, y + 50], fill=(250, 210, 90, 255))
    bowl.save(out / "rep_food.png")
    product(900, 1200, body=(230, 230, 236), accent=(40, 160, 255)).save(out / "rep_product.png")
    avatar(1000, 700, bg=(250, 190, 120), skin=(225, 180, 150), shirt=(20, 120, 90)).save(out / "rep_avatar.png")


def build(outdir: str | Path = "samples") -> Path:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    allmarks = {}
    for name, fn in SAMPLES.items():
        allmarks[name] = fn(out / f"{name}.psd")
        PSDImage.open(out / f"{name}.psd").topil().save(out / f"{name}_merged.png")
    replacement_images(out)
    (out / "marks.json").write_text(json.dumps(allmarks, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "replacements.json").write_text(json.dumps(REPLACEMENTS, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


if __name__ == "__main__":
    print(build(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent / "samples"))
