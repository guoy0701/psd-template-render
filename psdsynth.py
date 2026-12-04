"""Write type layers and layer effects into a PSD with psd-tools' low-level structures.

Only used by make_samples.py to synthesise test templates. psd-tools can create
pixel layers / groups / masks, but has no API to create text layers or layer
styles, so the TySh (type tool) and lfx2 (effects) tagged blocks are built here.
"""
from __future__ import annotations

from psd_tools.constants import Tag
from psd_tools.psd.descriptor import (Bool, Descriptor, DescriptorBlock, DescriptorBlock2, Double, Enumerated,
                                      Integer, List, RawData, String, UnitFloat)
from psd_tools.psd.tagged_blocks import TaggedBlock, TypeToolObjectSetting
from psd_tools.terminology import Unit

BLEND_KEY = {"normal": b"Nrml", "multiply": b"Mltp", "screen": b"Scrn", "overlay": b"Ovrl"}


def engine_encode(v) -> str:
    """Serialise python values to Photoshop EngineData text."""
    if isinstance(v, dict):
        return "<<\n" + "".join("/%s %s\n" % (k, engine_encode(x)) for k, x in v.items()) + ">>"
    if isinstance(v, list):
        return "[ " + " ".join(engine_encode(x) for x in v) + " ]"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return "%.5f" % v
    if isinstance(v, str):
        b = ("﻿" + v).encode("utf-16-be")
        b = b.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
        return "(" + b.decode("latin-1") + ")"
    raise TypeError(v)


def _rgb(c) -> Descriptor:
    d = Descriptor(classID=b"RGBC")
    d[b"Rd  "] = Double(float(c[0]))
    d[b"Grn "] = Double(float(c[1]))
    d[b"Bl  "] = Double(float(c[2]))
    return d


def _base(cls: bytes, blend: str, opacity: float) -> Descriptor:
    d = Descriptor(classID=cls)
    d[b"enab"] = Bool(True)
    d[b"present"] = Bool(True)
    d[b"showInDialog"] = Bool(True)
    d[b"Md  "] = Enumerated(b"BlnM", BLEND_KEY[blend])
    d[b"Opct"] = UnitFloat(float(opacity), Unit.Percent)
    return d


def set_text(layer, text: str, *, font: str, size: float, color, x: float, y: float,
             justify: str = "left", box: tuple | None = None, leading: float | None = None,
             tracking: int = 0):
    """Attach a TySh block. (x, y) is the transform origin: first baseline anchor for
    point text, box top-left for paragraph text (box = (w, h))."""
    t = text.replace("\n", "\r") + "\r"
    n = len(t)
    style = {"Font": 0, "FontSize": float(size), "FillColor": {"Type": 1, "Values": [1.0] + [c / 255 for c in color]},
             "AutoLeading": leading is None, "Leading": float(leading or 0), "Tracking": int(tracking)}
    just = {"left": 0, "right": 1, "center": 2}[justify]
    shape = {"ShapeType": 0, "Procession": 0, "Lines": {"WritingDirection": 0, "Children": []},
             "Cookie": {"Photoshop": {"ShapeType": 0, "PointBase": [0.0, 0.0], "Base": {"ShapeType": 0}}}}
    if box:
        shape = {"ShapeType": 1, "Procession": 0, "Lines": {"WritingDirection": 0, "Children": []},
                 "Cookie": {"Photoshop": {"ShapeType": 1, "BoxBounds": [0.0, 0.0, float(box[0]), float(box[1])],
                                          "Base": {"ShapeType": 1}}}}
    eng = {
        "EngineDict": {
            "Editor": {"Text": t},
            "ParagraphRun": {"DefaultRunData": {"ParagraphSheet": {"DefaultStyleSheet": 0, "Properties": {}}},
                             "RunArray": [{"ParagraphSheet": {"DefaultStyleSheet": 0,
                                                              "Properties": {"Justification": just}}}],
                             "RunLengthArray": [n], "IsJoinable": 1},
            "StyleRun": {"DefaultRunData": {"StyleSheet": {"StyleSheetData": {}}},
                         "RunArray": [{"StyleSheet": {"StyleSheetData": style}}],
                         "RunLengthArray": [n], "IsJoinable": 2},
            "Rendered": {"Version": 1, "Shapes": {"WritingDirection": 0, "Children": [shape]}},
        },
        "ResourceDict": {"FontSet": [{"Name": font, "Script": 0, "FontType": 1, "Synthetic": 0}],
                         "StyleSheetSet": [{"Name": "Normal RGB", "StyleSheetData": {"Font": 0, "FontSize": 12.0}}]},
    }
    td = DescriptorBlock(classID=b"TxLr")
    td[b"Txt "] = String(t)
    td[b"textGridding"] = Enumerated(b"textGridding", b"None")
    td[b"Ornt"] = Enumerated(b"Ornt", b"Hrzn")
    td[b"AntA"] = Enumerated(b"Annt", b"antiAliasSharp")
    td[b"TextIndex"] = Integer(0)
    td[b"EngineData"] = RawData(engine_encode(eng).encode("latin-1"))
    warp = DescriptorBlock(classID=b"warp")
    warp[b"warpStyle"] = Enumerated(b"warpStyle", b"warpNone")
    warp[b"warpValue"] = Double(0.0)
    tys = TypeToolObjectSetting(version=1, transform=(1.0, 0.0, 0.0, 1.0, float(x), float(y)), text_version=50,
                                text_data=td, warp_version=1, warp=warp)
    layer._record.tagged_blocks[Tag.TYPE_TOOL_OBJECT_SETTING] = TaggedBlock(key=Tag.TYPE_TOOL_OBJECT_SETTING, data=tys)


