"""Minimal HTTP API around engine.Template (Python standard library only, no framework).

    python server.py                    # http://127.0.0.1:8090/   (test page)
    PSD_API_KEY=xxx HOST=0.0.0.0 PORT=8090 DATA_DIR=./data python server.py

Endpoints (JSON unless noted; send header X-Api-Key when PSD_API_KEY is set):
  POST /api/templates                 body = PSD bytes (application/octet-stream) or multipart field "file"
                                      -> {id, width, height, layers:[...]}
  GET  /api/templates/{id}            -> same layer list
  POST /api/templates/{id}/marks      {"layers": {"<layer id>": "image" | "text" | "fixed" | {"role": ..., ...}}}
                                      -> layer list (fixed layers are pre-rasterised here)
  POST /api/templates/{id}/render     {"images": {"<id>": "<base64>" | {"data": "<base64>", "fit": "cover", "focus": [0.5, 0.3]}},
                                       "texts": {"<id>": "新文字" | {"text": "...", "color": "#ff0000", "fit": "shrink"}},
                                       "format": "png" | "jpg", "return": "binary" | "base64"}
                                      -> image bytes (warnings in header X-Render-Warnings, JSON, URL-encoded)
  GET  /api/templates/{id}/preview.png  merged image stored in the PSD
"""
from __future__ import annotations

import base64
import binascii
import hmac
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from collections import OrderedDict
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from engine import Template

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DATA_DIR", HERE / "data"))
API_KEY = os.environ.get("PSD_API_KEY", "")
MAX_PSD = int(os.environ.get("MAX_PSD_MB", "200")) * 1024 * 1024
MAX_JSON = int(os.environ.get("MAX_JSON_MB", "40")) * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
ID_RE = re.compile(r"^[0-9a-f]{16}$")


class Store:
    """Templates on disk (DATA/<id>/template.psd, marks.json, cache/) + small in-memory LRU."""

    def __init__(self, root: Path, size=8):
        self.root = root
        self.mem: OrderedDict[str, tuple[Template, threading.Lock]] = OrderedDict()
        self.size = size
        self.lock = threading.Lock()

    def create(self, psd_bytes: bytes) -> str:
        tid = secrets.token_hex(8)
        d = self.root / tid
        d.mkdir(parents=True)
        (d / "template.psd").write_bytes(psd_bytes)
        try:
            Template(d / "template.psd")
        except Exception as e:  # not a readable PSD
            for f in d.iterdir():
                f.unlink()
            d.rmdir()
            raise ValueError(f"PSD 读取失败：{e}") from e
        return tid

    def get(self, tid: str) -> tuple[Template, threading.Lock]:
        if not ID_RE.match(tid) or not (self.root / tid / "template.psd").is_file():
            raise FileNotFoundError(tid)
        with self.lock:
            if tid in self.mem:
                self.mem.move_to_end(tid)
                return self.mem[tid]
            d = self.root / tid
            mf = d / "marks.json"
            marks = json.loads(mf.read_text(encoding="utf-8")) if mf.is_file() else {}
            item = (Template(d / "template.psd", marks=marks, cache_dir=d / "cache"), threading.Lock())
            self.mem[tid] = item
            while len(self.mem) > self.size:
                self.mem.popitem(last=False)
            return item

    def save_marks(self, tid: str, marks: dict):
        (self.root / tid / "marks.json").write_text(json.dumps(marks, ensure_ascii=False, indent=1), encoding="utf-8")


STORE = Store(DATA)


def decode_image(v) -> Image.Image:
    if isinstance(v, str) and v.startswith("data:"):
        v = v.split(",", 1)[1]
    try:
        raw = base64.b64decode(v, validate=False)
        im = Image.open(io.BytesIO(raw))
        if im.width * im.height > MAX_IMAGE_PIXELS:
            raise ValueError("图片像素太大")
        im.load()
        return im
    except (binascii.Error, UnidentifiedImageError, OSError) as e:
        raise ValueError(f"图片无法解析：{e}") from e


