"""Pixel comparison report + demo screenshots.

    python compare.py            # writes docs/1_原模板.png ... docs/4_图层清单与接口.png and docs/report.md
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from PIL import Image, ImageDraw

import make_samples
from engine import Template, diff
from fonts import get_font

HERE = Path(__file__).resolve().parent
S = HERE / "samples"
DOCS = HERE / "docs"
NAMES = {"poster_sale": "促销海报 750×1100", "product_main": "电商主图 800×800", "event_card": "活动横幅 1080×608"}


def font(size, bold=False):
    return get_font("NotoSansSC-Bold" if bold else "NotoSansSC-Regular", size)[0]


def strip(images, captions, h=520, title=None, sub=None, gap=24, bg=(244, 246, 250)):
    ims = [i.convert("RGBA").resize((round(i.width * h / i.height), h), Image.Resampling.LANCZOS) for i in images]
    top = 70 if title else 0
    capn = max(c.count("\n") + 1 for c in captions)
    W = sum(i.width for i in ims) + gap * (len(ims) + 1)
    H = top + h + 30 + 30 * capn + gap
    out = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(out)
    if title:
        d.text((gap, 16), title, font=font(30, True), fill=(20, 30, 50))
        if sub:
            d.text((gap + d.textlength(title, font=font(30, True)) + 20, 26), sub, font=font(18), fill=(100, 110, 130))
    x = gap
    for im, cap in zip(ims, captions):
        out.paste((200, 205, 215), (x - 1, top - 1, x + im.width + 1, top + h + 1))
        out.paste(im, (x, top), im)
        d.multiline_text((x, top + h + 12), cap, font=font(19), fill=(40, 44, 52), spacing=8)
        x += im.width + gap
    return out


def main():
    if not (S / "marks.json").is_file():
        make_samples.build(S)
    marks = json.loads((S / "marks.json").read_text(encoding="utf-8"))
    reps = json.loads((S / "replacements.json").read_text(encoding="utf-8"))
    DOCS.mkdir(exist_ok=True)
    rows, origs, outs, out_caps, cmp_rows = [], [], [], [], []
    try:
        import scipy  # noqa: F401  (psd-tools needs it for shadows/strokes)
        has_scipy = True
    except ImportError:
        has_scipy = False
    for n, label in NAMES.items():
        t = Template(S / f"{n}.psd", marks=marks[n])
        merged = Image.open(S / f"{n}_merged.png")
        origs.append(merged)
        t0 = time.time()
        im, warns = t.render()
        t_first = time.time() - t0
        pct, mean, vis = diff(merged, im)
        pt = None
        if has_scipy:
            pt_pct, pt_mean, _ = diff(merged, t.psd.composite(force=True))
            pt = (pt_pct, pt_mean)
        by = {l.name: k for k, l in t.layers.items()}
        imgs = {by[k]: Image.open(S / v) for k, v in reps[n]["images"].items()}
        txts = {by[k]: v for k, v in reps[n]["texts"].items()}
        t0 = time.time()
        new, w2 = t.render(images=imgs, texts=txts)
        t_rep = time.time() - t0
        new.save(DOCS / f"result_{n}.png")
        vis.save(DOCS / f"diff_{n}.png")
        outs.append(new)
        out_caps.append(f"{label}\n换图 {len(imgs)} 处，改字 {len(txts)} 处，{t_rep:.2f} 秒" +
                        (f"\n{w2[0].split(': ', 1)[1]}" if w2 else ""))
        cmp_rows.append((merged, im, vis, label, pct, mean))
        info = t.info()
        rows.append({"template": n, "label": label, "layers": len(info["layers"]),
                     "dyn": sum(1 for l in info["layers"] if l["role"] != "fixed"), "pct": pct, "mean": mean,
                     "psdtools": pt, "t_first": t_first, "t_rep": t_rep, "warns": warns + w2})
    caps = [f"{r['label']}\n{r['layers']} 个图层，其中 {r['dyn']} 个可替换" for r in rows]
    strip(origs, caps, title="① 原模板（脚本合成的分层 PSD）", sub="背景/装饰固定，图片和文字图层可替换").save(DOCS / "1_原模板.png")
    strip(outs, out_caps, title="② 换图改字后", sub="上传图片按框比例自动缩放裁剪并套蒙版；文字按原字体、字号、颜色重排，保留描边、投影、渐变").save(
        DOCS / "2_换图改字后.png")
    parts = []
    for merged, im, vis, label, pct, mean in cmp_rows:
        parts.append(strip([merged, im, vis], [f"PSD 原合成图", f"本引擎按图层重新合成", f"差异：{pct:.2f}% 像素超出容差\n平均误差 {mean:.2f}/255"],
                           h=420, title=label))
    W = max(p.width for p in parts)
    big = Image.new("RGB", (W, sum(p.height for p in parts) + 90), (244, 246, 250))
    d = ImageDraw.Draw(big)
    d.text((24, 16), "③ 像素比对：不换任何内容，重新合成后与 PSD 原合成图逐像素对比", font=font(30, True), fill=(20, 30, 50))
    d.text((24, 56), "差异图：红色 = 单通道差 > 16/255，橙色 = 3～16/255（肉眼一般看不出），灰色 = 一致", font=font(18), fill=(100, 110, 130))
    y = 90
    for p in parts:
        big.paste(p, (0, y))
        y += p.height
    big.save(DOCS / "3_像素比对.png")
    layer_shot(Template(S / "poster_sale.psd", marks=marks["poster_sale"])).save(DOCS / "4_图层清单与接口.png")
    lines = ["# 像素比对报告", "", "容差：任一通道差 > 16/255 记为不同。原合成图由 make_samples.py 的独立参考绘制器生成（代替 Photoshop 存盘时的合成图）。", "",
             "| 模板 | 图层 | 可替换 | 本引擎差异像素 | 平均误差 | psd-tools 自带合成差异 | 首次渲染 | 换图改字渲染 |", "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        pt = f"{r['psdtools'][0]:.2f}%" if r["psdtools"] else "未测（缺 scipy）"
        lines.append(f"| {r['label']} | {r['layers']} | {r['dyn']} | {r['pct']:.3f}% | {r['mean']:.3f} | {pt} | "
                     f"{r['t_first']:.2f}s | {r['t_rep']:.2f}s |")
    lines += ["", "提示信息：", ""] + [f"- {r['label']}：{'；'.join(r['warns']) or '无'}" for r in rows]
    (DOCS / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


def layer_shot(t: Template) -> Image.Image:
    info = t.info()
    W, rowh = 1500, 34
    layers = list(reversed(info["layers"]))
    H = 140 + rowh * len(layers) + 330
    im = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(im)
    d.text((24, 16), "④ 上传 PSD 后接口返回的图层清单（促销海报）", font=font(30, True), fill=(20, 30, 50))
    d.text((24, 58), "后台据此把图层标成 固定 / 可换图 / 可改字；可换图层带框尺寸和比例，供小程序端按比例裁图", font=font(18),
           fill=(100, 110, 130))
    cols = [(24, "ID"), (90, "图层"), (330, "类型"), (430, "标记"), (540, "混合 / 不透明度"), (760, "样式与蒙版"),
            (1080, "替换参数")]
    y = 100
    d.rectangle([16, y - 4, W - 16, y + rowh - 6], fill=(232, 238, 248))
    for x, h in cols:
        d.text((x, y), h, font=font(18, True), fill=(30, 40, 60))
    role_cn = {"fixed": "固定", "image": "可换图", "text": "可改字"}
    for L in layers:
        y += rowh
        fx = " ".join(L["effects"]) + (" 蒙版" if L["has_mask"] else "") + (" 剪贴" if L["clipping"] else "")
        par = ""
        if L.get("frame"):
            f = L["frame"]
            par = f"框 {f['w']}×{f['h']}（{f['ratio_text']}）"
        elif L.get("text") and L["role"] == "text":
            par = f"{L['text']['font']} {L['text']['size']:.0f}px {L['text']['color']}"
        color = {"image": (200, 80, 0), "text": (20, 110, 220)}.get(L["role"], (90, 90, 90))
        vals = [L["id"], ("└ " if "/" in L["path"] else "") + L["name"], L["kind"], role_cn[L["role"]],
                f"{L['blend_mode']} {round(L['opacity'] / 2.55)}%", fx, par]
        for (x, _), v in zip(cols, vals):
            d.text((x, y), str(v), font=font(17), fill=color if v == vals[3] else (40, 44, 52))
    y += rowh + 20
    d.text((24, y), "PHP 后端调用顺序（服务只在内网监听，PHP 用 curl 调）", font=font(22, True), fill=(20, 30, 50))
    flow = ["1. POST /api/templates            上传 PSD → 返回模板 id 和上面这张图层清单",
            "2. POST /api/templates/{id}/marks  {\"layers\": {\"106\": \"image\", \"108\": \"text\", \"112\": \"fixed\"}} → 固定层预栅格化",
            "3. POST /api/templates/{id}/render {\"images\": {\"106\": \"<base64>\"}, \"texts\": {\"108\": \"年终大促\"}} → 返回 PNG/JPG",
            "   文字超长自动缩小并在 X-Render-Warnings 头里提示；字体缺失会提示用了哪个替代字体"]
    for i, s in enumerate(flow):
        d.text((24, y + 40 + i * 32), s, font=get_font("NotoSansSC-Regular", 18)[0], fill=(40, 44, 52))
    return im.crop((0, 0, W, y + 40 + len(flow) * 32 + 20))


if __name__ == "__main__":
    main()