def set_effects(layer, *, shadow=None, stroke=None, gradient=None, color_overlay=None, glow=None):
    """Attach an lfx2 block. Each argument is a dict (see make_samples.py for keys)."""
    fx = DescriptorBlock2(version=0, classID=b"null")
    fx[b"Scl "] = UnitFloat(100.0, Unit.Percent)
    fx[b"masterFXSwitch"] = Bool(True)
    if shadow:
        d = _base(b"DrSh", shadow.get("blend", "multiply"), shadow.get("opacity", 75))
        d[b"Clr "] = _rgb(shadow.get("color", (0, 0, 0)))
        d[b"uglg"] = Bool(False)
        d[b"lagl"] = UnitFloat(float(shadow.get("angle", 120)), Unit.Angle)
        d[b"Dstn"] = UnitFloat(float(shadow.get("distance", 6)), Unit.Pixels)
        d[b"Ckmt"] = UnitFloat(float(shadow.get("spread", 0)), Unit.Percent)
        d[b"blur"] = UnitFloat(float(shadow.get("size", 8)), Unit.Pixels)
        d[b"Nose"] = UnitFloat(0.0, Unit.Percent)
        d[b"AntA"] = Bool(False)
        d[b"layerConceals"] = Bool(True)
        fx[b"DrSh"] = d
    if glow:
        d = _base(b"OrGl", glow.get("blend", "screen"), glow.get("opacity", 75))
        d[b"Clr "] = _rgb(glow["color"])
        d[b"GlwT"] = Enumerated(b"BETE", b"SfBL")
        d[b"Ckmt"] = UnitFloat(float(glow.get("spread", 0)), Unit.Percent)
        d[b"blur"] = UnitFloat(float(glow.get("size", 10)), Unit.Pixels)
        d[b"Nose"] = UnitFloat(0.0, Unit.Percent)
        d[b"ShdN"] = UnitFloat(0.0, Unit.Percent)
        d[b"AntA"] = Bool(False)
        d[b"Inpr"] = UnitFloat(50.0, Unit.Percent)
        fx[b"OrGl"] = d
    if color_overlay:
        d = _base(b"SoFi", color_overlay.get("blend", "normal"), color_overlay.get("opacity", 100))
        d[b"Clr "] = _rgb(color_overlay["color"])
        fx[b"SoFi"] = d
    if gradient:
        d = _base(b"GrFl", gradient.get("blend", "normal"), gradient.get("opacity", 100))
        g = Descriptor(classID=b"Grdn")
        g[b"Nm  "] = String("custom")
        g[b"GrdF"] = Enumerated(b"GrdF", b"CstS")
        g[b"Intr"] = Double(4096.0)
        stops = List()
        trns = List()
        for loc, col in gradient["stops"]:
            s = Descriptor(classID=b"Clrt")
            s[b"Clr "] = _rgb(col)
            s[b"Type"] = Enumerated(b"Clry", b"UsrS")
            s[b"Lctn"] = Integer(int(round(loc * 4096)))
            s[b"Mdpn"] = Integer(50)
            stops.append(s)
        for loc in (0.0, 1.0):
            s = Descriptor(classID=b"TrnS")
            s[b"Opct"] = UnitFloat(100.0, Unit.Percent)
            s[b"Lctn"] = Integer(int(loc * 4096))
            s[b"Mdpn"] = Integer(50)
            trns.append(s)
        g[b"Clrs"] = stops
        g[b"Trns"] = trns
        d[b"Grad"] = g
        d[b"Angl"] = UnitFloat(float(gradient.get("angle", 90)), Unit.Angle)
        d[b"Type"] = Enumerated(b"GrdT", b"Lnr ")
        d[b"Rvrs"] = Bool(False)
        d[b"Dthr"] = Bool(False)
        d[b"Algn"] = Bool(True)
        d[b"Scl "] = UnitFloat(100.0, Unit.Percent)
        o = Descriptor(classID=b"Pnt ")
        o[b"Hrzn"] = UnitFloat(0.0, Unit.Percent)
        o[b"Vrtc"] = UnitFloat(0.0, Unit.Percent)
        d[b"Ofst"] = o
        fx[b"GrFl"] = d
    if stroke:
        d = _base(b"FrFX", stroke.get("blend", "normal"), stroke.get("opacity", 100))
        d[b"Styl"] = Enumerated(b"FStl", {"outside": b"OutF", "inside": b"InsF", "center": b"CtrF"}[
            stroke.get("position", "outside")])
        d[b"PntT"] = Enumerated(b"FrFl", b"SClr")
        d[b"Sz  "] = UnitFloat(float(stroke["size"]), Unit.Pixels)
        d[b"Clr "] = _rgb(stroke["color"])
        fx[b"FrFX"] = d
    layer._record.tagged_blocks[Tag.OBJECT_BASED_EFFECTS_LAYER_INFO] = TaggedBlock(
        key=Tag.OBJECT_BASED_EFFECTS_LAYER_INFO, data=fx)


def set_merged_image(psd, image):
    """Store our own reference composite as the PSD's merged image (what Photoshop would
    save as the "maximize compatibility" preview) instead of psd-tools' re-composite."""
    im = image.convert("RGBA" if psd._record.header.channels >= 4 else "RGB")
    psd._record.image_data.set_data([c.tobytes() for c in im.split()], psd._record.header)
    psd._updated = False
