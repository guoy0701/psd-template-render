# psd-template-render

服务端 PSD 模板替换合成：后台上传分层 PSD → 自动读出全部图层 → 管理员把图层标成「固定 / 可换图 / 可改字」→ 用户上传图片、改文字 → 服务端按原模板的蒙版、混合模式、图层样式重新合成，输出 PNG/JPG。纯渲染，不调 AI 绘图，不依赖浏览器。

- Python 3.10+，依赖只有 `psd-tools`、`Pillow`、`numpy`；HTTP 接口只用标准库。
- 给 PHP、Java、Node 等任意后端用 HTTP 调用，见下方「PHP 怎么调」和 `php_example.php`。
- 自带 3 套脚本合成的样例 PSD（海报、电商主图、活动横幅）、12 项自动测试、像素比对报告。

![原模板](docs/1_原模板.png)
![换图改字后](docs/2_换图改字后.png)
![像素比对](docs/3_像素比对.png)
![图层清单](docs/4_图层清单与接口.png)

## 快速开始

```bash
pip install -r requirements.txt
python make_samples.py          # 生成 samples/ 下 3 个样例 PSD 和替换用图片
python compare.py               # 像素比对 + 生成 docs/ 下的截图和 report.md
python -m unittest discover -s tests -v
python server.py                # 打开 http://127.0.0.1:8090/ ，是一个可直接上传 PSD 试用的测试页
```

## 怎么做的

