"""PSD template engine: read layers, mark roles, replace images / text, re-composite to PNG.

    from engine import Template
    t = Template("poster.psd", marks={"106": {"role": "image"}})
    img, warnings = t.render(images={"106": Image.open("a.jpg")}, texts={"108": "新标题"})

Roles: "fixed" (pre-rasterised from PSD pixels), "image" (replaceable picture), "text" (editable text).
Compositing follows the W3C/PDF separable blend formulas on straight-alpha float arrays.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps
from psd_tools import PSDImage
from psd_tools.constants import BlendMode

from fonts import get_font

Image.MAX_IMAGE_PIXELS = 80_000_000

# ------------------------------------------------------------------ blend modes
def _soft_light(b, s):
    d = np.where(b <= 0.25, ((16 * b - 12) * b + 4) * b, np.sqrt(b))
    return np.where(s <= 0.5, b - (1 - 2 * s) * b * (1 - b), b + (2 * s - 1) * (d - b))


def _hard_light(b, s):
    return np.where(s <= 0.5, b * 2 * s, 1 - (1 - b) * (1 - (2 * s - 1)))


BLEND = {
    "NORMAL": lambda b, s: s,
    "MULTIPLY": lambda b, s: b * s,
    "SCREEN": lambda b, s: b + s - b * s,
    "OVERLAY": lambda b, s: _hard_light(s, b),
    "DARKEN": np.minimum,
    "LIGHTEN": np.maximum,
    "COLOR_DODGE": lambda b, s: np.where(b == 0, 0, np.where(s >= 1, 1, np.minimum(1, b / np.maximum(1e-6, 1 - s)))),
    "COLOR_BURN": lambda b, s: np.where(b >= 1, 1, np.where(s <= 0, 0, 1 - np.minimum(1, (1 - b) / np.maximum(1e-6, s)))),
    "LINEAR_DODGE": lambda b, s: np.minimum(1, b + s),
    "LINEAR_BURN": lambda b, s: np.maximum(0, b + s - 1),
    "HARD_LIGHT": _hard_light,
    "SOFT_LIGHT": _soft_light,
    "DIFFERENCE": lambda b, s: np.abs(b - s),
    "EXCLUSION": lambda b, s: b + s - 2 * b * s,
}
DESC_BLEND = {b"Nrml": "NORMAL", b"Mltp": "MULTIPLY", b"Scrn": "SCREEN", b"Ovrl": "OVERLAY", b"Drkn": "DARKEN",
              b"Lghn": "LIGHTEN", b"CDdg": "COLOR_DODGE", b"CBrn": "COLOR_BURN", b"linearDodge": "LINEAR_DODGE",
              b"linearBurn": "LINEAR_BURN", b"HrdL": "HARD_LIGHT", b"SftL": "SOFT_LIGHT", b"Dfrn": "DIFFERENCE",
              b"Xclu": "EXCLUSION"}
SUPPORTED_EFFECTS = {"DropShadow", "OuterGlow", "Stroke", "ColorOverlay", "GradientOverlay"}


def blend_name(mode) -> str:
    """Accept psd-tools BlendMode / descriptor Enumerated / str; return a BLEND key (unknown -> NORMAL)."""
    if isinstance(mode, BlendMode):
        n = mode.name
    elif hasattr(mode, "enum"):
        n = DESC_BLEND.get(mode.enum, "NORMAL")
    else:
        n = str(mode).upper()
    return n if n in BLEND else "NORMAL"


class Canvas:
    """Straight-alpha float RGBA buffer."""

    def __init__(self, w, h):
        self.w, self.h = w, h
        self.rgb = np.zeros((h, w, 3), np.float32)
        self.a = np.zeros((h, w), np.float32)

    def comp(self, rgb, a, x0, y0, mode="NORMAL", atop=False):
        """Composite (rgb: HxWx3 or 3-vector, a: HxW) placed at (x0, y0)."""
        h, w = a.shape
        X0, Y0, X1, Y1 = max(0, x0), max(0, y0), min(self.w, x0 + w), min(self.h, y0 + h)
        if X0 >= X1 or Y0 >= Y1:
            return
        sa = a[Y0 - y0:Y1 - y0, X0 - x0:X1 - x0][..., None]
        cs = rgb[Y0 - y0:Y1 - y0, X0 - x0:X1 - x0] if np.ndim(rgb) == 3 else np.asarray(rgb, np.float32)
        cb = self.rgb[Y0:Y1, X0:X1]
        ab = self.a[Y0:Y1, X0:X1][..., None]
        bl = BLEND[mode](cb, cs) if mode != "NORMAL" else cs
        if atop:  # source-atop: keep backdrop alpha (clipping masks)
            self.rgb[Y0:Y1, X0:X1] = cb + sa * (bl - cb)
            return
        ao = sa + ab * (1 - sa)
        co = sa * (1 - ab) * cs + sa * ab * bl + (1 - sa) * ab * cb
        self.rgb[Y0:Y1, X0:X1] = np.where(ao > 1e-6, co / np.maximum(ao, 1e-6), 0)
        self.a[Y0:Y1, X0:X1] = ao[..., 0]

    def topil(self) -> Image.Image:
        arr = np.dstack([self.rgb, self.a[..., None]])
        return Image.fromarray(np.clip(arr * 255 + 0.5, 0, 255).astype(np.uint8), "RGBA")

    @classmethod
    def frompil(cls, im):
        arr = np.asarray(im.convert("RGBA"), np.float32) / 255
        c = cls(im.width, im.height)
        c.rgb, c.a = arr[..., :3].copy(), arr[..., 3].copy()
        return c


# ------------------------------------------------------------------ raster helpers
def dilate(a, r):
    """Grey dilation of alpha by an anti-aliased disk of radius r (pixels)."""
    if r <= 0:
        return a
    R = int(math.ceil(r))
    p = np.pad(a, R)
    out = np.zeros_like(a)
    h, w = a.shape
    for dy in range(-R, R + 1):
        for dx in range(-R, R + 1):
            wgt = min(1.0, max(0.0, r + 0.5 - math.hypot(dx, dy)))
            if wgt > 0:
                np.maximum(out, p[R + dy:R + dy + h, R + dx:R + dx + w] * wgt, out=out)
    return out


def erode(a, r):
    return 1 - dilate(1 - a, r)


def blur(a, sigma):
    if sigma <= 0.05:
        return a
    im = Image.fromarray(np.clip(a * 255 + 0.5, 0, 255).astype(np.uint8), "L")
    return np.asarray(im.filter(ImageFilter.GaussianBlur(sigma)), np.float32) / 255


def shift(a, dx, dy):
    out = np.zeros_like(a)
    h, w = a.shape
    xs, xd = (0, dx) if dx >= 0 else (-dx, 0)
    ys, yd = (0, dy) if dy >= 0 else (-dy, 0)
    out[yd:h - ys if ys else h, xd:w - xs if xs else w] = a[ys:h - yd if yd else h, xs:w - xd if xd else w]
    return out


def desc_color(d) -> np.ndarray:
    try:
        return np.array([float(d[b"Rd  "]), float(d[b"Grn "]), float(d[b"Bl  "])], np.float32) / 255
    except (KeyError, TypeError):
        return np.zeros(3, np.float32)


def gradient_fill(a, grad_desc, angle, reverse=False, scale=100.0):
    """Linear gradient over the bbox of alpha a; PS angle (90 = first stop at bottom)."""
    h, w = a.shape
    ys, xs = np.nonzero(a > 0.002)
    if len(xs) == 0:
        return np.zeros((h, w, 3), np.float32)
    l, r, t, b = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    ang = math.radians(angle)
    dx, dy = math.cos(ang), -math.sin(ang)
    ext = (abs((r - l) * dx) + abs((b - t) * dy)) * scale / 100
    cx, cy = (l + r) / 2, (t + b) / 2
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    u = np.clip(((xx + 0.5 - cx) * dx + (yy + 0.5 - cy) * dy) / max(ext, 1e-6) + 0.5, 0, 1)
    if reverse:
        u = 1 - u
    stops = sorted(((int(s[b"Lctn"]) / 4096, desc_color(s[b"Clr "])) for s in grad_desc[b"Clrs"]),
                   key=lambda s: s[0])
    locs = [s[0] for s in stops]
    out = np.empty((h, w, 3), np.float32)
    for c in range(3):
        out[..., c] = np.interp(u, locs, [s[1][c] for s in stops])
    return out


def fit_image(im: Image.Image, fw: int, fh: int, mode="cover", focus=(0.5, 0.5)) -> Image.Image:
    """Scale/crop an uploaded image into a fw x fh frame (cover = fill and crop, contain = letterbox)."""
    im = ImageOps.exif_transpose(im).convert("RGBA")
    iw, ih = im.size
    if mode == "contain":
        s = min(fw / iw, fh / ih)
        r = im.resize((max(1, round(iw * s)), max(1, round(ih * s))), Image.Resampling.LANCZOS)
        out = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
        out.paste(r, ((fw - r.width) // 2, (fh - r.height) // 2))
        return out
    s = max(fw / iw, fh / ih)
    cw, ch = min(iw, fw / s), min(ih, fh / s)  # crop window in source pixels
    fx, fy = focus
    x0 = max(0.0, min(fx * iw - cw / 2, iw - cw))
    y0 = max(0.0, min(fy * ih - ch / 2, ih - ch))
    return im.resize((fw, fh), Image.Resampling.LANCZOS, box=(x0, y0, x0 + cw, y0 + ch))


# ------------------------------------------------------------------ text
def _py(v):
    if hasattr(v, "items"):
        return {str(getattr(k, "value", k)).lstrip("/"): _py(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)) or (hasattr(v, "__iter__") and not isinstance(v, (str, bytes))
                                        and hasattr(v, "append")):
        return [_py(x) for x in v]
    v = getattr(v, "value", v)
    return v


@dataclass
class TextStyle:
    text: str
    font: str
    size: float
    color: tuple
    justify: str = "left"
    leading: float | None = None
    tracking: float = 0
    faux_bold: bool = False
    origin: tuple = (0.0, 0.0)
    box: tuple | None = None  # (w, h) for paragraph text
    warnings: list = field(default_factory=list)


def read_text_style(layer) -> TextStyle:
    xx, xy, yx, yy, tx, ty = layer.transform
    scale = math.hypot(yx, yy) or 1.0
    ed = _py(layer.engine_dict)
    rd = _py(layer.resource_dict)
    warns = []
    runs = ed.get("StyleRun", {}).get("RunArray", [])
    st = runs[0]["StyleSheet"]["StyleSheetData"] if runs else {}
    if len(runs) > 1:
        warns.append("同一文字层有多段样式，改字后统一按第一段样式")
    fonts = rd.get("FontSet", [])
    fi = int(st.get("Font", 0))
    font = fonts[fi]["Name"] if fi < len(fonts) else "NotoSansSC-Regular"
    vals = st.get("FillColor", {}).get("Values", [1, 0, 0, 0])
    color = tuple(int(round(float(v) * 255)) for v in vals[1:4])
    pr = ed.get("ParagraphRun", {}).get("RunArray", [])
    j = int(pr[0]["ParagraphSheet"].get("Properties", {}).get("Justification", 0)) if pr else 0
    justify = {0: "left", 1: "right", 2: "center"}.get(j, "left")
    leading = None if st.get("AutoLeading", True) else float(st.get("Leading", 0)) * scale
    box = None
    try:
        shp = ed["Rendered"]["Shapes"]["Children"][0]
        ph = shp.get("Cookie", {}).get("Photoshop", {})
        if int(shp.get("ShapeType", 0)) == 1 and "BoxBounds" in ph:
            b0, b1, b2, b3 = (float(v) for v in ph["BoxBounds"])
            box = ((b2 - b0) * scale, (b3 - b1) * scale)
            tx, ty = tx + b0 * scale, ty + b1 * scale
    except (KeyError, IndexError, TypeError):
        pass
    if abs(xy) > 1e-3 or abs(yx) > 1e-3:
        warns.append("文字层有旋转/斜切，按水平排版")
    if layer.warp is not None and getattr(layer.warp.get(b"warpStyle"), "enum", b"warpNone") != b"warpNone":
        warns.append("文字变形（warp）不支持，按普通排版")
    return TextStyle(text=layer.text.rstrip("\r").replace("\r", "\n"), font=font, size=float(st.get("FontSize", 24)) * scale,
                     color=color, justify=justify, leading=leading, tracking=float(st.get("Tracking", 0)),
                     faux_bold=bool(st.get("FauxBold", False)), origin=(tx, ty), box=box, warnings=warns)


def _wrap(text, font, width, tracking_px):
    """Greedy wrap: CJK may break anywhere, latin words stay whole."""
    def w(s):
        return font.getlength(s) + tracking_px * max(0, len(s) - 1)
    out = []
    for para in text.split("\n"):
        line = ""
        tokens = []
        buf = ""
        for ch in para:
            if ch.isascii() and not ch.isspace():
                buf += ch
            else:
                if buf:
                    tokens.append(buf)
                    buf = ""
                tokens.append(ch)
        if buf:
            tokens.append(buf)
        for tok in tokens:
            if line and w(line + tok) > width:
                out.append(line.rstrip())
                line = tok.lstrip()
            else:
                line += tok
        out.append(line)
    return out


def layout_text(ts: TextStyle, size: float, max_width=None):
    font, warn = get_font(ts.font, size)
    tracking_px = ts.tracking / 1000 * size
    lead = (ts.leading * size / ts.size) if ts.leading else size * 1.2
    if ts.box:
        lines = _wrap(ts.text, font, ts.box[0], tracking_px)
    else:
        lines = ts.text.split("\n")
    widths = [font.getlength(l) + tracking_px * max(0, len(l) - 1) for l in lines]
    asc, desc = font.getmetrics()
    height = asc + desc + lead * (len(lines) - 1)
    return font, warn, lines, widths, lead, height


def render_text(ts: TextStyle, canvas_size, fit="auto", max_width=None, color=None):
    """Return (alpha HxW float, rgb 3-vector, warnings) for the whole canvas."""
    W, H = canvas_size
    warns = list(ts.warnings)
    size = ts.size
    if fit == "auto":
        fit = "shrink"
    if max_width is None and not ts.box:
        x, margin = ts.origin[0], W * 0.04
        max_width = {"left": W - x - margin, "right": x - margin, "center": 2 * min(x, W - x) - 2 * margin}[ts.justify]
    for _ in range(60):
        font, fwarn, lines, widths, lead, height = layout_text(ts, size)
        too_big = (ts.box and height > ts.box[1] + 1) or (not ts.box and max_width and max(widths) > max_width)
        if fit != "shrink" or not too_big or size <= ts.size * 0.4:
            break
        size *= 0.96
    if fwarn:
        warns.append(fwarn)
    if size < ts.size - 0.01:
        warns.append(f"文字过长，字号由 {ts.size:.0f} 自动缩小到 {size:.0f}")
    im = Image.new("L", (W, H), 0)
    d = ImageDraw.Draw(im)
    tracking_px = ts.tracking / 1000 * size
    if ts.box:
        bw = ts.box[0]
        x = ts.origin[0] + {"left": 0, "center": bw / 2, "right": bw}[ts.justify]
        y0 = ts.origin[1] + font.getmetrics()[0]
    else:
        x, y0 = ts.origin
    anchor = {"left": "ls", "center": "ms", "right": "rs"}[ts.justify]
    sw = max(1, round(size * 0.02)) if ts.faux_bold else 0
    for i, (line, lw) in enumerate(zip(lines, widths)):
        y = y0 + i * lead
        if tracking_px:
            cx = x - {"left": 0, "center": lw / 2, "right": lw}[ts.justify]
            for ch in line:
                d.text((cx, y), ch, font=font, fill=255, anchor="ls", stroke_width=sw, stroke_fill=255)
                cx += font.getlength(ch) + tracking_px
        else:
            d.text((x, y), line, font=font, fill=255, anchor=anchor, stroke_width=sw, stroke_fill=255)
    rgb = np.array(color if color is not None else ts.color, np.float32) / 255
    return np.asarray(im, np.float32) / 255, rgb, warns


def parse_color(v):
    if isinstance(v, str):
        v = v.lstrip("#")
        return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4))
    return tuple(int(c) for c in v[:3])


# ------------------------------------------------------------------ template
GUESS_IMAGE = ("替换", "换图", "图片", "img", "image", "photo", "pic", "#图")


class Template:
    def __init__(self, path, marks: dict | None = None, cache_dir: str | Path | None = None):
        self.path = Path(path)
        self.psd = PSDImage.open(self.path)
        self.w, self.h = self.psd.width, self.psd.height
        self.layers = {}  # id -> layer
        self._ids = {}
        for i, layer in enumerate(self.psd.descendants()):
            lid = layer.layer_id
            key = str(lid) if lid not in (None, -1) and str(lid) not in self.layers else f"i{i}"
            self.layers[key] = layer
            self._ids[id(layer)] = key
        self.marks = {}
        self.set_marks(marks or {})
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._run_cache = {}

    # ---------------- inspection
    def lid(self, layer) -> str:
        return self._ids[id(layer)]

    def guess_role(self, layer) -> str:
        if layer.kind == "type":
            return "text"
        if layer.kind == "smartobject" or layer.name.lower().startswith(GUESS_IMAGE):
            return "image"
        return "fixed"

    def role(self, layer) -> str:
        m = self.marks.get(self.lid(layer))
        return m["role"] if m else ("fixed" if layer.is_group() else self.guess_role(layer))

    def set_marks(self, marks: dict):
        clean = {}
        for k, v in marks.items():
            v = {"role": v} if isinstance(v, str) else dict(v)
            if k not in self.layers:
                raise KeyError(f"图层 {k} 不存在")
            if v.get("role") not in ("fixed", "image", "text"):
                raise ValueError(f"图层 {k} 的 role 只能是 fixed/image/text")
            if v["role"] == "text" and self.layers[k].kind != "type":
                raise ValueError(f"图层 {k} 不是文字图层，不能标成 text")
            if v["role"] != "fixed" and self.layers[k].is_group():
                raise ValueError(f"图层 {k} 是图层组，只能是 fixed")
            clean[k] = v
        self.marks = clean
        self._run_cache = {}

    def frame(self, layer):
        m = self.marks.get(self.lid(layer), {})
        if "frame" in m:
            x, y, w, h = m["frame"]
            return int(x), int(y), int(w), int(h)
        l, t, r, b = layer.bbox
        if r - l <= 0 and layer.mask is not None:
            l, t, r, b = layer.mask.bbox
        return l, t, r - l, b - t

    def unsupported(self, layer) -> list[str]:
        out = []
        if layer.kind == "adjustment":
            out.append("调整图层不支持，已忽略")
        if not layer.is_group():
            for e in layer.effects:
                if e.enabled and type(e).__name__ not in SUPPORTED_EFFECTS:
                    out.append(f"图层样式 {type(e).__name__} 不支持")
                elif e.enabled and type(e).__name__ == "GradientOverlay" and "LINEAR" not in str(e.type).upper():
                    out.append(f"渐变叠加类型 {e.type} 按线性渐变处理")
        elif layer.has_effects():
            out.append("图层组上的图层样式不支持")
        bn = layer.blend_mode.name
        if bn not in BLEND and bn != "PASS_THROUGH":
            out.append(f"混合模式 {bn} 不支持，按正常处理")
        if layer.has_vector_mask() and layer.kind not in ("shape", "type"):
            out.append("矢量蒙版：只用 PSD 内已栅格化像素")
        return out

    def info(self) -> dict:
        items = []
        for k, layer in self.layers.items():
            parts, p = [], layer
            while p is not None and p is not self.psd:
                parts.append(p.name)
                p = p.parent
            role = self.role(layer)
            it = {"id": k, "name": layer.name, "path": "/".join(reversed(parts)), "kind": layer.kind, "role": role,
                  "guess": "fixed" if layer.is_group() else self.guess_role(layer), "visible": layer.visible,
                  "bbox": list(layer.bbox), "blend_mode": layer.blend_mode.name, "opacity": layer.opacity,
                  "clipping": layer.clipping, "has_mask": layer.mask is not None,
                  "effects": [] if layer.is_group() else [type(e).__name__ for e in layer.effects if e.enabled],
                  "unsupported": self.unsupported(layer)}
            if layer.kind == "type":
                ts = read_text_style(layer)
                it["text"] = {"content": ts.text, "font": ts.font, "size": round(ts.size, 2),
                              "color": "#%02x%02x%02x" % ts.color, "justify": ts.justify,
                              "box": [round(v, 1) for v in ts.box] if ts.box else None}
                it["unsupported"] += ts.warnings
            if role == "image":
                x, y, w, h = self.frame(layer)
                g = math.gcd(w, h) or 1
                it["frame"] = {"x": x, "y": y, "w": w, "h": h, "ratio": round(w / max(h, 1), 4),
                               "ratio_text": f"{w // g}:{h // g}"}
            items.append(it)
        return {"width": self.w, "height": self.h, "layers": items}

    # ---------------- rendering
    def _content(self, layer, ctx):
        """Return (rgb HxWx3|3-vector, alpha HxW, x0, y0) or None."""
        k = self.lid(layer)
        role = self.role(layer)
        if role == "image" and k in ctx["images"]:
            spec = ctx["images"][k]
            x, y, w, h = self.frame(layer)
            m = self.marks.get(k, {})
            im = fit_image(spec["image"], w, h, spec.get("fit") or m.get("fit", "cover"),
                           tuple(spec.get("focus") or m.get("focus", (0.5, 0.5))))
            arr = np.asarray(im, np.float32) / 255
            a = arr[..., 3]
            shape = m.get("shape", "auto")
            if shape != "rect" and layer.has_pixels() and tuple(layer.bbox) == (x, y, x + w, y + h):
                la = np.asarray(layer.topil().getchannel("A"), np.float32) / 255
                if shape == "layer" or (la > 0.98).mean() < 0.98:
                    a = a * la  # keep the placeholder's own shape (e.g. a circle)
            return arr[..., :3], a, x, y
        if role == "text" and layer.kind == "type":
            ts = read_text_style(layer)
            spec = ctx["texts"].get(k, {})
            m = self.marks.get(k, {})
            if "text" in spec:
                ts.text = str(spec["text"])
            color = parse_color(spec["color"]) if spec.get("color") else None
            a, rgb, warns = render_text(ts, (self.w, self.h), fit=spec.get("fit") or m.get("fit", "auto"),
                                        max_width=spec.get("max_width") or m.get("max_width"), color=color)
            ctx["warnings"] += [f"{layer.name}: {w}" for w in warns]
            return rgb, a, 0, 0
        if not layer.has_pixels():
            return None
        im = layer.topil()
        if im is None:
            return None
        arr = np.asarray(im.convert("RGBA"), np.float32) / 255
        return arr[..., :3], arr[..., 3], layer.left, layer.top

    def _mask(self, layer, x0, y0, w, h):
        m = layer.mask
        if m is None or m.disabled:
            return None
        out = np.full((h, w), m.background_color / 255, np.float32)
        mi = m.topil()
        if mi is None:
            return out
        ml, mt = m.left, m.top
        if mi.size != (m.width, m.height):  # psd-tools may return a layer-sized mask
            ml, mt = layer.left, layer.top
        arr = np.asarray(mi.convert("L"), np.float32) / 255
        X0, Y0 = max(x0, ml), max(y0, mt)
        X1, Y1 = min(x0 + w, ml + arr.shape[1]), min(y0 + h, mt + arr.shape[0])
        if X0 < X1 and Y0 < Y1:
            out[Y0 - y0:Y1 - y0, X0 - x0:X1 - x0] = arr[Y0 - mt:Y1 - mt, X0 - ml:X1 - ml]
        return out

    def _parts(self, layer, ctx):
        """Compute the layer's paint operations in a padded work region.

        Returns dict(x0, y0, under=[...], fill=(rgb, a), over=[...]) where each op is (rgb, a, mode).
        Layer mask and opacity are already applied; fill opacity applies to fill only."""
        c = self._content(layer, ctx)
        if c is None:
            return None
        rgb, a, cx, cy = c
        effects = [e for e in layer.effects if e.enabled] if layer.effects.enabled else []
        pad = 2
        for e in effects:
            n = type(e).__name__
            if n == "DropShadow":
                pad = max(pad, e.distance + e.size * 1.6 + 2)
            elif n == "OuterGlow":
                pad = max(pad, e.size * 1.6 + 2)
            elif n == "Stroke":
                pad = max(pad, e.size + 2)
        pad = int(math.ceil(pad))
        h0, w0 = a.shape
        ys, xs = np.nonzero(a > 0)
        if len(xs) == 0:
            return None
        l, r, t, b = xs.min() + cx, xs.max() + 1 + cx, ys.min() + cy, ys.max() + 1 + cy
        X0, Y0 = max(0, l - pad), max(0, t - pad)
        X1, Y1 = min(self.w, r + pad), min(self.h, b + pad)
        if X0 >= X1 or Y0 >= Y1:
            return None
        w, h = X1 - X0, Y1 - Y0
        A = np.zeros((h, w), np.float32)
        sx0, sy0 = max(X0, cx), max(Y0, cy)
        sx1, sy1 = min(X1, cx + w0), min(Y1, cy + h0)
        A[sy0 - Y0:sy1 - Y0, sx0 - X0:sx1 - X0] = a[sy0 - cy:sy1 - cy, sx0 - cx:sx1 - cx]
        if np.ndim(rgb) == 3:
            C = np.zeros((h, w, 3), np.float32)
            C[sy0 - Y0:sy1 - Y0, sx0 - X0:sx1 - X0] = rgb[sy0 - cy:sy1 - cy, sx0 - cx:sx1 - cx]
        else:
            C = np.broadcast_to(np.asarray(rgb, np.float32), (h, w, 3)).copy()
        M = self._mask(layer, X0, Y0, w, h)
        op = layer.opacity / 255
        fill_op = layer.fill_opacity / 255

        def fin(alpha):
            alpha = alpha * op
            return alpha * M if M is not None else alpha

        under, over = [], []
        stroke_full = None
        for e in effects:
            n = type(e).__name__
            if n == "Stroke" and e.size > 0:
                pos = getattr(e.position, "name", "OUTSIDE") if e.position is not None else "OUTSIDE"
                col = desc_color(e.color)
                if getattr(e.fill_type, "name", "SOLID_COLOR") not in ("SOLID_COLOR", "SOLIDCOLOR", None):
                    ctx["warnings"].append(f"{layer.name}: 渐变/图案描边按纯色处理")
                if "INSIDE" in pos:
                    ring = A * (1 - erode(A, e.size))
                    over.append((col, fin(ring * e.opacity / 100), blend_name(e.blend_mode)))
                elif "CENTER" in pos:
                    ring = dilate(A, e.size / 2) * (1 - erode(A, e.size / 2))
                    over.append((col, fin(ring * e.opacity / 100), blend_name(e.blend_mode)))
                    stroke_full = np.maximum(A, ring)
                else:
                    stroke_full = dilate(A, e.size)
                    under.append((col, fin(stroke_full * e.opacity / 100), blend_name(e.blend_mode)))
        src = np.maximum(A, stroke_full) if stroke_full is not None else A
        pre = []
        for e in effects:
            n = type(e).__name__
            if n == "DropShadow":
                spread = e.size * e.choke / 100
                sa = blur(dilate(src, spread), (e.size - spread) / 2)
                ang = math.radians(e.angle)
                sa = shift(sa, round(-math.cos(ang) * e.distance), round(math.sin(ang) * e.distance))
                pre.append((desc_color(e.color), fin(sa * e.opacity / 100), blend_name(e.blend_mode)))
            elif n == "OuterGlow":
                spread = e.size * e.choke / 100
                ga = blur(dilate(src, spread), (e.size - spread) / 2)
                col = desc_color(e.color) if b"Clr " in e.value else np.ones(3, np.float32)
                pre.append((col, fin(ga * e.opacity / 100), blend_name(e.blend_mode)))
        under = pre + under
        # overlays modify the fill colour (PS order: pattern < gradient < colour overlay)
        for e in effects:
            n = type(e).__name__
            if n == "GradientOverlay":
                g = gradient_fill(A, e.gradient, e.angle, e.reversed, float(e.value.get(b"Scl ", 100)))
                C = C + (BLEND[blend_name(e.blend_mode)](C, g) - C) * (e.opacity / 100)
        for e in effects:
            if type(e).__name__ == "ColorOverlay":
                col = desc_color(e.color)
                C = C + (BLEND[blend_name(e.blend_mode)](C, col) - C) * (e.opacity / 100)
        return {"x0": X0, "y0": Y0, "under": under, "fill": (C, fin(A * fill_op)), "over": over,
                "mode": blend_name(layer.blend_mode)}

    def _paint_parts(self, cv, P, clipped=()):
        for rgb, a, mode in P["under"]:
            cv.comp(rgb, a, P["x0"], P["y0"], mode)
        C, A = P["fill"]
        if clipped:
            buf = Canvas(self.w, self.h)
            buf.comp(C, A, P["x0"], P["y0"])
            for Q in clipped:
                for rgb, a, mode in Q["under"]:
                    buf.comp(rgb, a, Q["x0"], Q["y0"], mode, atop=True)
                buf.comp(Q["fill"][0], Q["fill"][1], Q["x0"], Q["y0"], Q["mode"], atop=True)
                for rgb, a, mode in Q["over"]:
                    buf.comp(rgb, a, Q["x0"], Q["y0"], mode, atop=True)
            cv.comp(buf.rgb, buf.a, 0, 0, P["mode"])
        else:
            cv.comp(C, A, P["x0"], P["y0"], P["mode"])
        for rgb, a, mode in P["over"]:
            cv.comp(rgb, a, P["x0"], P["y0"], mode)

    @staticmethod
    def _units(children):
        """Group siblings (bottom -> top) into units: [base, *clipped layers]."""
        units = []
        for layer in children:
            if layer.clipping and units:
                units[-1].append(layer)
            else:
                units.append([layer])
        return units

    def _render_unit(self, cv, unit, ctx):
        base = unit[0]
        if not base.visible:
            return
        if base.is_group():
            self._render_group(cv, base, ctx)
            for layer in unit[1:]:
                ctx["warnings"].append(f"{layer.name}: 剪贴到图层组上不支持，已忽略")
            return
        P = self._parts(base, ctx)
        if P is None:
            return
        clipped = [Q for Q in (self._parts(l, ctx) for l in unit[1:] if l.visible) if Q is not None]
        self._paint_parts(cv, P, clipped)

    def _render_group(self, cv, group, ctx):
        mode = group.blend_mode.name
        direct = mode == "PASS_THROUGH" and group.opacity == 255 and group.mask is None
        target = cv if direct else Canvas(self.w, self.h)
        for unit in self._units(list(group)):
            self._render_unit(target, unit, ctx)
        if not direct:
            a = target.a * (group.opacity / 255)
            M = self._mask(group, 0, 0, self.w, self.h)
            if M is not None:
                a = a * M
            cv.comp(target.rgb, a, 0, 0, blend_name(group.blend_mode if mode != "PASS_THROUGH" else "NORMAL"))

    def _dynamic(self, layer) -> bool:
        if layer.is_group():
            return any(self._dynamic(c) for c in layer)
        return self.role(layer) != "fixed"

    def _all_normal(self, layer) -> bool:
        if layer.is_group():
            return layer.blend_mode.name in ("NORMAL", "PASS_THROUGH") and all(self._all_normal(c) for c in layer)
        return layer.blend_mode.name == "NORMAL" and all(
            blend_name(e.blend_mode) == "NORMAL" for e in layer.effects if e.enabled and hasattr(e, "blend_mode"))

    def runs(self):
        """Root-level plan: list of ("static", [units], cacheable) / ("dynamic", unit)."""
        plan = []
        for unit in self._units(list(self.psd)):
            if any(self._dynamic(l) for l in unit):
                plan.append(("dynamic", unit))
            elif plan and plan[-1][0] == "static":
                plan[-1][1].append(unit)
            else:
                plan.append(("static", [unit]))
        out = []
        for i, item in enumerate(plan):
            if item[0] == "static":
                # a run can be flattened alone only if it starts the stack or blends normally
                cacheable = i == 0 or all(self._all_normal(l) for u in item[1] for l in u)
                out.append(("static", item[1], cacheable))
            else:
                out.append(item)
        return out

    def _run_key(self, i):
        h = hashlib.sha1(self.path.read_bytes()[:1 << 20] + json.dumps(self.marks, sort_keys=True).encode()).hexdigest()
        return f"run{i}_{h[:16]}"

    def prerender(self):
        """Pre-rasterise cacheable fixed runs (call after marks are set)."""
        n = 0
        for i, item in enumerate(self.runs()):
            if item[0] == "static" and item[2]:
                self._static(i, item[1])
                n += 1
        return n

    def _static(self, i, units):
        if i in self._run_cache:
            return self._run_cache[i]
        key = self._run_key(i)
        f = self.cache_dir / f"{key}.png" if self.cache_dir else None
        if f and f.is_file():
            cv = Canvas.frompil(Image.open(f))
        else:
            cv = Canvas(self.w, self.h)
            ctx = {"images": {}, "texts": {}, "warnings": []}
            for u in units:
                self._render_unit(cv, u, ctx)
            if f:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                cv.topil().save(f)
        self._run_cache[i] = cv
        return cv

    def render(self, images: dict | None = None, texts: dict | None = None, background=None, use_cache=True):
        """images: {layer_id: PIL.Image | {"image": PIL.Image, "fit": "cover"|"contain", "focus": [x, y]}}
        texts: {layer_id: str | {"text": str, "color": "#rrggbb", "fit": "shrink"|"none", "max_width": px}}
        Returns (PIL RGBA image, warnings)."""
        ctx = {"images": {}, "texts": {}, "warnings": []}
        for k, v in (images or {}).items():
            if k not in self.layers:
                raise KeyError(f"图层 {k} 不存在")
            if self.role(self.layers[k]) != "image":
                raise ValueError(f"图层 {k} 没有标为可替换图片")
            ctx["images"][k] = v if isinstance(v, dict) else {"image": v}
        for k, v in (texts or {}).items():
            if k not in self.layers:
                raise KeyError(f"图层 {k} 不存在")
            if self.role(self.layers[k]) != "text":
                raise ValueError(f"图层 {k} 没有标为可改文字")
            ctx["texts"][k] = v if isinstance(v, dict) else {"text": v}
        cv = Canvas(self.w, self.h)
        if background is not None:
            cv.rgb[:] = np.array(parse_color(background), np.float32) / 255
            cv.a[:] = 1
        for i, item in enumerate(self.runs()):
            if item[0] == "static":
                if use_cache and item[2]:
                    s = self._static(i, item[1])
                    cv.comp(s.rgb, s.a, 0, 0)
                else:
                    for u in item[1]:
                        self._render_unit(cv, u, ctx)
            else:
                self._render_unit(cv, item[1], ctx)
        for layer in self.layers.values():
            for w in self.unsupported(layer):
                ctx["warnings"].append(f"{layer.name}: {w}")
        return cv.topil(), list(dict.fromkeys(ctx["warnings"]))


# ------------------------------------------------------------------ comparison
def diff(a: Image.Image, b: Image.Image, tol=16):
    """Compare two images flattened on white. Returns (percent of pixels whose max channel diff > tol,
    mean abs diff 0-255, diff visualisation image)."""
    def flat(im):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        return np.asarray(Image.alpha_composite(bg, im).convert("RGB"), np.int16)
    x, y = flat(a), flat(b)
    d = np.abs(x - y).max(axis=2)
    pct = float((d > tol).mean() * 100)
    mean = float(np.abs(x - y).mean())
    grey = np.asarray(Image.fromarray(x.astype(np.uint8)).convert("L"), np.float32)
    vis = np.dstack([grey * 0.35 + 165] * 3)
    hot = d > tol
    vis[hot] = [230, 20, 30]
    soft = (d > 3) & ~hot
    vis[soft] = [255, 170, 60]
    return pct, mean, Image.fromarray(vis.clip(0, 255).astype(np.uint8))
