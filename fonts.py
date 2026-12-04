"""Map PostScript font names stored in a PSD to font files on this machine.

Lookup order:
1. fonts/fonts.json (or $PSD_FONT_MAP): {"FZLTHJW--GB1-0": "FZLanTingHei.ttf", "X-Bold": {"file": "x.ttf", "weight": "Bold"}}
2. Name rules: "Family-Style" -> Family-Style.otf/ttf, Family-VF.ttf (variable, style used as weight),
   Noto <-> Source Han aliases, Noto CJK collections.
3. Fallback to the first available CJK font (a warning is returned so callers can report it).

Commercial fonts are never bundled: put the licensed files the client provides into fonts/.
"""
from __future__ import annotations

import json
import os
import threading
from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

HERE = Path(__file__).resolve().parent
WEIGHTS = {"thin": 100, "extralight": 200, "light": 300, "demilight": 350, "normal": 400, "regular": 400,
           "medium": 500, "semibold": 600, "demibold": 600, "bold": 700, "heavy": 900, "black": 900}
ALIASES = {"sourcehansanssc": "notosanssc", "sourcehansans": "notosanssc", "sourcehanserifsc": "notoserifsc",
           "notosanscjksc": "notosanssc", "notoserifcjksc": "notoserifsc"}
FALLBACKS = ["NotoSansSC-VF.ttf", "NotoSansCJK-Regular.ttc", "NotoSansCJKsc-Regular.otf", "SourceHanSansSC-Regular.otf",
             "wqy-microhei.ttc", "wqy-zenhei.ttc", "DejaVuSans.ttf", "arial.ttf"]
_lock = threading.Lock()


def font_dirs() -> list[Path]:
    dirs = [HERE / "fonts"]
    dirs += [Path(p) for p in os.environ.get("PSD_FONT_DIRS", "").split(os.pathsep) if p]
    windir = os.environ.get("WINDIR", r"C:\Windows")
    dirs += [Path(windir) / "Fonts", Path.home() / "AppData/Local/Microsoft/Windows/Fonts",
             Path("/usr/share/fonts"), Path("/usr/local/share/fonts"), Path.home() / ".fonts",
             Path("/System/Library/Fonts"), Path("/Library/Fonts")]
    return [d for d in dirs if d.is_dir()]


@lru_cache(maxsize=1)
def _index() -> dict[str, str]:
    idx: dict[str, str] = {}
    for d in font_dirs():
        for root, _dirs, files in os.walk(d):
            for f in files:
                if f.lower().endswith((".ttf", ".otf", ".ttc")):
                    idx.setdefault(f.lower(), os.path.join(root, f))
    return idx


@lru_cache(maxsize=1)
def _user_map() -> dict:
    p = Path(os.environ.get("PSD_FONT_MAP", HERE / "fonts" / "fonts.json"))
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return {}


def _split(name: str) -> tuple[str, str]:
    fam, _, style = name.partition("-")
    return fam, (style or "Regular")


def resolve(ps_name: str) -> tuple[str, str | None, str | None]:
    """Return (file path, variation style or None, warning or None)."""
    idx = _index()
    m = _user_map().get(ps_name)
    if m:
        spec = m if isinstance(m, dict) else {"file": m}
        path = spec["file"]
        if not os.path.isabs(path):
            path = idx.get(path.lower()) or str(HERE / "fonts" / path)
        if os.path.isfile(path):
            return path, spec.get("weight"), None
    fam, style = _split(ps_name)
    fam_l = ALIASES.get(fam.lower(), fam.lower())
    fams = {fam.lower(), fam_l} | {k for k, v in ALIASES.items() if v == fam_l}
    for f in fams:
        for ext in (".otf", ".ttf", ".ttc"):
            p = idx.get(f"{f}-{style.lower()}{ext}")
            if p:
                return p, None, None
    for f in fams:
        p = idx.get(f"{f}-vf.ttf") or idx.get(f"{f}[wght].ttf")
        if p:
            return p, style, None
    if fam_l == "notosanssc":
        p = idx.get(f"notosanscjk-{style.lower()}.ttc")
        if p:
            return p, None, None
    for fb in FALLBACKS:
        p = idx.get(fb.lower())
        if p:
            return p, (style if fb.endswith("-VF.ttf") else None), f"字体 {ps_name} 未找到，已用 {fb} 代替"
    raise RuntimeError("no usable font found; set PSD_FONT_DIRS")


@lru_cache(maxsize=256)
def _load(path: str, size: int, style: str | None):
    f = ImageFont.truetype(path, size)
    if style:
        try:
            names = [n.decode() if isinstance(n, bytes) else n for n in f.get_variation_names()]
            if style in names:
                f.set_variation_by_name(style)
            else:
                f.set_variation_by_axes([WEIGHTS.get(style.lower().replace(" ", ""), 400)])
        except (OSError, AttributeError):
            pass  # not a variable font
    return f


def get_font(ps_name: str, size: float):
    """Return (ImageFont, warning). size is in pixels (PSD points at 72 dpi)."""
    path, style, warn = resolve(ps_name)
    with _lock:
        return _load(path, max(1, int(round(size))), style), warn