1. **读图层**：用 psd-tools 读取图层树、位置、混合模式、不透明度、填充不透明度、像素蒙版、剪贴蒙版、图层样式描述符（lfx2），以及文字图层的文字、字体、字号、颜色、对齐方式、行距、字距、段落框（TySh / EngineData）。
2. **标记**：文字图层默认「可改字」，名字以「替换 / 换图 / img / photo」开头的图层和智能对象默认「可换图」，其余默认「固定」。管理员可以改，标记存成 `marks.json`。
3. **固定层预栅格化**：从底往上，把连续的固定图层合并成一张底图并缓存到磁盘。最底下那一段一定能合并；中间段只有全是「正常」混合时才合并，否则每次实时合成，保证结果不变。缓存命中后，一次换图改字合成约 0.3～0.5 秒（750×1100～1080×608）。
4. **换图**：上传的图片按替换框（图层范围，或标记里指定的 `frame`）用 cover 方式缩放并居中裁剪，可传 `focus` 指定保留哪一块，也可以用 contain 留白。替换后保留原图层的蒙版、剪贴蒙版、混合模式、不透明度和图层样式。占位图本身不是矩形（比如圆形）时，自动按占位图的形状裁剪。
5. **改字**：按 PSD 里的字体名找字体文件，字号、颜色、对齐、行距、字距照原样，用 FreeType 重新排版。点文字超出安全宽度、段落文字超出文本框时，自动缩小字号，并在提示信息里写明。投影、外发光、描边、颜色叠加、渐变叠加都是自己按 Photoshop 的参数实现的。
6. **合成**：numpy 浮点运算，按 W3C/PDF 规范的可分离混合公式，从底往上合成。

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/templates` | 请求体直接放 PSD 二进制（`application/octet-stream`），或 multipart 字段 `file`。返回 `{id, width, height, layers}` |
| GET | `/api/templates/{id}` | 图层清单 |
| POST | `/api/templates/{id}/marks` | `{"layers": {"106": "image", "108": "text", "112": "fixed"}}`，值也可以写成对象：`{"role": "image", "fit": "cover", "focus": [0.5, 0.3], "frame": [x, y, w, h], "shape": "auto/rect/layer"}`，文字层可加 `max_width`、`fit: "none"` |
| POST | `/api/templates/{id}/render` | `{"images": {"106": "<base64>"}, "texts": {"108": "新标题"}, "format": "png/jpg", "return": "binary/base64"}`，返回图片；提示信息放在响应头 `X-Render-Warnings`（URL 编码的 JSON 数组） |
| GET | `/api/templates/{id}/preview.png` | PSD 自带的合成预览 |

图层清单每一项包含：`id`、`name`、`path`、`kind`（pixel/type/group/smartobject/shape…）、`role`、`bbox`、`blend_mode`、`opacity`、`clipping`、`has_mask`、`effects`，以及 `unsupported`（这个图层用到了哪些暂不支持的效果）。文字层另有 `text`（内容、字体、字号、颜色、对齐、段落框），可换图层另有 `frame`（x、y、宽、高、比例），小程序端可以按这个比例让用户裁图。

环境变量：`PSD_API_KEY`（设置后请求必须带 `X-Api-Key` 头）、`HOST`/`PORT`（默认 127.0.0.1:8090）、`DATA_DIR`、`MAX_PSD_MB`（默认 200）、`MAX_JSON_MB`（默认 40）、`PSD_FONT_DIRS`、`PSD_FONT_MAP`。

### PHP 怎么调

渲染服务只在内网监听。小程序请求 PHP，PHP 负责鉴权、会员和计费，再用 curl 调渲染服务：

1. 后台上传：`POST /api/templates`，`CURLOPT_POSTFIELDS => file_get_contents($psd)`，拿到 `id` 和图层清单，存进模板表。
2. 后台保存标记：`POST /api/templates/{id}/marks`。
3. 用户合成：`POST /api/templates/{id}/render`，图片 `base64_encode` 后放进 JSON，返回的二进制直接存成文件或交给 OSS。

完整代码见 `php_example.php`。

## 支持的效果

| 类别 | 支持 |
|---|---|
| 图层 | 像素图层；形状图层、智能对象、栅格化文字用 PSD 内已存的像素；隐藏图层跳过 |
| 图层组 | 穿透和其他混合模式（非穿透时隔离合成）；组不透明度；组蒙版 |
| 不透明度 | 图层不透明度、填充不透明度（填充不透明度不影响投影、描边、外发光） |
| 蒙版 | 像素蒙版（含羽化、默认色），停用的蒙版忽略；剪贴蒙版（可换图层作为被剪贴层，例如圆形头像） |
| 混合模式 | 正常、正片叠底、滤色、叠加、变暗、变亮、颜色减淡、颜色加深、线性减淡（添加）、线性加深、强光、柔光、差值、排除 |
| 投影 | 颜色、不透明度、角度、距离、大小、扩展、混合模式 |
| 外发光 | 纯色、不透明度、大小、扩展、混合模式 |
| 描边 | 纯色；外部描边按圆形结构元素膨胀，效果准确；居中、内部描边是近似实现 |
| 颜色叠加 | 颜色、不透明度、混合模式 |
| 渐变叠加 | 线性渐变：多色标、角度、缩放、反向、与图层对齐 |
| 文字 | 点文字、段落文字（框内自动换行：中文逐字断行，英文按词）；字体、字号（含变换缩放）、颜色、左中右对齐、行距、字距、仿粗体；超长自动缩小；接口可临时改颜色 |
| 换图 | cover / contain、焦点、蒙版、占位图形状、保留原图层的混合模式和样式；自动按 EXIF 转正方向 |
| 性能 | 固定层预栅格化并缓存到磁盘；模板对象在内存里做 LRU 缓存 |

## 暂不支持 / 近似处理

遇到下面这些情况不会报错：在图层清单的 `unsupported` 和合成结果的提示信息里写明，再按说明的方式降级处理。

- **调整图层**（曲线、色相/饱和度、色阶等）：忽略。
- **非可分离混合模式**（色相、饱和度、颜色、明度）、溶解、深色/浅色：按正常处理。
- **图层样式**：斜面和浮雕、内阴影、内发光、光泽、图案叠加、渐变/图案描边、等高线、杂色、图层组上的样式不支持。非线性渐变（径向、角度、对称、菱形）按线性处理；渐变的透明度色标忽略。
- **文字**：变形文字（warp）、路径文字、竖排、旋转或斜切（按水平排版）、同一图层多种字号颜色混排（改字后统一按第一段样式）、下划线、删除线、全部大写、基线偏移、OpenType 特性都不支持。Photoshop 的排版引擎和 FreeType 在字形边缘抗锯齿、字距微调上会有 1～2 像素差别。
- **智能对象**：按框整体替换，不还原智能对象内部的透视或变形；智能滤镜不支持。
- **矢量蒙版**：只用 PSD 里已经栅格化的像素，不重新按路径生成。
- **字体**：商用字体（方正、汉仪等）需要甲方提供有授权的字体文件，放进 `fonts/`，在 `fonts/fonts.json` 里把 PSD 里的字体名对应到文件。找不到字体时用思源黑体（Noto Sans SC）代替，并给出提示。
- **画板、CMYK、16 位 PSD**：psd-tools 能读，但这里没有专门验证。

## 像素比对说明（要看清楚）

`samples/` 里的 PSD 是 `make_samples.py` 用 psd-tools 写的真分层文件：带文字图层、图层样式描述符、蒙版和剪贴，但不是用 Photoshop 做的。每个 PSD 里存的「原合成图」，是 `make_samples.py` 里一套独立的参考绘制器画出来的：描边用几何图形和 FreeType 描边器，混合用 ImageChops。引擎不读这段代码，只从 PSD 里读出图层和样式参数后重新合成。

所以这个比对能证明「从 PSD 读参数 → 重排文字 → 套样式 → 合成」整条链路是对的：剩下的差异集中在描边边缘，因为两边的描边算法不同。它**不能**代替用真实 Photoshop 文件验收。真实文件里的文字由 Photoshop 自己的排版引擎栅格化，差异会比这里大一些，具体要用甲方提供的样例 PSD 逐个比对，`compare.py` 可以直接复用。

当前结果见 `docs/report.md`：三套模板的差异像素分别为 0.49%、0.00%、0.16%（容差 16/255）。电商主图是 0.00%，因为这套模板里没有描边，参考图和引擎用的又是同一个 FreeType 栅格化文字。

## 部署（Linux）

```bash
apt install fonts-noto-cjk          # 或把授权字体放进 fonts/
pip install -r requirements.txt
PSD_API_KEY=换成随机串 HOST=127.0.0.1 PORT=8090 DATA_DIR=/srv/psd-data python server.py
```

用 systemd 或 supervisor 守护即可。只在内网监听，由 PHP 调用；需要公网访问时在前面加 nginx，并限制请求体大小。

## 许可

MIT。样例图片和 PSD 都由脚本生成，不含第三方素材；没有打包任何字体文件。

## 作者

格里灰丝 · [myagilab.com](https://myagilab.com)：做 AI 落地和业务自动化。有问题欢迎提 Issue。