class Handler(BaseHTTPRequestHandler):
    server_version = "psd-template-render/0.1"

    # ---------- helpers
    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj, headers=None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), headers=headers)

    def _err(self, code, msg):
        self._json(code, {"error": msg})

    def _body(self, limit) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise OverflowError
        return self.rfile.read(n)

    def _auth(self) -> bool:
        if not API_KEY:
            return True
        return hmac.compare_digest(self.headers.get("X-Api-Key", ""), API_KEY)

    def log_message(self, fmt, *args):
        print("%s %s" % (time.strftime("%H:%M:%S"), fmt % args))

    # ---------- routes
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send(200, (HERE / "static" / "index.html").read_bytes(), "text/html; charset=utf-8")
        if not self._auth():
            return self._err(401, "X-Api-Key 不对")
        m = re.match(r"^/api/templates/([^/]+)(/preview\.png)?$", path)
        if not m:
            return self._err(404, "not found")
        try:
            t, lock = STORE.get(m.group(1))
        except FileNotFoundError:
            return self._err(404, "模板不存在")
        with lock:
            if m.group(2):
                buf = io.BytesIO()
                t.psd.topil().save(buf, "PNG")
                return self._send(200, buf.getvalue(), "image/png")
            return self._json(200, {"id": m.group(1), **t.info()})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._auth():
            return self._err(401, "X-Api-Key 不对")
        try:
            if path == "/api/templates":
                return self._upload()
            m = re.match(r"^/api/templates/([^/]+)/(marks|render)$", path)
            if not m:
                return self._err(404, "not found")
            t, lock = STORE.get(m.group(1))
            body = json.loads(self._body(MAX_JSON) or b"{}")
            with lock:
                if m.group(2) == "marks":
                    t.set_marks(body.get("layers", {}))
                    STORE.save_marks(m.group(1), t.marks)
                    n = t.prerender()
                    return self._json(200, {"id": m.group(1), "prerendered_runs": n, **t.info()})
                return self._render(t, body)
        except FileNotFoundError:
            return self._err(404, "模板不存在")
        except OverflowError:
            return self._err(413, "请求太大")
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            return self._err(400, str(e).strip("'\""))

    def _upload(self):
        raw = self._body(MAX_PSD)
        ctype = self.headers.get("Content-Type", "")
        if ctype.startswith("multipart/form-data"):
            msg = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + raw)
            raw = b""
            for part in msg.iter_parts():
                if part.get_param("name", header="content-disposition") == "file":
                    raw = part.get_payload(decode=True)
        if not raw.startswith(b"8BPS"):
            raise ValueError("不是 PSD 文件")
        tid = STORE.create(raw)
        t, lock = STORE.get(tid)
        with lock:
            return self._json(200, {"id": tid, **t.info()})

    def _render(self, t: Template, body: dict):
        images = {}
        for k, v in (body.get("images") or {}).items():
            spec = v if isinstance(v, dict) else {"data": v}
            images[k] = {"image": decode_image(spec["data"]), "fit": spec.get("fit"), "focus": spec.get("focus")}
        texts = body.get("texts") or {}
        t0 = time.time()
        im, warns = t.render(images=images, texts=texts, background=body.get("background"))
        fmt = (body.get("format") or "png").lower()
        buf = io.BytesIO()
        if fmt in ("jpg", "jpeg"):
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.getchannel("A"))
            bg.save(buf, "JPEG", quality=int(body.get("quality", 90)))
            ctype = "image/jpeg"
        else:
            im.save(buf, "PNG")
            ctype = "image/png"
        ms = int((time.time() - t0) * 1000)
        if body.get("return") == "base64":
            return self._json(200, {"image": base64.b64encode(buf.getvalue()).decode(), "content_type": ctype,
                                    "warnings": warns, "ms": ms})
        return self._send(200, buf.getvalue(), ctype, {
            "X-Render-Warnings": urllib.parse.quote(json.dumps(warns, ensure_ascii=False)), "X-Render-Ms": str(ms)})


def make_server(host="127.0.0.1", port=8090):
    DATA.mkdir(parents=True, exist_ok=True)
    return ThreadingHTTPServer((host, port), Handler)


if __name__ == "__main__":
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8090"))
    srv = make_server(host, port)
    print(f"psd-template-render on http://{host}:{port}/  data={DATA}  api_key={'on' if API_KEY else 'off'}")
    srv.serve_forever()
