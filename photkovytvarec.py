#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Photkovytvářeč — grafický editor ze sady VLČR Kancelář.

Vrstvy (rastrové, textové, tvarové), režimy prolnutí, výběry, štětce, výplně,
barevné úpravy a filtry s náhledem, historie změn a vlastní formát .vlcr (VLCRGRAF).

Požadavky: Python 3.9+, PyQt5 >= 5.15, numpy
Spuštění:  python photkovytvarec.py [soubor.vlcr | obrázek.png]
"""
from __future__ import annotations

import base64
import datetime as dt
import importlib.util
import json
import math
import os
import struct
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

# ---------------------------------------------------------------------------
# Informace o aplikaci a příprava na GitHub releases
# ---------------------------------------------------------------------------
APP_NAME = "Photkovytvářeč"
APP_ID = "photkovytvarec"
APP_VERSION = "0.1.0"                    # při releasu se přepisuje z tagu
GITHUB_REPO = "chznhs-spec/kancelar"
UPDATES_ENABLED = False                  # aktualizace řeší rozcestník (main.py + updater.py)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
LOGO_PATH = os.path.join(APP_DIR, "loga", "photkovytvarec.png")


# ==== JÁDRO ZPRACOVÁNÍ OBRAZU (numpy, bez Qt) ===============================
# Pole jsou uint8 RGBA s PŘÍMÝM (nepředmnoženým) alfa kanálem, tvar (výška, šířka, 4).
def _clamp8(a):
    return np.clip(np.rint(a), 0, 255).astype(np.uint8)


def _join(rgb, alpha):
    out = np.empty(rgb.shape[:2] + (4,), np.uint8)
    out[..., :3] = _clamp8(rgb)
    out[..., 3] = alpha
    return out


def brightness_contrast(arr, brightness=0.0, contrast=0.0):
    """brightness a contrast v rozsahu -100..100."""
    rgb = arr[..., :3].astype(np.float32)
    c = float(contrast) * 2.55
    factor = (259.0 * (c + 255.0)) / (255.0 * (259.0 - c))
    rgb = factor * (rgb - 128.0) + 128.0 + float(brightness) * 2.55
    return _join(rgb, arr[..., 3])


def _rgb_to_hsv(rgb):
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    mx, mn = rgb.max(-1), rgb.min(-1)
    d = mx - mn
    h = np.zeros_like(mx)
    m = d > 1e-6
    rc = (mx == r) & m
    gc = (mx == g) & m & ~rc
    bc = m & ~rc & ~gc
    h[rc] = ((g - b)[rc] / d[rc]) % 6.0
    h[gc] = (b - r)[gc] / d[gc] + 2.0
    h[bc] = (r - g)[bc] / d[bc] + 4.0
    s = np.where(mx > 1e-6, d / np.maximum(mx, 1e-6), 0.0)
    return h / 6.0, s, mx


def _hsv_to_rgb(h, s, v):
    h6 = (h % 1.0) * 6.0
    i = np.floor(h6).astype(np.int64) % 6
    f = h6 - np.floor(h6)
    p, q, t = v * (1 - s), v * (1 - f * s), v * (1 - (1 - f) * s)
    r = np.choose(i, [v, q, p, p, t, v])
    g = np.choose(i, [t, v, v, q, p, p])
    b = np.choose(i, [p, p, t, v, v, q])
    return np.stack([r, g, b], axis=-1)


def hue_saturation(arr, hue=0.0, saturation=0.0, lightness=0.0):
    """hue -180..180 (stupně), saturation a lightness -100..100."""
    rgb = arr[..., :3].astype(np.float32) / 255.0
    h, s, v = _rgb_to_hsv(rgb)
    h = (h + float(hue) / 360.0) % 1.0
    s = np.clip(s * (1.0 + float(saturation) / 100.0), 0.0, 1.0)
    out = _hsv_to_rgb(h, s, v)
    lt = float(lightness) / 100.0
    out = out + (1.0 - out) * lt if lt > 0 else out * (1.0 + lt)
    return _join(np.clip(out, 0, 1) * 255.0, arr[..., 3])


def levels(arr, black=0, white=255, gamma=1.0):
    black, white = int(black), max(int(white), int(black) + 1)
    x = (np.arange(256, dtype=np.float32) - black) / float(white - black)
    lut = _clamp8(np.clip(x, 0, 1) ** (1.0 / max(0.05, float(gamma))) * 255.0)
    out = arr.copy()
    out[..., :3] = lut[arr[..., :3]]
    return out


def invert(arr):
    out = arr.copy()
    out[..., :3] = 255 - arr[..., :3]
    return out


def grayscale(arr):
    rgb = arr[..., :3].astype(np.float32)
    g = rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114
    return _join(np.stack([g, g, g], -1), arr[..., 3])


def sepia(arr):
    rgb = arr[..., :3].astype(np.float32)
    m = np.array([[0.393, 0.769, 0.189], [0.349, 0.686, 0.168], [0.272, 0.534, 0.131]], np.float32)
    return _join(rgb @ m.T, arr[..., 3])


def threshold(arr, level=128):
    g = grayscale(arr)[..., 0]
    v = np.where(g >= int(level), 255, 0).astype(np.uint8)
    out = arr.copy()
    out[..., 0] = out[..., 1] = out[..., 2] = v
    return out


def posterize(arr, levels_count=4):
    n = max(2, int(levels_count))
    step = 255.0 / (n - 1)
    out = arr.copy()
    out[..., :3] = _clamp8(np.rint(arr[..., :3] / step) * step)
    return out


def _box_blur_axis(a, r, axis):
    if r <= 0:
        return a
    a = np.moveaxis(a, axis, 0)
    p = np.pad(a, [(r, r)] + [(0, 0)] * (a.ndim - 1), mode="edge")
    c = np.cumsum(p, axis=0, dtype=np.float64)
    c = np.concatenate([np.zeros((1,) + c.shape[1:]), c], axis=0)
    k = 2 * r + 1
    out = (c[k:] - c[:-k]) / k
    return np.moveaxis(out.astype(np.float32), 0, axis)


def gaussian_blur(arr, radius=4.0):
    """Přibližný Gaussův rozptyl (3x box blur) s ohledem na průhlednost."""
    if radius <= 0:
        return arr.copy()
    r = max(1, int(round(float(radius) * 0.58)))
    alpha = arr[..., 3:4].astype(np.float32) / 255.0
    pre = np.concatenate([arr[..., :3].astype(np.float32) * alpha, alpha], axis=-1)
    for _ in range(3):
        pre = _box_blur_axis(_box_blur_axis(pre, r, 0), r, 1)
    a = pre[..., 3:4]
    rgb = np.where(a > 1e-4, pre[..., :3] / np.maximum(a, 1e-4), 0.0)
    return _join(rgb, _clamp8(a[..., 0] * 255.0))


def sharpen(arr, amount=1.0, radius=2.0):
    """Maskování neostrosti (unsharp mask)."""
    blurred = gaussian_blur(arr, radius).astype(np.float32)
    rgb = arr[..., :3].astype(np.float32)
    return _join(rgb + float(amount) * (rgb - blurred[..., :3]), arr[..., 3])


def add_noise(arr, amount=20.0, mono=True, seed=None):
    rng = np.random.default_rng(seed)
    shape = arr.shape[:2] + ((1,) if mono else (3,))
    noise = rng.normal(0.0, float(amount), shape).astype(np.float32)
    return _join(arr[..., :3].astype(np.float32) + noise, arr[..., 3])


def pixelate(arr, size=8):
    size = max(1, int(size))
    h, w = arr.shape[:2]
    ph, pw = (-h) % size, (-w) % size
    p = np.pad(arr.astype(np.float32), ((0, ph), (0, pw), (0, 0)), mode="edge")
    hh, ww = p.shape[0] // size, p.shape[1] // size
    small = p.reshape(hh, size, ww, size, 4).mean(axis=(1, 3))
    big = np.repeat(np.repeat(small, size, axis=0), size, axis=1)[:h, :w]
    return _clamp8(big)


def vignette(arr, strength=50.0):
    h, w = arr.shape[:2]
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    d = np.sqrt(((x - w / 2.0) / (w / 2.0)) ** 2 + ((y - h / 2.0) / (h / 2.0)) ** 2) / math.sqrt(2.0)
    f = 1.0 - np.clip(d, 0, 1) ** 2 * (float(strength) / 100.0)
    return _join(arr[..., :3].astype(np.float32) * f[..., None], arr[..., 3])


def convolve3(arr, kernel, bias=0.0):
    k = np.asarray(kernel, np.float32).reshape(3, 3)
    rgb = np.pad(arr[..., :3].astype(np.float32), ((1, 1), (1, 1), (0, 0)), mode="edge")
    h, w = arr.shape[:2]
    out = np.zeros((h, w, 3), np.float32)
    for dy in range(3):
        for dx in range(3):
            out += k[dy, dx] * rgb[dy:dy + h, dx:dx + w]
    return _join(out + bias, arr[..., 3])


def emboss(arr):
    return convolve3(arr, [-2, -1, 0, -1, 1, 1, 0, 1, 2], 0.0)


def edge_detect(arr):
    return convolve3(arr, [-1, -1, -1, -1, 8, -1, -1, -1, -1], 0.0)


def flood_fill_mask(arr, x, y, tolerance=32, contiguous=True):
    """Maska (bool) pixelů podobných pixelu [y, x]; contiguous = jen souvislá oblast."""
    h, w = arr.shape[:2]
    if not (0 <= x < w and 0 <= y < h):
        return np.zeros((h, w), bool)
    seed = arr[y, x].astype(np.int16)
    match = np.abs(arr.astype(np.int16) - seed).max(axis=2) <= int(tolerance)
    if not contiguous:
        return match
    visited = np.zeros((h, w), bool)
    out = np.zeros((h, w), bool)
    stack = [(x, y)]
    while stack:
        cx, cy = stack.pop()
        if visited[cy, cx] or not match[cy, cx]:
            continue
        row = match[cy]
        f = np.flatnonzero(~row[:cx])
        left = int(f[-1]) + 1 if f.size else 0
        f = np.flatnonzero(~row[cx:])
        right = cx + int(f[0]) - 1 if f.size else w - 1
        visited[cy, left:right + 1] = True
        out[cy, left:right + 1] = True
        for ny in (cy - 1, cy + 1):
            if 0 <= ny < h:
                seg = match[ny, left:right + 1] & ~visited[ny, left:right + 1]
                idx = np.flatnonzero(seg)
                if idx.size:
                    starts = idx[np.r_[0, np.flatnonzero(np.diff(idx) != 1) + 1]]
                    stack.extend((left + int(s), ny) for s in starts)
    return out


def blend_with_mask(original, result, mask):
    """Výsledek se použije jen tam, kde je maska (0..1, tvar výška x šířka)."""
    if mask is None:
        return result
    m = np.clip(mask.astype(np.float32), 0, 1)[..., None]
    return _clamp8(original.astype(np.float32) * (1 - m) + result.astype(np.float32) * m)


def fill_mask_with_color(arr, mask, rgba):
    out = arr.copy()
    out[mask] = np.array(rgba, np.uint8)
    return out


# ==== FORMÁT SOUBORU .vlcr (VLCRGRAF) =======================================
MAGIC = b"VLCRGRAF"
FORMAT_VERSION = 1
HEADER_SIZE = 14
MAX_FILE_BYTES = 500 * 1024 * 1024
MAX_METADATA_BYTES = 1024 * 1024


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def container_bytes(title: str, payload: dict, created: Optional[str] = None) -> bytes:
    meta = {
        "app": APP_ID, "application": "graphics", "aplikace": "grafika",
        "type": "image", "format": "raster", "container_format": MAGIC.decode("ascii"),
        "container_version": FORMAT_VERSION, "generator": f"{APP_NAME} {APP_VERSION}",
        "title": (title or "Nepojmenovaná grafika").strip(), "created": created or _now(),
        "modified": _now(), "width": payload.get("width"), "height": payload.get("height"),
        "layer_count": len(payload.get("layers", [])), "content_encoding": "zlib+json",
    }
    meta_raw = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body = zlib.compress(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6)
    return MAGIC + struct.pack(">HI", FORMAT_VERSION, len(meta_raw)) + meta_raw + body


def parse_container(data: bytes):
    """-> (metadata, payload). Při chybě ValueError."""
    if len(data) < HEADER_SIZE or data[:8] != MAGIC:
        raise ValueError("Toto není soubor Photkovytvářeče (.vlcr).")
    version, meta_len = struct.unpack(">HI", data[8:14])
    if version != FORMAT_VERSION:
        raise ValueError(f"Nepodporovaná verze souboru: {version}.")
    if not 0 < meta_len <= MAX_METADATA_BYTES or HEADER_SIZE + meta_len > len(data):
        raise ValueError("Hlavička souboru je poškozená.")
    meta = json.loads(data[14:14 + meta_len].decode("utf-8"))
    if str(meta.get("app", "")).lower() != APP_ID:
        raise ValueError("Soubor nepatří Photkovytvářeči.")
    dec = zlib.decompressobj()
    try:
        raw = dec.decompress(data[14 + meta_len:], MAX_FILE_BYTES + 1) + dec.flush()
    except zlib.error as e:
        raise ValueError(f"Obsah souboru je poškozený ({e}).")
    if len(raw) > MAX_FILE_BYTES or not dec.eof:
        raise ValueError("Obsah souboru je poškozený nebo příliš velký.")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("layers"), list):
        raise ValueError("Soubor neobsahuje vrstvy.")
    return meta, payload
# ==== KONEC JÁDRA ===========================================================


# ===========================================================================
# UŽIVATELSKÉ ROZHRANÍ (PyQt5)
# ===========================================================================
from PyQt5.QtCore import (
    Qt, QBuffer, QByteArray, QIODevice, QPointF, QRect, QRectF, QSettings, QSize, QSizeF, QTimer, QUrl,
    pyqtSignal
)
from PyQt5.QtGui import (
    QBrush, QColor, QCursor, QFont, QFontMetrics, QIcon, QImage, QKeySequence, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap, QPolygonF, QRadialGradient, QTransform
)
from PyQt5.QtWidgets import (
    QAbstractItemView, QAction, QActionGroup, QApplication, QCheckBox, QColorDialog, QComboBox,
    QDialog, QDialogButtonBox, QDockWidget, QFileDialog, QFontComboBox, QFormLayout, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
    QMenu, QPlainTextEdit, QPushButton, QSlider, QSpinBox, QToolBar, QVBoxLayout, QWidget
)
from PyQt5.QtPrintSupport import QPrinter

MAX_DIM = 20000
FMT = QImage.Format_ARGB32_Premultiplied

BLEND_MODES = [
    ("Normální", "normal", QPainter.CompositionMode_SourceOver),
    ("Násobení", "multiply", QPainter.CompositionMode_Multiply),
    ("Obrazovka", "screen", QPainter.CompositionMode_Screen),
    ("Překrytí", "overlay", QPainter.CompositionMode_Overlay),
    ("Ztmavit", "darken", QPainter.CompositionMode_Darken),
    ("Zesvětlit", "lighten", QPainter.CompositionMode_Lighten),
    ("Zesvětlení barev", "dodge", QPainter.CompositionMode_ColorDodge),
    ("Ztmavení barev", "burn", QPainter.CompositionMode_ColorBurn),
    ("Tvrdé světlo", "hardlight", QPainter.CompositionMode_HardLight),
    ("Měkké světlo", "softlight", QPainter.CompositionMode_SoftLight),
    ("Rozdíl", "difference", QPainter.CompositionMode_Difference),
    ("Vyloučení", "exclusion", QPainter.CompositionMode_Exclusion),
]
BLEND_BY_KEY = {k: m for _, k, m in BLEND_MODES}
PALETTE = ["#000000", "#404040", "#808080", "#C0C0C0", "#FFFFFF", "#7F0000", "#E51400", "#FA6800",
           "#F0A30A", "#FFE000", "#A4C400", "#60A917", "#008A00", "#00ABA9", "#1BA1E2", "#0050EF",
           "#6A00FF", "#AA00FF", "#F472D0", "#D80073", "#A20025", "#825A2C", "#6D8764", "#76608A"]


def app_icon() -> QIcon:
    if os.path.isfile(LOGO_PATH):
        return QIcon(LOGO_PATH)
    pm = QPixmap(64, 64)
    pm.fill(QColor("#9F00A7"))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor("#FFD54F"))
    p.setPen(Qt.NoPen)
    p.drawEllipse(14, 14, 36, 36)
    p.setBrush(QColor("#1BA1E2"))
    p.drawEllipse(30, 30, 24, 24)
    p.end()
    return QIcon(pm)


def qimage_to_array(img: QImage):
    img = img.convertToFormat(QImage.Format_RGBA8888)
    w, h = img.width(), img.height()
    ptr = img.constBits()
    ptr.setsize(img.sizeInBytes())
    return np.frombuffer(ptr, np.uint8).reshape(h, img.bytesPerLine() // 4, 4)[:, :w, :].copy()


def array_to_qimage(arr) -> QImage:
    arr = np.ascontiguousarray(arr, dtype=np.uint8)
    h, w = arr.shape[:2]
    return QImage(arr.data, w, h, 4 * w, QImage.Format_RGBA8888).copy().convertToFormat(FMT)


def transparent_image(w, h) -> QImage:
    img = QImage(max(1, int(w)), max(1, int(h)), FMT)
    img.fill(Qt.transparent)
    return img


def png_b64(img: QImage) -> str:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return base64.b64encode(bytes(ba)).decode("ascii")


def image_from_b64(text: str) -> QImage:
    img = QImage.fromData(base64.b64decode(text.encode("ascii"), validate=True), "PNG")
    if img.isNull() or img.width() > MAX_DIM or img.height() > MAX_DIM:
        raise ValueError("Vrstva obsahuje neplatný nebo příliš velký obrázek.")
    return img.convertToFormat(FMT)


# --- obsah textových a tvarových vrstev ---------------------------------------
def render_text_image(p: dict) -> QImage:
    font = QFont(p.get("family") or "Segoe UI", int(p.get("size", 48)))
    font.setBold(bool(p.get("bold")))
    font.setItalic(bool(p.get("italic")))
    text = str(p.get("text", "")) or " "
    align = {"left": Qt.AlignLeft, "center": Qt.AlignHCenter, "right": Qt.AlignRight}.get(p.get("align", "left"), Qt.AlignLeft)
    flags = int(align) | int(Qt.AlignTop) | int(Qt.TextDontClip)
    rect = QFontMetrics(font).boundingRect(QRect(0, 0, 100000, 100000), flags, text)
    img = transparent_image(rect.width() + 20, rect.height() + 20)
    painter = QPainter(img)
    painter.setRenderHint(QPainter.TextAntialiasing)
    painter.setFont(font)
    painter.setPen(QColor(p.get("color", "#000000")))
    painter.drawText(QRect(10, 10, rect.width(), rect.height()), flags, text)
    painter.end()
    return img


def render_shape_image(p: dict) -> QImage:
    sw = float(p.get("stroke_w", 0))
    pad = int(math.ceil(sw / 2.0)) + 3
    w, h = max(1, int(p.get("w", 10))), max(1, int(p.get("h", 10)))
    img = transparent_image(w + 2 * pad, h + 2 * pad)
    painter = QPainter(img)
    painter.setRenderHint(QPainter.Antialiasing)
    stroke, fill = p.get("stroke"), p.get("fill")
    painter.setPen(QPen(QColor(stroke), sw, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin) if stroke and sw > 0 else Qt.NoPen)
    painter.setBrush(QBrush(QColor(fill)) if fill else Qt.NoBrush)
    r = QRectF(pad, pad, w, h)
    shape = p.get("shape", "rect")
    if shape == "ellipse":
        painter.drawEllipse(r)
    elif shape == "line":
        a, b = (QPointF(pad, pad + h), QPointF(pad + w, pad)) if p.get("flip") else (QPointF(pad, pad), QPointF(pad + w, pad + h))
        painter.setPen(QPen(QColor(stroke or fill or "#000000"), max(1.0, sw), Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(a, b)
    elif shape == "triangle":
        painter.drawPolygon(QPolygonF([QPointF(pad + w / 2, pad), QPointF(pad + w, pad + h), QPointF(pad, pad + h)]))
    elif shape == "star":
        pts = []
        for i in range(10):
            ang = -math.pi / 2 + i * math.pi / 5
            rr = 0.5 if i % 2 == 0 else 0.21
            pts.append(QPointF(pad + w / 2 + math.cos(ang) * w * rr, pad + h / 2 + math.sin(ang) * h * rr))
        painter.drawPolygon(QPolygonF(pts))
    else:
        rad = float(p.get("radius", 0))
        painter.drawRoundedRect(r, rad, rad) if rad > 0 else painter.drawRect(r)
    painter.end()
    return img


class Layer:
    def __init__(self, name, image, kind="raster", params=None):
        self.name, self.image, self.kind = name, image, kind
        self.params = params or {}
        self.visible, self.locked, self.opacity, self.blend = True, False, 1.0, "normal"
        self.x = self.y = 0

    def clone(self):
        c = Layer(self.name, QImage(self.image), self.kind, dict(self.params))
        c.visible, c.locked, c.opacity, c.blend, c.x, c.y = self.visible, self.locked, self.opacity, self.blend, self.x, self.y
        return c

    def rect(self) -> QRect:
        return QRect(self.x, self.y, self.image.width(), self.image.height())

    def rerender(self):
        if self.kind == "text":
            self.image = render_text_image(self.params)
        elif self.kind == "shape":
            self.image = render_shape_image(self.params)

    def to_dict(self):
        return {"kind": self.kind, "name": self.name, "visible": self.visible, "locked": self.locked,
                "opacity": self.opacity, "blend": self.blend, "x": self.x, "y": self.y,
                "params": self.params, "png": png_b64(self.image)}

    @staticmethod
    def from_dict(d):
        layer = Layer(str(d.get("name", "Vrstva")), image_from_b64(d["png"]), str(d.get("kind", "raster")),
                      d.get("params") if isinstance(d.get("params"), dict) else {})
        layer.visible, layer.locked = bool(d.get("visible", True)), bool(d.get("locked", False))
        layer.opacity = max(0.0, min(1.0, float(d.get("opacity", 1.0))))
        layer.blend = d.get("blend") if d.get("blend") in BLEND_BY_KEY else "normal"
        layer.x, layer.y = int(d.get("x", 0)), int(d.get("y", 0))
        return layer


class GDoc:
    """Dokument: plátno, vrstvy, výběr a vyrovnávací paměť složeného obrazu."""

    def __init__(self, w, h):
        self.w, self.h = int(w), int(h)
        self.layers: List[Layer] = []
        self.active = 0
        self.selection: Optional[QPainterPath] = None
        self.title, self.path, self.created = "Nepojmenovaná grafika", None, None
        self.cache = transparent_image(self.w, self.h)

    # --- stav (historie) ---
    def snapshot(self):
        return {"w": self.w, "h": self.h, "layers": [l.clone() for l in self.layers], "active": self.active,
                "selection": QPainterPath(self.selection) if self.selection is not None else None}

    def restore(self, snap):
        self.w, self.h = snap["w"], snap["h"]
        self.layers = [l.clone() for l in snap["layers"]]
        self.active = snap["active"]
        self.selection = QPainterPath(snap["selection"]) if snap["selection"] is not None else None
        self.rebuild_cache()

    def active_layer(self) -> Optional[Layer]:
        return self.layers[self.active] if 0 <= self.active < len(self.layers) else None

    # --- skládání ---
    def rebuild_cache(self):
        self.cache = transparent_image(self.w, self.h)
        self.render(QRect(0, 0, self.w, self.h))

    def render(self, rect: QRect):
        rect = rect.intersected(QRect(0, 0, self.w, self.h))
        if rect.isEmpty():
            return
        p = QPainter(self.cache)
        p.setClipRect(rect)
        p.setCompositionMode(QPainter.CompositionMode_Source)
        p.fillRect(rect, Qt.transparent)
        for l in self.layers:
            if l.visible and l.opacity > 0 and l.rect().intersects(rect):
                p.setOpacity(l.opacity)
                p.setCompositionMode(BLEND_BY_KEY.get(l.blend, QPainter.CompositionMode_SourceOver))
                p.drawImage(l.x, l.y, l.image)
        p.end()

    def flattened(self, background: Optional[QColor] = None) -> QImage:
        img = QImage(self.cache)
        if background is None:
            return img
        out = QImage(self.w, self.h, FMT)
        out.fill(background)
        p = QPainter(out)
        p.drawImage(0, 0, img)
        p.end()
        return out

    def selection_mask(self, layer: Layer):
        """Maska výběru (float 0..1) v souřadnicích obrázku vrstvy, nebo None."""
        if self.selection is None:
            return None
        w, h = layer.image.width(), layer.image.height()
        img = QImage(w, h, QImage.Format_Grayscale8)
        img.fill(0)
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)
        p.translate(-layer.x, -layer.y)
        p.fillPath(self.selection, QColor(255, 255, 255))
        p.end()
        ptr = img.constBits()
        ptr.setsize(img.sizeInBytes())
        return np.frombuffer(ptr, np.uint8).reshape(h, img.bytesPerLine())[:, :w].astype(np.float32) / 255.0


# --- soubory --------------------------------------------------------------------
def doc_to_bytes(doc: GDoc) -> bytes:
    payload = {"width": doc.w, "height": doc.h, "active": doc.active, "layers": [l.to_dict() for l in doc.layers]}
    return container_bytes(doc.title, payload, doc.created)


def save_doc(doc: GDoc, path: str):
    path = os.path.abspath(path)
    if not path.lower().endswith(".vlcr"):
        path += ".vlcr"
    data = doc_to_bytes(doc)
    fd, tmp = tempfile.mkstemp(prefix=".photkovytvarec-", suffix=".tmp", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    doc.path = path
    doc.title = Path(path).stem


def load_doc(path: str) -> GDoc:
    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise ValueError("Soubor je příliš velký.")
    with open(path, "rb") as fh:
        meta, payload = parse_container(fh.read())
    w, h = int(payload.get("width", 0)), int(payload.get("height", 0))
    if not (1 <= w <= MAX_DIM and 1 <= h <= MAX_DIM):
        raise ValueError("Soubor má neplatné rozměry plátna.")
    doc = GDoc(w, h)
    doc.layers = [Layer.from_dict(d) for d in payload["layers"]]
    if not doc.layers:
        doc.layers = [Layer("Pozadí", transparent_image(w, h))]
    doc.active = max(0, min(int(payload.get("active", 0)), len(doc.layers) - 1))
    doc.path, doc.created = os.path.abspath(path), meta.get("created")
    doc.title = str(meta.get("title") or Path(path).stem)
    doc.rebuild_cache()
    return doc


def import_image_doc(path: str) -> GDoc:
    img = QImage(path)
    if img.isNull():
        raise ValueError("Soubor se nepodařilo načíst jako obrázek.")
    if img.width() > MAX_DIM or img.height() > MAX_DIM:
        raise ValueError("Obrázek je příliš velký.")
    doc = GDoc(img.width(), img.height())
    doc.layers = [Layer("Pozadí", img.convertToFormat(FMT))]
    doc.title = Path(path).stem
    doc.rebuild_cache()
    return doc


def new_doc(w, h, background: Optional[QColor]) -> GDoc:
    doc = GDoc(w, h)
    img = transparent_image(w, h)
    if background is not None:
        img.fill(background)
    doc.layers = [Layer("Pozadí", img)]
    doc.rebuild_cache()
    return doc


# ===========================================================================
# PLÁTNO A NÁSTROJE
# ===========================================================================
BRUSH_TOOLS = ("brush", "eraser", "dodge", "burn")
DRAG_TOOLS = ("select_rect", "select_ellipse", "shape_rect", "shape_ellipse", "shape_line", "gradient", "crop")


def mask_to_path(mask, ox=0, oy=0, limit=200000) -> QPainterPath:
    """Bool maska -> výběr jako cesta (sloučené vodorovné úseky)."""
    path = QPainterPath()
    for y in range(mask.shape[0]):
        idx = np.flatnonzero(mask[y])
        if not idx.size:
            continue
        breaks = np.flatnonzero(np.diff(idx) != 1) + 1
        starts, ends = idx[np.r_[0, breaks]], idx[np.r_[breaks - 1, idx.size - 1]]
        for s, e in zip(starts, ends):
            path.addRect(ox + int(s), oy + y, int(e - s + 1), 1)
        if path.elementCount() > limit:
            raise ValueError("Výběr je příliš složitý. Zvyšte toleranci nebo zvolte jiný bod.")
    return path.simplified()


class Canvas(QWidget):
    status = pyqtSignal(str)
    view_changed = pyqtSignal()

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.doc: Optional[GDoc] = None
        self.zoom, self.offset, self.tool = 1.0, QPointF(30, 30), "brush"
        self._space = self._panning = self._stroking = False
        self._pan_last = self._mouse = QPointF(-100, -100)
        self._last, self._carry = QPointF(), 0.0
        self._drag_start = self._drag_now = None
        self._lasso: List[QPointF] = []
        self._moving = None
        self._crop: Optional[QRectF] = None
        self._ants = 0
        self._stamps: Dict[tuple, QImage] = {}
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumSize(320, 220)
        chk = QPixmap(16, 16)
        chk.fill(QColor("#FFFFFF"))
        cp = QPainter(chk)
        cp.fillRect(0, 0, 8, 8, QColor("#CFCFCF"))
        cp.fillRect(8, 8, 8, 8, QColor("#CFCFCF"))
        cp.end()
        self._checker = chk
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(250)

    # --- pohled ----------------------------------------------------------------
    def set_doc(self, doc: Optional[GDoc]):
        self.doc = doc
        self._crop = None
        self._drag_start = None
        self.fit_view()

    def to_doc(self, p) -> QPointF:
        return QPointF((p.x() - self.offset.x()) / self.zoom, (p.y() - self.offset.y()) / self.zoom)

    def fit_view(self):
        if self.doc is None:
            return
        m = 48
        z = min((self.width() - m) / self.doc.w, (self.height() - m) / self.doc.h, 8.0)
        self.zoom = max(0.02, z)
        self.offset = QPointF((self.width() - self.doc.w * self.zoom) / 2, (self.height() - self.doc.h * self.zoom) / 2)
        self.update()
        self.view_changed.emit()

    def set_zoom(self, z, anchor: Optional[QPointF] = None):
        z = max(0.02, min(64.0, z))
        anchor = anchor if anchor is not None else QPointF(self.width() / 2, self.height() / 2)
        before = self.to_doc(anchor)
        self.zoom = z
        self.offset = QPointF(anchor.x() - before.x() * z, anchor.y() - before.y() * z)
        self.update()
        self.view_changed.emit()

    def _view_rect(self, r: QRect) -> QRect:
        z = self.zoom
        return QRectF(self.offset.x() + r.x() * z, self.offset.y() + r.y() * z, r.width() * z, r.height() * z) \
            .toAlignedRect().adjusted(-2, -2, 2, 2)

    def _tick(self):
        if self.doc is not None and self.doc.selection is not None:
            self._ants = (self._ants + 1) % 8
            self.update()

    def resizeEvent(self, e):
        super().resizeEvent(e)

    # --- kreslení ----------------------------------------------------------------
    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#2B2B2B"))
        d = self.doc
        if d is None:
            return
        z = self.zoom
        cr = QRectF(self.offset.x(), self.offset.y(), d.w * z, d.h * z)
        p.setBrushOrigin(cr.topLeft())
        p.fillRect(cr, QBrush(self._checker))
        p.save()
        p.translate(self.offset)
        p.scale(z, z)
        p.setRenderHint(QPainter.SmoothPixmapTransform, z < 1.0)
        p.drawImage(0, 0, d.cache)
        p.restore()
        tr = QTransform().translate(self.offset.x(), self.offset.y()).scale(z, z)
        if d.selection is not None:
            path = tr.map(d.selection)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor("#000000"), 1))
            p.drawPath(path)
            dash = QPen(QColor("#FFFFFF"), 1, Qt.CustomDashLine)
            dash.setDashPattern([4, 4])
            dash.setDashOffset(self._ants)
            p.setPen(dash)
            p.drawPath(path)
        self._paint_overlay(p, tr)
        if self.tool in BRUSH_TOOLS and self.underMouse():
            r = self.win.brush_size * z / 2.0
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor("#000000"), 1))
            p.drawEllipse(self._mouse, r + 1, r + 1)
            p.setPen(QPen(QColor("#FFFFFF"), 1))
            p.drawEllipse(self._mouse, r, r)

    def _drag_rect(self, constrain=False) -> QRectF:
        a, b = self._drag_start, self._drag_now
        if constrain:
            s = max(abs(b.x() - a.x()), abs(b.y() - a.y()))
            b = QPointF(a.x() + math.copysign(s, b.x() - a.x() or 1), a.y() + math.copysign(s, b.y() - a.y() or 1))
        return QRectF(a, b).normalized()

    def _paint_overlay(self, p, tr):
        dash = QPen(QColor("#FFFFFF"), 1, Qt.DashLine)
        p.setBrush(Qt.NoBrush)
        t = self.tool
        if self._drag_start is not None and self._drag_now is not None:
            r = tr.mapRect(self._drag_rect())
            p.setPen(dash)
            if t in ("select_ellipse", "shape_ellipse"):
                p.drawEllipse(r)
            elif t in ("shape_line", "gradient"):
                p.drawLine(tr.map(self._drag_start), tr.map(self._drag_now))
            else:
                p.drawRect(r)
        if self._lasso:
            p.setPen(dash)
            p.drawPolyline(QPolygonF([tr.map(pt) for pt in self._lasso]))
        if self._crop is not None and self.doc is not None:
            full = QRectF(self.offset.x(), self.offset.y(), self.doc.w * self.zoom, self.doc.h * self.zoom)
            c = tr.mapRect(self._crop)
            shade = QPainterPath()
            shade.addRect(full)
            hole = QPainterPath()
            hole.addRect(c)
            p.fillPath(shade.subtracted(hole), QColor(0, 0, 0, 140))
            p.setPen(QPen(QColor("#FFFFFF"), 1))
            p.drawRect(c)

    # --- vstupy --------------------------------------------------------------------
    def wheelEvent(self, e):
        if e.modifiers() & Qt.ControlModifier:
            self.set_zoom(self.zoom * (1.15 if e.angleDelta().y() > 0 else 1 / 1.15), QPointF(e.pos()))
        elif e.modifiers() & Qt.ShiftModifier:
            self.offset += QPointF(e.angleDelta().y() / 2.0, 0)
            self.update()
        else:
            self.offset += QPointF(e.angleDelta().x() / 2.0, e.angleDelta().y() / 2.0)
            self.update()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Space and not e.isAutoRepeat():
            self._space = True
            self.setCursor(Qt.OpenHandCursor)
        elif e.key() in (Qt.Key_Return, Qt.Key_Enter) and self._crop is not None:
            self.win.apply_crop(self._crop.toAlignedRect())
            self._crop = None
            self.update()
        elif e.key() == Qt.Key_Escape:
            self._crop, self._drag_start, self._lasso = None, None, []
            self.update()
        else:
            self.win.canvas_key(e)

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_Space and not e.isAutoRepeat():
            self._space = False
            self.update_cursor()

    def update_cursor(self):
        self.setCursor(Qt.OpenHandCursor if self.tool == "hand" else Qt.CrossCursor)

    def mousePressEvent(self, e):
        d = self.doc
        if d is None:
            return
        self.setFocus()
        if e.button() == Qt.MiddleButton or (e.button() == Qt.LeftButton and (self._space or self.tool == "hand")):
            self._panning, self._pan_last = True, QPointF(e.pos())
            self.setCursor(Qt.ClosedHandCursor)
            return
        if e.button() != Qt.LeftButton:
            return
        pos, t = self.to_doc(e.pos()), self.tool
        if t in BRUSH_TOOLS:
            self._begin_paint(pos)
        elif t == "fill":
            self._fill_at(pos)
        elif t == "eyedropper":
            self._pick(pos, bool(e.modifiers() & Qt.AltModifier))
        elif t == "move":
            self._begin_move(pos)
        elif t in DRAG_TOOLS:
            self._drag_start = self._drag_now = pos
        elif t == "lasso":
            self._lasso = [pos]
        elif t == "wand":
            self._wand(pos, e.modifiers())
        elif t == "text":
            self._text_at(pos)
        elif t == "zoom":
            self.set_zoom(self.zoom * (0.5 if e.modifiers() & Qt.AltModifier else 2.0), QPointF(e.pos()))

    def mouseMoveEvent(self, e):
        self._mouse = QPointF(e.pos())
        pos = self.to_doc(e.pos())
        if self._panning:
            self.offset += QPointF(e.pos()) - self._pan_last
            self._pan_last = QPointF(e.pos())
        elif self._stroking:
            self._stroke_to(pos)
        elif self._moving is not None:
            self._do_move(pos)
        elif self._drag_start is not None:
            self._drag_now = pos
        elif self._lasso:
            self._lasso.append(pos)
        self.status.emit("%d, %d px   ·   %d %%" % (int(pos.x()), int(pos.y()), int(self.zoom * 100)))
        self.update()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MiddleButton or self._panning:
            self._panning = False
            self.update_cursor()
            return
        if e.button() != Qt.LeftButton or self.doc is None:
            return
        t, mods = self.tool, e.modifiers()
        if self._stroking:
            self._stroking = False
            self.win.commit({"brush": "Štětec", "eraser": "Guma", "dodge": "Zesvětlení", "burn": "Ztmavení"}[t])
        elif self._moving is not None:
            self._moving = None
            self.win.commit("Přesun vrstvy")
        elif self._drag_start is not None:
            self._drag_now = self.to_doc(e.pos())
            start, self._drag_start = self._drag_start, None
            self._finish_drag(t, start, mods)
        elif self._lasso:
            pts, self._lasso = self._lasso, []
            if len(pts) > 2:
                path = QPainterPath()
                path.addPolygon(QPolygonF(pts))
                path.closeSubpath()
                self._combine_selection(path, mods)
                self.win.commit("Laso")
        self.update()

    # --- štětec -------------------------------------------------------------------
    def _active_raster(self) -> Optional[Layer]:
        layer = self.doc.active_layer()
        if layer is None or layer.locked or not layer.visible:
            self.status.emit("Vrstva je skrytá nebo zamčená.")
            return None
        if layer.kind != "raster":
            layer.kind, layer.params = "raster", {}
            self.status.emit("Vrstva byla převedena na rastrovou.")
        return layer

    def _stamp(self, size, hardness, color: QColor) -> QImage:
        key = (size, int(hardness * 100), color.rgba())
        s = self._stamps.get(key)
        if s is not None:
            return s
        if len(self._stamps) > 64:
            self._stamps.clear()
        img = transparent_image(size, size)
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        if hardness >= 0.99:
            p.setBrush(color)
            p.drawEllipse(QRectF(0.5, 0.5, size - 1, size - 1))
        else:
            c1 = QColor(color)
            c1.setAlpha(0)
            g = QRadialGradient(size / 2.0, size / 2.0, size / 2.0)
            g.setColorAt(0.0, color)
            g.setColorAt(max(0.01, hardness), color)
            g.setColorAt(1.0, c1)
            p.setBrush(QBrush(g))
            p.drawEllipse(QRectF(0, 0, size, size))
        p.end()
        self._stamps[key] = img
        return img

    def _begin_paint(self, pos):
        layer = self._active_raster()
        if layer is None:
            return
        layer.image.detach()
        self._stroking, self._last, self._carry = True, pos, 0.0
        self._dab(pos)

    def _dab(self, pos):
        layer, t, w = self.doc.active_layer(), self.tool, self.win
        size = max(2, int(w.brush_size))
        color, mode = {
            "brush": (QColor(w.fg), QPainter.CompositionMode_SourceOver),
            "eraser": (QColor(0, 0, 0), QPainter.CompositionMode_DestinationOut),
            "dodge": (QColor(255, 255, 255), QPainter.CompositionMode_SoftLight),
            "burn": (QColor(0, 0, 0), QPainter.CompositionMode_SoftLight),
        }[t]
        stamp = self._stamp(size, w.brush_hardness / 100.0, color)
        p = QPainter(layer.image)
        if self.doc.selection is not None:
            p.setClipPath(self.doc.selection.translated(-layer.x, -layer.y))
        p.setCompositionMode(mode)
        p.setOpacity(w.brush_flow / 100.0)
        p.drawImage(QPointF(pos.x() - layer.x - size / 2.0, pos.y() - layer.y - size / 2.0), stamp)
        p.end()
        dirty = QRect(int(pos.x() - size / 2) - 2, int(pos.y() - size / 2) - 2, size + 4, size + 4)
        self.doc.render(dirty)
        self.update(self._view_rect(dirty))

    def _stroke_to(self, pos):
        spacing = max(1.0, self.win.brush_size * 0.15)
        dx, dy = pos.x() - self._last.x(), pos.y() - self._last.y()
        dist = math.hypot(dx, dy)
        if dist <= 0:
            return
        d = self._carry
        while d <= dist:
            self._dab(QPointF(self._last.x() + dx * d / dist, self._last.y() + dy * d / dist))
            d += spacing
        self._carry, self._last = d - dist, pos

    # --- výplň, kapátko, přesun -------------------------------------------------------
    def _fill_at(self, pos):
        layer = self._active_raster()
        if layer is None:
            return
        arr = qimage_to_array(layer.image)
        lx, ly = int(pos.x() - layer.x), int(pos.y() - layer.y)
        if not (0 <= lx < arr.shape[1] and 0 <= ly < arr.shape[0]):
            return
        mask = flood_fill_mask(arr, lx, ly, self.win.tolerance, self.win.fill_contiguous)
        sel = self.doc.selection_mask(layer)
        if sel is not None:
            mask &= sel > 0.5
        if not mask.any():
            return
        c = self.win.fg
        layer.image = array_to_qimage(fill_mask_with_color(arr, mask, (c.red(), c.green(), c.blue(), 255)))
        self.doc.render(layer.rect())
        self.win.commit("Výplň")
        self.update()

    def _pick(self, pos, as_bg):
        x, y = int(pos.x()), int(pos.y())
        if 0 <= x < self.doc.w and 0 <= y < self.doc.h:
            self.win.set_color(self.doc.cache.pixelColor(x, y), as_bg)

    def _begin_move(self, pos):
        layer = self.doc.active_layer()
        if layer is None or layer.locked:
            return
        self._moving = (pos, layer.x, layer.y)

    def _do_move(self, pos):
        layer = self.doc.active_layer()
        start, ox, oy = self._moving
        old = layer.rect()
        layer.x, layer.y = ox + int(round(pos.x() - start.x())), oy + int(round(pos.y() - start.y()))
        self.doc.render(old.united(layer.rect()))

    # --- výběry, tvary, přechod, text -----------------------------------------------------
    def _combine_selection(self, path: QPainterPath, mods):
        old = self.doc.selection
        if old is not None and (mods & Qt.ControlModifier):
            path = old.united(path)
        elif old is not None and (mods & Qt.AltModifier):
            path = old.subtracted(path)
        self.doc.selection = path if not path.isEmpty() else None

    def _wand(self, pos, mods):
        layer = self.doc.active_layer()
        if layer is None:
            return
        arr = qimage_to_array(layer.image)
        lx, ly = int(pos.x() - layer.x), int(pos.y() - layer.y)
        mask = flood_fill_mask(arr, lx, ly, self.win.tolerance, self.win.fill_contiguous)
        try:
            self._combine_selection(mask_to_path(mask, layer.x, layer.y), mods)
        except ValueError as ex:
            self.status.emit(str(ex))
            return
        self.win.commit("Kouzelná hůlka")

    def _finish_drag(self, t, start, mods):
        r = self._drag_rect(bool(mods & Qt.ShiftModifier) and t != "shape_line")
        tiny = r.width() < 2 and r.height() < 2
        if t in ("select_rect", "select_ellipse"):
            if tiny:
                self.doc.selection = None
            else:
                path = QPainterPath()
                path.addEllipse(r) if t == "select_ellipse" else path.addRect(r)
                self._combine_selection(path, mods)
            self.win.commit("Výběr")
        elif t == "crop":
            self._crop = None if tiny else r.intersected(QRectF(0, 0, self.doc.w, self.doc.h))
            self.status.emit("Ořez: Enter = použít, Esc = zrušit")
        elif t == "gradient":
            self._apply_gradient(start, self._drag_now)
        elif t.startswith("shape_") and not tiny:
            self._create_shape(t[6:], r, start, self._drag_now)

    def _apply_gradient(self, a: QPointF, b: QPointF):
        layer = self._active_raster()
        if layer is None or a == b:
            return
        layer.image.detach()
        w = self.win
        g = QRadialGradient(a, math.hypot(b.x() - a.x(), b.y() - a.y())) if w.gradient_kind == "radial" else QLinearGradient(a, b)
        c2 = QColor(w.bg) if w.gradient_mode == "fg_bg" else QColor(w.fg.red(), w.fg.green(), w.fg.blue(), 0)
        g.setColorAt(0.0, QColor(w.fg))
        g.setColorAt(1.0, c2)
        p = QPainter(layer.image)
        if self.doc.selection is not None:
            p.setClipPath(self.doc.selection.translated(-layer.x, -layer.y))
        p.translate(-layer.x, -layer.y)
        p.fillRect(QRectF(layer.rect()), QBrush(g))
        p.end()
        self.doc.render(layer.rect())
        self.win.commit("Přechod")

    def _create_shape(self, kind, r: QRectF, a: QPointF, b: QPointF):
        w = self.win
        params = {"shape": kind, "w": max(1, int(r.width())), "h": max(1, int(r.height())), "radius": 0}
        if kind == "line":
            params.update(fill=None, stroke=w.fg.name(), stroke_w=max(2, w.shape_stroke_w),
                          flip=(b.x() - a.x()) * (b.y() - a.y()) < 0)
        else:
            params.update(fill=w.fg.name() if w.shape_fill_on else None,
                          stroke=w.bg.name() if w.shape_stroke_on else None, stroke_w=w.shape_stroke_w if w.shape_stroke_on else 0)
        layer = Layer({"rect": "Obdélník", "ellipse": "Elipsa", "line": "Čára"}[kind], render_shape_image(params), "shape", params)
        pad = int(math.ceil(float(params["stroke_w"]) / 2.0)) + 3
        layer.x, layer.y = int(r.left()) - pad, int(r.top()) - pad
        w.insert_layer(layer)
        w.commit("Tvar")

    def _text_at(self, pos):
        layer = self.doc.active_layer()
        if layer is not None and layer.kind == "text" and layer.rect().contains(pos.toPoint()):
            params = self.win.edit_text_dialog(dict(layer.params))
            if params:
                layer.params = params
                layer.rerender()
                self.doc.rebuild_cache()
                self.win.commit("Úprava textu")
                self.update()
            return
        params = self.win.edit_text_dialog(None)
        if params:
            new = Layer("Text", render_text_image(params), "text", params)
            new.x, new.y = int(pos.x()) - 10, int(pos.y()) - 10
            self.win.insert_layer(new)
            self.win.commit("Text")


# ===========================================================================
# DIALOGY
# ===========================================================================
def pick_color(parent, initial: QColor, title="Barva") -> Optional[QColor]:
    c = QColorDialog.getColor(initial, parent, title)
    return c if c.isValid() else None


def _buttons(dlg) -> QDialogButtonBox:
    bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    bb.accepted.connect(dlg.accept)
    bb.rejected.connect(dlg.reject)
    return bb


def _spin(lo, hi, value) -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setValue(value)
    return s


class NewDocDialog(QDialog):
    PRESETS = [("Vlastní", 0, 0), ("Full HD 1920 × 1080", 1920, 1080), ("4K 3840 × 2160", 3840, 2160),
               ("Čtverec 1080 × 1080", 1080, 1080), ("A4 na výšku 300 dpi (2480 × 3508)", 2480, 3508),
               ("A4 na šířku 300 dpi (3508 × 2480)", 3508, 2480), ("Web 1280 × 720", 1280, 720)]

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Nový dokument")
        form = QFormLayout(self)
        self.preset = QComboBox()
        for name, _, _ in self.PRESETS:
            self.preset.addItem(name)
        self.preset.setCurrentIndex(1)
        self.w, self.h = _spin(1, MAX_DIM, 1920), _spin(1, MAX_DIM, 1080)
        self.bg = QComboBox()
        for text, key in (("Bílé", "white"), ("Průhledné", "transparent"), ("Barva pozadí", "bg")):
            self.bg.addItem(text, key)
        self.preset.currentIndexChanged.connect(self._preset)
        form.addRow("Předvolba:", self.preset)
        form.addRow("Šířka (px):", self.w)
        form.addRow("Výška (px):", self.h)
        form.addRow("Pozadí:", self.bg)
        form.addRow(_buttons(self))

    def _preset(self, i):
        _, w, h = self.PRESETS[i]
        if w:
            self.w.setValue(w)
            self.h.setValue(h)


class SizeDialog(QDialog):
    def __init__(self, parent, title, w, h, lock=True):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.ratio = w / float(h)
        form = QFormLayout(self)
        self.w, self.h = _spin(1, MAX_DIM, w), _spin(1, MAX_DIM, h)
        self.lock = QCheckBox("Zachovat poměr stran")
        self.lock.setChecked(lock)
        self.w.valueChanged.connect(lambda v: self._link(True))
        self.h.valueChanged.connect(lambda v: self._link(False))
        form.addRow("Šířka (px):", self.w)
        form.addRow("Výška (px):", self.h)
        form.addRow(self.lock)
        form.addRow(_buttons(self))

    def _link(self, from_w):
        if not self.lock.isChecked():
            return
        src, dst = (self.w, self.h) if from_w else (self.h, self.w)
        dst.blockSignals(True)
        dst.setValue(max(1, int(round(src.value() / self.ratio if from_w else src.value() * self.ratio))))
        dst.blockSignals(False)


class TextDialog(QDialog):
    def __init__(self, parent, params: Optional[dict], fg: QColor):
        super().__init__(parent)
        self.setWindowTitle("Text")
        p = params or {}
        self.color = QColor(p.get("color", fg.name()))
        form = QFormLayout(self)
        self.text = QPlainTextEdit(str(p.get("text", "")))
        self.text.setMinimumSize(360, 110)
        self.font = QFontComboBox()
        self.font.setCurrentFont(QFont(p.get("family") or "Segoe UI"))
        self.size = _spin(4, 2000, int(p.get("size", 64)))
        self.bold, self.italic = QCheckBox("Tučně"), QCheckBox("Kurzíva")
        self.bold.setChecked(bool(p.get("bold")))
        self.italic.setChecked(bool(p.get("italic")))
        self.align = QComboBox()
        for text, key in (("Vlevo", "left"), ("Na střed", "center"), ("Vpravo", "right")):
            self.align.addItem(text, key)
        self.align.setCurrentIndex(max(0, self.align.findData(p.get("align", "left"))))
        self.btn = QPushButton("Barva…")
        self._paint_btn()
        self.btn.clicked.connect(self._color)
        form.addRow(self.text)
        form.addRow("Písmo:", self.font)
        form.addRow("Velikost:", self.size)
        row = QHBoxLayout()
        row.addWidget(self.bold)
        row.addWidget(self.italic)
        form.addRow(row)
        form.addRow("Zarovnání:", self.align)
        form.addRow("Barva:", self.btn)
        form.addRow(_buttons(self))

    def _paint_btn(self):
        self.btn.setStyleSheet("background:%s; color:%s;" % (self.color.name(), "#000" if self.color.lightness() > 128 else "#FFF"))

    def _color(self):
        c = pick_color(self, self.color, "Barva textu")
        if c:
            self.color = c
            self._paint_btn()

    def params(self) -> Optional[dict]:
        text = self.text.toPlainText()
        if not text.strip():
            return None
        return {"text": text, "family": self.font.currentFont().family(), "size": self.size.value(),
                "bold": self.bold.isChecked(), "italic": self.italic.isChecked(),
                "align": self.align.currentData(), "color": self.color.name()}


class ShapeDialog(QDialog):
    def __init__(self, parent, params: dict):
        super().__init__(parent)
        self.setWindowTitle("Vlastnosti tvaru")
        self.p = dict(params)
        form = QFormLayout(self)
        self.fill_on, self.stroke_on = QCheckBox("Výplň"), QCheckBox("Obrys")
        self.fill_on.setChecked(bool(params.get("fill")))
        self.stroke_on.setChecked(bool(params.get("stroke")))
        self.fill_c, self.stroke_c = QColor(params.get("fill") or "#1BA1E2"), QColor(params.get("stroke") or "#000000")
        self.fill_b, self.stroke_b = QPushButton("Barva výplně…"), QPushButton("Barva obrysu…")
        self.fill_b.clicked.connect(lambda: self._pick("fill_c", self.fill_b))
        self.stroke_b.clicked.connect(lambda: self._pick("stroke_c", self.stroke_b))
        self.sw, self.radius = _spin(0, 200, int(params.get("stroke_w", 0))), _spin(0, 1000, int(params.get("radius", 0)))
        self.w, self.h = _spin(1, MAX_DIM, int(params.get("w", 10))), _spin(1, MAX_DIM, int(params.get("h", 10)))
        for b, c in ((self.fill_b, self.fill_c), (self.stroke_b, self.stroke_c)):
            b.setStyleSheet("background:%s;" % c.name())
        form.addRow(self.fill_on, self.fill_b)
        form.addRow(self.stroke_on, self.stroke_b)
        form.addRow("Šířka obrysu:", self.sw)
        form.addRow("Zaoblení rohů:", self.radius)
        form.addRow("Šířka:", self.w)
        form.addRow("Výška:", self.h)
        form.addRow(_buttons(self))

    def _pick(self, attr, button):
        c = pick_color(self, getattr(self, attr))
        if c:
            setattr(self, attr, c)
            button.setStyleSheet("background:%s;" % c.name())

    def params(self) -> dict:
        p = dict(self.p)
        p.update(fill=self.fill_c.name() if self.fill_on.isChecked() else None,
                 stroke=self.stroke_c.name() if self.stroke_on.isChecked() else None,
                 stroke_w=self.sw.value(), radius=self.radius.value(), w=self.w.value(), h=self.h.value())
        return p


class LayerPropsDialog(QDialog):
    def __init__(self, parent, layer: Layer):
        super().__init__(parent)
        self.setWindowTitle("Vlastnosti vrstvy")
        form = QFormLayout(self)
        from PyQt5.QtWidgets import QLineEdit
        self.name = QLineEdit(layer.name)
        self.opacity = _spin(0, 100, int(round(layer.opacity * 100)))
        self.blend = QComboBox()
        for text, key, _ in BLEND_MODES:
            self.blend.addItem(text, key)
        self.blend.setCurrentIndex(max(0, self.blend.findData(layer.blend)))
        form.addRow("Název:", self.name)
        form.addRow("Průhlednost (%):", self.opacity)
        form.addRow("Režim prolnutí:", self.blend)
        form.addRow(_buttons(self))


class TransformDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Transformace vrstvy")
        form = QFormLayout(self)
        self.angle, self.sx, self.sy = _spin(-360, 360, 0), _spin(1, 2000, 100), _spin(1, 2000, 100)
        form.addRow("Otočení (°):", self.angle)
        form.addRow("Měřítko vodorovně (%):", self.sx)
        form.addRow("Měřítko svisle (%):", self.sy)
        form.addRow(_buttons(self))


class ParamDialog(QDialog):
    """Posuvníky s živým náhledem na aktivní vrstvě. func(pole, **hodnoty) -> pole."""

    def __init__(self, win, title, params, func):
        super().__init__(win)
        self.setWindowTitle(title)
        self.win, self.func = win, func
        self.layer = win.doc.active_layer()
        self.orig_image = QImage(self.layer.image)
        self.orig_arr = qimage_to_array(self.layer.image)
        self.mask = win.doc.selection_mask(self.layer)
        form = QFormLayout(self)
        self.sliders: Dict[str, QSlider] = {}
        for key, label, lo, hi, default in params:
            row = QHBoxLayout()
            s, spin = QSlider(Qt.Horizontal), _spin(lo, hi, default)
            s.setRange(lo, hi)
            s.setValue(default)
            s.valueChanged.connect(spin.setValue)
            spin.valueChanged.connect(s.setValue)
            s.valueChanged.connect(self._changed)
            row.addWidget(s, 1)
            row.addWidget(spin)
            form.addRow(label, row)
            self.sliders[key] = s
        self.preview = QCheckBox("Náhled")
        self.preview.setChecked(True)
        self.preview.toggled.connect(self._changed)
        form.addRow(self.preview)
        form.addRow(_buttons(self))
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(120)
        self._timer.timeout.connect(self._apply)
        self._apply()

    def values(self):
        return {k: s.value() for k, s in self.sliders.items()}

    def _changed(self, *_):
        self._timer.start()

    def _result(self):
        res = self.func(self.orig_arr, **self.values())
        return array_to_qimage(blend_with_mask(self.orig_arr, res, self.mask))

    def _apply(self):
        try:
            self.layer.image = self._result() if self.preview.isChecked() else QImage(self.orig_image)
        except Exception as e:
            self.win.statusBar().showMessage("Chyba náhledu: %s" % e, 5000)
            return
        self.win.doc.render(self.layer.rect())
        self.win.canvas.update()

    def accept(self):
        self._timer.stop()
        try:
            self.layer.image = self._result()
        except Exception as e:
            QMessageBox.warning(self, "Chyba", str(e))
            self.layer.image = QImage(self.orig_image)
        self.win.doc.render(self.layer.rect())
        super().accept()

    def reject(self):
        self._timer.stop()
        self.layer.image = QImage(self.orig_image)
        self.win.doc.render(self.layer.rect())
        self.win.canvas.update()
        super().reject()


class ExplorerOpenDialog(QDialog):
    """Otevření souboru přes Průzkumník VLČR (pruzkumnik.py ve stejné složce)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Otevřít soubor — Průzkumník VLČR")
        self.resize(1100, 700)
        self.selected_path: Optional[str] = None
        self._module = self._original = None
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        path = os.path.join(APP_DIR, "pruzkumnik.py")
        if not os.path.isfile(path):
            root.addWidget(QLabel("Chybí pruzkumnik.py ve složce aplikace."))
        else:
            try:
                spec = importlib.util.spec_from_file_location("vlcr_photo_explorer_runtime", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                self._module, self._original = module, module.launch_vlcr
                module.launch_vlcr = self._capture
                root.addWidget(module.FileExplorerWidget(base_dir=APP_DIR, title="Průzkumník souborů",
                                                         start_path=os.path.expanduser("~"), parent=self), 1)
            except Exception as e:
                root.addWidget(QLabel("Průzkumník se nepodařilo spustit:\n%s" % e))
        self.setStyleSheet("QDialog { background: #F3F3F3; } QLabel { color: #202020; padding: 20px; }")

    def _capture(self, path, parent=None, base_dir=None):
        try:
            with open(path, "rb") as fh:
                parse_container(fh.read())
        except Exception as e:
            QMessageBox.warning(self, "Nelze otevřít tento soubor", str(e))
            return False
        self.selected_path = os.path.abspath(path)
        self.accept()
        return True

    def done(self, result):
        if self._module is not None and self._original is not None:
            self._module.launch_vlcr = self._original
            self._original = None
        super().done(result)


# ===========================================================================
# HLAVNÍ OKNO
# ===========================================================================
TOOLS = [
    ("move", "✥", "Přesun vrstvy (V)", "V"), ("brush", "✎", "Štětec (B)", "B"), ("eraser", "⌫", "Guma (E)", "E"),
    ("dodge", "☀", "Zesvětlení", None), ("burn", "☾", "Ztmavení", None), ("fill", "▨", "Výplň (G)", "G"),
    ("gradient", "▤", "Přechod", None), ("eyedropper", "✚", "Kapátko (I) – Alt = barva pozadí", "I"),
    ("select_rect", "▭", "Výběr obdélníkem (M) – Ctrl přidat, Alt odečíst", "M"),
    ("select_ellipse", "◯", "Výběr elipsou", None), ("lasso", "➰", "Laso (L)", "L"),
    ("wand", "✦", "Kouzelná hůlka (W)", "W"), ("crop", "✂", "Ořez (C) – Enter potvrdí", "C"),
    ("text", "T", "Text (T)", "T"), ("shape_rect", "□", "Obdélník (U)", "U"), ("shape_ellipse", "○", "Elipsa", None),
    ("shape_line", "／", "Čára", None), ("zoom", "⌕", "Lupa (Z) – Alt oddálí", "Z"), ("hand", "✋", "Ruka (H)", "H"),
]
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff")


class PhotoWindow(QMainWindow):
    def __init__(self, initial_path: Optional[str] = None):
        super().__init__()
        self.settings = QSettings("VLCR", "Photkovytvarec")
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        self.resize(1440, 900)
        self.setMinimumSize(1000, 640)
        self.setAcceptDrops(True)
        self.fg, self.bg = QColor("#000000"), QColor("#FFFFFF")
        self.brush_size, self.brush_hardness, self.brush_flow = 24, 70, 100
        self.tolerance, self.fill_contiguous = 32, True
        self.gradient_kind, self.gradient_mode = "linear", "fg_bg"
        self.shape_fill_on, self.shape_stroke_on, self.shape_stroke_w = True, False, 4
        self.doc: Optional[GDoc] = None
        self.history: list = []
        self.hindex = -1
        self.dirty = False
        self._updating = False
        self.canvas = Canvas(self)
        self.setCentralWidget(self.canvas)
        self._build_status()
        self.canvas.status.connect(self.coord_label.setText)
        self.canvas.view_changed.connect(self._update_info)
        self._build_actions()
        self._build_menus()
        self._build_toolbars()
        self._build_docks()
        self._apply_theme()
        if initial_path:
            self.open_path(initial_path)
        if self.doc is None:
            self.set_document(new_doc(1280, 800, QColor("white")))
        self.select_tool("brush")

    # --- stavba rozhraní --------------------------------------------------------
    def _act(self, text, shortcut, slot, tip=None):
        a = QAction(text, self)
        if shortcut:
            a.setShortcut(QKeySequence(shortcut))
        if tip:
            a.setToolTip(tip)
        a.triggered.connect(lambda _=False, s=slot: s())
        return a

    def _build_actions(self):
        A = self._act
        self.a_new = A("Nový…", "Ctrl+N", self.new_document)
        self.a_open = A("Otevřít…", "Ctrl+O", self.open_dialog)
        self.a_open_img = A("Otevřít obrázek…", "Ctrl+Shift+O", self.open_image_dialog)
        self.a_save = A("Uložit", "Ctrl+S", self.save)
        self.a_save_as = A("Uložit jako…", "Ctrl+Shift+S", self.save_as)
        self.a_place = A("Vložit obrázek jako vrstvu…", None, self.place_image)
        self.a_export = A("Exportovat obrázek…", "Ctrl+Alt+S", self.export_image)
        self.a_pdf = A("Exportovat do PDF…", None, self.export_pdf)
        self.a_undo = A("Zpět", "Ctrl+Z", self.undo)
        self.a_redo = A("Znovu", "Ctrl+Y", self.redo)
        self.a_cut = A("Vyjmout", "Ctrl+X", lambda: self.copy_selection(True))
        self.a_copy = A("Kopírovat", "Ctrl+C", self.copy_selection)
        self.a_paste = A("Vložit", "Ctrl+V", self.paste)
        self.a_clear = A("Smazat obsah", "Delete", self.clear_selection_content)
        self.a_fill_sel = A("Vyplnit barvou popředí", "Alt+Backspace", self.fill_selection)
        self.a_sel_all = A("Vybrat vše", "Ctrl+A", self.select_all)
        self.a_desel = A("Zrušit výběr", "Ctrl+D", self.deselect)
        self.a_inv_sel = A("Invertovat výběr", "Ctrl+Shift+I", self.invert_selection)
        self.tool_group = QActionGroup(self)
        self.tool_actions = {}
        for key, glyph, tip, sc in TOOLS:
            a = QAction(glyph, self)
            a.setCheckable(True)
            a.setToolTip(tip)
            if sc:
                a.setShortcut(QKeySequence(sc))
            a.triggered.connect(lambda _=False, k=key: self.select_tool(k))
            self.tool_group.addAction(a)
            self.tool_actions[key] = a

    def _build_menus(self):
        mb, A = self.menuBar(), self._act

        def menu(title, items):
            m = mb.addMenu(title)
            for it in items:
                m.addSeparator() if it is None else m.addAction(it)
            return m
        menu("Soubor", [self.a_new, self.a_open, self.a_open_img, None, self.a_save, self.a_save_as, None,
                        self.a_place, self.a_export, self.a_pdf, None, A("Konec", "Ctrl+Q", self.close)])
        menu("Úpravy", [self.a_undo, self.a_redo, None, self.a_cut, self.a_copy, self.a_paste, self.a_clear,
                        self.a_fill_sel, None, self.a_sel_all, self.a_desel, self.a_inv_sel])
        menu("Obraz", [
            A("Velikost plátna…", "Ctrl+Alt+C", self.canvas_size), A("Velikost obrázku…", "Ctrl+Alt+I", self.image_size), None,
            A("Otočit o 90° vpravo", None, lambda: self._doc_transform("cw")),
            A("Otočit o 90° vlevo", None, lambda: self._doc_transform("ccw")),
            A("Otočit o 180°", None, lambda: self._doc_transform("180")),
            A("Překlopit vodorovně", None, lambda: self._doc_transform("fh")),
            A("Překlopit svisle", None, lambda: self._doc_transform("fv")), None,
            A("Oříznout na výběr", None, self.crop_selection)])
        menu("Vrstva", [
            A("Nová vrstva", "Ctrl+Shift+N", self.new_layer), A("Duplikovat vrstvu", "Ctrl+J", self.duplicate_layer),
            A("Smazat vrstvu", None, self.delete_layer), None,
            A("Posunout nahoru", "Ctrl+]", lambda: self.move_layer(1)), A("Posunout dolů", "Ctrl+[", lambda: self.move_layer(-1)), None,
            A("Sloučit dolů", "Ctrl+E", self.merge_down), A("Sloučit viditelné", None, self.merge_visible),
            A("Sloučit vše", None, self.flatten), None,
            A("Vlastnosti vrstvy…", None, self.layer_props), A("Upravit text…", None, self.edit_text_layer),
            A("Upravit tvar…", None, self.edit_shape_layer), A("Rasterizovat vrstvu", None, self.rasterize), None,
            A("Transformovat vrstvu…", "Ctrl+T", self.transform_layer),
            A("Překlopit vrstvu vodorovně", None, lambda: self.flip_layer(True)),
            A("Překlopit vrstvu svisle", None, lambda: self.flip_layer(False))])
        menu("Úpravy barev", [
            A("Jas a kontrast…", None, lambda: self.run_param("Jas a kontrast", [("brightness", "Jas", -100, 100, 0), ("contrast", "Kontrast", -100, 100, 0)], brightness_contrast)),
            A("Odstín, sytost, světlost…", "Ctrl+U", lambda: self.run_param("Odstín / sytost / světlost", [("hue", "Odstín", -180, 180, 0), ("saturation", "Sytost", -100, 100, 0), ("lightness", "Světlost", -100, 100, 0)], hue_saturation)),
            A("Úrovně…", "Ctrl+L", lambda: self.run_param("Úrovně", [("black", "Černý bod", 0, 254, 0), ("white", "Bílý bod", 1, 255, 255), ("gamma", "Gamma (×0,01)", 10, 300, 100)],
                                                         lambda a, black, white, gamma: levels(a, black, white, gamma / 100.0))),
            None, A("Invertovat barvy", "Ctrl+I", lambda: self.run_direct("Invertovat", invert)),
            A("Stupně šedi", None, lambda: self.run_direct("Stupně šedi", grayscale)),
            A("Sépie", None, lambda: self.run_direct("Sépie", sepia)),
            A("Práh…", None, lambda: self.run_param("Práh", [("level", "Úroveň", 0, 255, 128)], threshold)),
            A("Posterizace…", None, lambda: self.run_param("Posterizace", [("levels_count", "Počet úrovní", 2, 16, 4)], posterize))])
        menu("Filtr", [
            A("Gaussovo rozostření…", None, lambda: self.run_param("Gaussovo rozostření", [("radius", "Poloměr", 0, 100, 4)], gaussian_blur)),
            A("Doostření…", None, lambda: self.run_param("Doostření", [("amount", "Síla (%)", 0, 300, 100), ("radius", "Poloměr", 1, 20, 2)],
                                                     lambda a, amount, radius: sharpen(a, amount / 100.0, radius))),
            A("Šum…", None, lambda: self.run_param("Šum", [("amount", "Množství", 0, 100, 20)], lambda a, amount: add_noise(a, amount, True))),
            A("Pixelace…", None, lambda: self.run_param("Pixelace", [("size", "Velikost bloku", 2, 100, 8)], pixelate)),
            A("Vinětace…", None, lambda: self.run_param("Vinětace", [("strength", "Síla", 0, 100, 50)], vignette)),
            None, A("Reliéf", None, lambda: self.run_direct("Reliéf", emboss)),
            A("Detekce hran", None, lambda: self.run_direct("Detekce hran", edge_detect))])
        menu("Zobrazení", [
            A("Přiblížit", "Ctrl++", lambda: self.canvas.set_zoom(self.canvas.zoom * 1.25)),
            A("Oddálit", "Ctrl+-", lambda: self.canvas.set_zoom(self.canvas.zoom / 1.25)),
            A("Přizpůsobit oknu", "Ctrl+0", self.canvas.fit_view),
            A("Skutečná velikost (100 %)", "Ctrl+1", lambda: self.canvas.set_zoom(1.0))])
        menu("Nápověda", [A("O aplikaci Photkovytvářeč", None, self.about)])

    def _build_toolbars(self):
        tools = QToolBar("Nástroje")
        tools.setOrientation(Qt.Vertical)
        tools.setMovable(False)
        tools.setIconSize(QSize(20, 20))
        self.addToolBar(Qt.LeftToolBarArea, tools)
        for key, glyph, tip, sc in TOOLS:
            tools.addAction(self.tool_actions[key])
        opt = QToolBar("Možnosti nástroje")
        opt.setMovable(False)
        self.addToolBar(Qt.TopToolBarArea, opt)

        def add(label, spin, attr):
            opt.addWidget(QLabel(" %s " % label))
            opt.addWidget(spin)
            spin.valueChanged.connect(lambda v, a=attr: setattr(self, a, v))
            return spin
        self.size_spin = add("Velikost", _spin(1, 1000, self.brush_size), "brush_size")
        add("Tvrdost", _spin(0, 100, self.brush_hardness), "brush_hardness")
        add("Průhlednost", _spin(1, 100, self.brush_flow), "brush_flow")
        add("Tolerance", _spin(0, 255, self.tolerance), "tolerance")
        cont = QCheckBox("Souvislá")
        cont.setChecked(True)
        cont.toggled.connect(lambda v: setattr(self, "fill_contiguous", v))
        opt.addWidget(cont)
        opt.addSeparator()
        gk = QComboBox()
        gk.addItem("Lineární přechod", "linear")
        gk.addItem("Kruhový přechod", "radial")
        gk.currentIndexChanged.connect(lambda _: setattr(self, "gradient_kind", gk.currentData()))
        gm = QComboBox()
        gm.addItem("Popředí → pozadí", "fg_bg")
        gm.addItem("Popředí → průhledná", "fg_transparent")
        gm.currentIndexChanged.connect(lambda _: setattr(self, "gradient_mode", gm.currentData()))
        opt.addWidget(gk)
        opt.addWidget(gm)
        opt.addSeparator()
        fo, so = QCheckBox("Výplň"), QCheckBox("Obrys")
        fo.setChecked(True)
        fo.toggled.connect(lambda v: setattr(self, "shape_fill_on", v))
        so.toggled.connect(lambda v: setattr(self, "shape_stroke_on", v))
        opt.addWidget(fo)
        opt.addWidget(so)
        add("Šířka obrysu", _spin(1, 200, self.shape_stroke_w), "shape_stroke_w")

    def _build_docks(self):
        # vrstvy
        w = QWidget()
        lay = QVBoxLayout(w)
        self.layer_list = QListWidget()
        self.layer_list.setIconSize(QSize(36, 36))
        self.layer_list.currentRowChanged.connect(self._layer_selected)
        self.layer_list.itemChanged.connect(self._layer_item_changed)
        lay.addWidget(self.layer_list, 1)
        self.blend_combo = QComboBox()
        for text, key, _ in BLEND_MODES:
            self.blend_combo.addItem(text, key)
        self.blend_combo.activated.connect(self._blend_changed)
        lay.addWidget(self.blend_combo)
        row = QHBoxLayout()
        row.addWidget(QLabel("Průhlednost"))
        self.opacity_slider = QSlider(Qt.Horizontal)
        self.opacity_slider.setRange(0, 100)
        self.opacity_slider.valueChanged.connect(self._opacity_changed)
        self.opacity_slider.sliderReleased.connect(lambda: self.commit("Průhlednost vrstvy"))
        row.addWidget(self.opacity_slider, 1)
        lay.addLayout(row)
        brow = QHBoxLayout()
        for text, tip, slot in (("＋", "Nová vrstva", self.new_layer), ("⧉", "Duplikovat", self.duplicate_layer),
                                ("🗑", "Smazat", self.delete_layer), ("▲", "Nahoru", lambda: self.move_layer(1)),
                                ("▼", "Dolů", lambda: self.move_layer(-1)), ("⤓", "Sloučit dolů", self.merge_down)):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, s=slot: s())
            brow.addWidget(b)
        lay.addLayout(brow)
        d1 = QDockWidget("Vrstvy", self)
        d1.setWidget(w)
        self.addDockWidget(Qt.RightDockWidgetArea, d1)
        # barvy
        cw = QWidget()
        cl = QVBoxLayout(cw)
        sw = QHBoxLayout()
        self.fg_btn, self.bg_btn = QPushButton("Popředí"), QPushButton("Pozadí")
        self.fg_btn.clicked.connect(lambda: self._choose("fg"))
        self.bg_btn.clicked.connect(lambda: self._choose("bg"))
        swap = QPushButton("⇄")
        swap.setToolTip("Prohodit (X)")
        swap.clicked.connect(self.swap_colors)
        sw.addWidget(self.fg_btn)
        sw.addWidget(self.bg_btn)
        sw.addWidget(swap)
        cl.addLayout(sw)
        grid = QGridLayout()
        for i, hex_ in enumerate(PALETTE):
            b = QPushButton()
            b.setFixedSize(22, 22)
            b.setStyleSheet("background:%s; border:1px solid #111;" % hex_)
            b.setToolTip("Klik = popředí, Alt+klik = pozadí")
            b.clicked.connect(lambda _=False, h=hex_: self.set_color(QColor(h), bool(QApplication.keyboardModifiers() & Qt.AltModifier)))
            grid.addWidget(b, i // 6, i % 6)
        cl.addLayout(grid)
        cl.addStretch(1)
        d2 = QDockWidget("Barvy", self)
        d2.setWidget(cw)
        self.addDockWidget(Qt.RightDockWidgetArea, d2)
        # historie
        self.hist_list = QListWidget()
        self.hist_list.itemClicked.connect(lambda it: self.jump_history(self.hist_list.row(it)))
        d3 = QDockWidget("Historie", self)
        d3.setWidget(self.hist_list)
        self.addDockWidget(Qt.RightDockWidgetArea, d3)
        self.set_color(self.fg, False)
        self.set_color(self.bg, True)

    def _build_status(self):
        sb = self.statusBar()
        self.coord_label, self.info_label = QLabel(""), QLabel("")
        sb.addWidget(self.coord_label, 1)
        sb.addPermanentWidget(self.info_label)
        sb.addPermanentWidget(QLabel("%s %s" % (APP_NAME, APP_VERSION)))

    def _apply_theme(self):
        self.setStyleSheet("""
            QMainWindow, QDialog, QDockWidget, QWidget { background:#333333; color:#E6E6E6; }
            QMenuBar { background:#2B2B2B; } QMenuBar::item:selected, QMenu::item:selected { background:#9F00A7; }
            QMenu { background:#2F2F2F; border:1px solid #555; }
            QToolBar { background:#2B2B2B; border:0; spacing:3px; padding:3px; }
            QToolButton { color:#E6E6E6; padding:6px; min-width:20px; border:1px solid transparent; }
            QToolButton:hover { background:#444; border-color:#666; } QToolButton:checked { background:#9F00A7; border-color:#C040C8; }
            QPushButton, QComboBox, QSpinBox, QLineEdit, QPlainTextEdit, QFontComboBox { background:#454545; border:1px solid #666; padding:3px 6px; color:#EEE; }
            QPushButton:hover { border-color:#C040C8; }
            QListWidget { background:#2B2B2B; border:1px solid #555; } QListWidget::item:selected { background:#9F00A7; }
            QDockWidget::title { background:#2B2B2B; padding:5px; }
            QStatusBar { background:#9F00A7; color:white; } QStatusBar QLabel { color:white; background:transparent; }
            QSlider::groove:horizontal { height:4px; background:#555; } QSlider::handle:horizontal { background:#C040C8; width:12px; margin:-5px 0; }
        """)

    # --- stav, historie ----------------------------------------------------------
    def set_document(self, doc: GDoc):
        self.doc = doc
        self.history, self.hindex, self.dirty = [("Otevřeno", doc.snapshot())], 0, False
        self.canvas.set_doc(doc)
        self.refresh_panels()
        QTimer.singleShot(0, self.canvas.fit_view)

    def commit(self, label: str):
        if self.doc is None:
            return
        del self.history[self.hindex + 1:]
        self.history.append((label, self.doc.snapshot()))
        self.history = self.history[-60:]
        self.hindex, self.dirty = len(self.history) - 1, True
        self.refresh_panels()

    def undo(self):
        if self.hindex > 0:
            self.jump_history(self.hindex - 1)

    def redo(self):
        if self.hindex < len(self.history) - 1:
            self.jump_history(self.hindex + 1)

    def jump_history(self, index):
        if not (0 <= index < len(self.history)):
            return
        self.hindex = index
        self.doc.restore(self.history[index][1])
        self.dirty = True
        self.canvas.update()
        self.refresh_panels()

    def refresh_panels(self):
        self.refresh_layers()
        self.hist_list.blockSignals(True)
        self.hist_list.clear()
        for i, (label, _) in enumerate(self.history):
            it = QListWidgetItem(("▶ " if i == self.hindex else "   ") + label)
            self.hist_list.addItem(it)
        self.hist_list.setCurrentRow(self.hindex)
        self.hist_list.blockSignals(False)
        self._update_info()
        self.setWindowTitle("%s%s — %s" % ("● " if self.dirty else "", self.doc.title if self.doc else "", APP_NAME))

    def _update_info(self):
        if self.doc is not None:
            self.info_label.setText("%d × %d px  ·  %d %%" % (self.doc.w, self.doc.h, int(self.canvas.zoom * 100)))

    def refresh_layers(self):
        self._updating = True
        self.layer_list.clear()
        d = self.doc
        n = len(d.layers)
        for i in range(n - 1, -1, -1):
            l = d.layers[i]
            it = QListWidgetItem(l.name + ("  🔒" if l.locked else ""))
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if l.visible else Qt.Unchecked)
            it.setData(Qt.UserRole, i)
            if l.image.width() and l.image.height():
                it.setIcon(QIcon(QPixmap.fromImage(l.image.scaled(36, 36, Qt.KeepAspectRatio, Qt.FastTransformation))))
            self.layer_list.addItem(it)
        self.layer_list.setCurrentRow(n - 1 - d.active)
        cur = d.active_layer()
        if cur is not None:
            self.opacity_slider.setValue(int(round(cur.opacity * 100)))
            self.blend_combo.setCurrentIndex(max(0, self.blend_combo.findData(cur.blend)))
        self._updating = False

    def _layer_selected(self, row):
        if self._updating or row < 0:
            return
        self.doc.active = len(self.doc.layers) - 1 - row
        cur = self.doc.active_layer()
        self._updating = True
        self.opacity_slider.setValue(int(round(cur.opacity * 100)))
        self.blend_combo.setCurrentIndex(max(0, self.blend_combo.findData(cur.blend)))
        self._updating = False

    def _layer_item_changed(self, item):
        if self._updating:
            return
        l = self.doc.layers[item.data(Qt.UserRole)]
        l.visible = item.checkState() == Qt.Checked
        self.doc.render(l.rect())
        self.canvas.update()
        self.commit("Viditelnost vrstvy")

    def _opacity_changed(self, v):
        l = self.doc.active_layer() if self.doc else None
        if self._updating or l is None:
            return
        l.opacity = v / 100.0
        self.doc.render(l.rect())
        self.canvas.update()

    def _blend_changed(self, _):
        l = self.doc.active_layer()
        if l is not None:
            l.blend = self.blend_combo.currentData()
            self.doc.render(l.rect())
            self.canvas.update()
            self.commit("Režim prolnutí")

    # --- barvy a nástroje ------------------------------------------------------------
    def set_color(self, color: QColor, as_bg: bool):
        if as_bg:
            self.bg = QColor(color)
        else:
            self.fg = QColor(color)
        for b, c in ((self.fg_btn, self.fg), (self.bg_btn, self.bg)):
            b.setStyleSheet("background:%s; color:%s;" % (c.name(), "#000" if c.lightness() > 128 else "#FFF"))

    def _choose(self, which):
        c = pick_color(self, self.bg if which == "bg" else self.fg)
        if c:
            self.set_color(c, which == "bg")

    def swap_colors(self):
        fg, bg = QColor(self.fg), QColor(self.bg)
        self.set_color(bg, False)
        self.set_color(fg, True)

    def select_tool(self, key):
        self.canvas.tool = key
        self.tool_actions[key].setChecked(True)
        self.canvas._crop = None
        self.canvas.update_cursor()
        self.canvas.update()

    def canvas_key(self, e):
        k = e.key()
        if k == Qt.Key_BracketLeft:
            self.size_spin.setValue(max(1, int(self.brush_size * 0.85)))
        elif k == Qt.Key_BracketRight:
            self.size_spin.setValue(int(self.brush_size * 1.18) + 1)
        elif k == Qt.Key_X:
            self.swap_colors()
        elif k == Qt.Key_D:
            self.set_color(QColor("#000000"), False)
            self.set_color(QColor("#FFFFFF"), True)

    # --- soubor --------------------------------------------------------------------------
    def _confirm_discard(self) -> bool:
        if not self.dirty:
            return True
        a = QMessageBox.question(self, "Neuložené změny", "Dokument obsahuje neuložené změny. Chcete je uložit?",
                                 QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Yes)
        if a == QMessageBox.Cancel:
            return False
        return self.save() if a == QMessageBox.Yes else True

    def new_document(self):
        if not self._confirm_discard():
            return
        dlg = NewDocDialog(self)
        if dlg.exec_() != QDialog.Accepted:
            return
        mode = dlg.bg.currentData()
        color = {"white": QColor("white"), "bg": QColor(self.bg), "transparent": None}[mode]
        self.set_document(new_doc(dlg.w.value(), dlg.h.value(), color))

    def open_dialog(self):
        if not self._confirm_discard():
            return
        dlg = ExplorerOpenDialog(self)
        if dlg.exec_() == QDialog.Accepted and dlg.selected_path:
            self.open_path(dlg.selected_path, skip_confirm=True)

    def open_image_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "Otevřít obrázek", "", "Obrázky (*.png *.jpg *.jpeg *.bmp *.gif *.webp *.tif *.tiff);;Všechny soubory (*)")
        if path and self._confirm_discard():
            self.open_path(path, skip_confirm=True)

    def open_path(self, path, skip_confirm=False):
        if not skip_confirm and self.doc is not None and not self._confirm_discard():
            return
        try:
            doc = load_doc(path) if path.lower().endswith(".vlcr") else import_image_doc(path)
        except Exception as e:
            QMessageBox.critical(self, "Soubor nelze otevřít", str(e))
            return
        self.set_document(doc)

    def save(self) -> bool:
        return self._save_to(self.doc.path) if self.doc.path else self.save_as()

    def save_as(self) -> bool:
        start = self.doc.path or os.path.join(os.path.expanduser("~"), self.doc.title + ".vlcr")
        path, _ = QFileDialog.getSaveFileName(self, "Uložit grafiku", start, "Grafika VLČR (*.vlcr)")
        return self._save_to(path) if path else False

    def _save_to(self, path) -> bool:
        try:
            save_doc(self.doc, path)
        except Exception as e:
            QMessageBox.critical(self, "Uložení se nezdařilo", str(e))
            return False
        self.dirty = False
        self.refresh_panels()
        self.statusBar().showMessage("Uloženo: " + self.doc.path, 4000)
        return True

    def place_image(self):
        path, _ = QFileDialog.getOpenFileName(self, "Vložit obrázek", "", "Obrázky (*.png *.jpg *.jpeg *.bmp *.gif *.webp *.tif *.tiff)")
        img = QImage(path) if path else QImage()
        if img.isNull():
            return
        self._insert_image_layer(img.convertToFormat(FMT), Path(path).stem)

    def _insert_image_layer(self, img: QImage, name: str):
        layer = Layer(name, img)
        layer.x, layer.y = (self.doc.w - img.width()) // 2, (self.doc.h - img.height()) // 2
        self.insert_layer(layer)
        self.commit("Vložení obrázku")

    def export_image(self):
        path, flt = QFileDialog.getSaveFileName(self, "Exportovat obrázek", self.doc.title + ".png",
                                                "PNG (*.png);;JPEG (*.jpg *.jpeg);;WebP (*.webp);;BMP (*.bmp);;TIFF (*.tif *.tiff)")
        if not path:
            return
        ext = Path(path).suffix.lower()
        if not ext:
            ext = {"PNG": ".png", "JPEG": ".jpg", "WebP": ".webp", "BMP": ".bmp", "TIFF": ".tif"}.get(flt.split(" ")[0], ".png")
            path += ext
        lossy = ext in (".jpg", ".jpeg", ".webp")
        quality = -1
        if lossy:
            quality, ok = QInputDialogGetInt(self, "Kvalita", "Kvalita (1–100):", 92, 1, 100)
            if not ok:
                return
        img = self.doc.flattened(QColor("white") if ext in (".jpg", ".jpeg", ".bmp") else None)
        if not img.save(path, None, quality):
            QMessageBox.warning(self, "Export", "Obrázek se nepodařilo uložit.")
        else:
            self.statusBar().showMessage("Exportováno: " + path, 4000)

    def export_pdf(self):
        path, _ = QFileDialog.getSaveFileName(self, "Exportovat do PDF", self.doc.title + ".pdf", "PDF (*.pdf)")
        if not path:
            return
        printer = QPrinter(QPrinter.HighResolution)
        printer.setOutputFormat(QPrinter.PdfFormat)
        printer.setOutputFileName(path if path.lower().endswith(".pdf") else path + ".pdf")
        printer.setOrientation(QPrinter.Landscape if self.doc.w > self.doc.h else QPrinter.Portrait)
        painter = QPainter(printer)
        img = self.doc.flattened(QColor("white"))
        target = painter.viewport()
        size = img.size()
        size.scale(target.size(), Qt.KeepAspectRatio)
        painter.setViewport(target.x(), target.y(), size.width(), size.height())
        painter.setWindow(img.rect())
        painter.drawImage(0, 0, img)
        painter.end()

    # --- úpravy, výběr ----------------------------------------------------------------
    def select_all(self):
        path = QPainterPath()
        path.addRect(QRectF(0, 0, self.doc.w, self.doc.h))
        self.doc.selection = path
        self.canvas.update()
        self.commit("Vybrat vše")

    def deselect(self):
        if self.doc.selection is not None:
            self.doc.selection = None
            self.canvas.update()
            self.commit("Zrušit výběr")

    def invert_selection(self):
        if self.doc.selection is None:
            return
        full = QPainterPath()
        full.addRect(QRectF(0, 0, self.doc.w, self.doc.h))
        res = full.subtracted(self.doc.selection)
        self.doc.selection = res if not res.isEmpty() else None
        self.canvas.update()
        self.commit("Invertovat výběr")

    def _raster_layer(self) -> Optional[Layer]:
        l = self.doc.active_layer()
        if l is None or l.locked or not l.visible:
            self.statusBar().showMessage("Vrstva je skrytá nebo zamčená.", 3000)
            return None
        if l.kind != "raster":
            l.kind, l.params = "raster", {}
        return l

    def clear_selection_content(self):
        l = self._raster_layer()
        if l is None:
            return
        l.image.detach()
        p = QPainter(l.image)
        p.setCompositionMode(QPainter.CompositionMode_Clear)
        if self.doc.selection is not None:
            p.translate(-l.x, -l.y)
            p.fillPath(self.doc.selection, QColor(0, 0, 0))
        else:
            p.fillRect(l.image.rect(), QColor(0, 0, 0))
        p.end()
        self.doc.render(l.rect())
        self.canvas.update()
        self.commit("Smazání obsahu")

    def fill_selection(self):
        l = self._raster_layer()
        if l is None:
            return
        l.image.detach()
        p = QPainter(l.image)
        p.translate(-l.x, -l.y)
        if self.doc.selection is not None:
            p.fillPath(self.doc.selection, QBrush(self.fg))
        else:
            p.fillRect(QRectF(l.rect()), QBrush(self.fg))
        p.end()
        self.doc.render(l.rect())
        self.canvas.update()
        self.commit("Vyplnění barvou")

    def copy_selection(self, cut=False):
        l = self.doc.active_layer()
        if l is None:
            return
        sel = self.doc.selection
        rect = l.rect() if sel is None else sel.boundingRect().toAlignedRect().intersected(l.rect())
        if rect.isEmpty():
            return
        out = transparent_image(rect.width(), rect.height())
        p = QPainter(out)
        if sel is not None:
            p.setClipPath(sel.translated(-rect.x(), -rect.y()))
        p.drawImage(l.x - rect.x(), l.y - rect.y(), l.image)
        p.end()
        QApplication.clipboard().setImage(out)
        if cut:
            self.clear_selection_content()

    def paste(self):
        img = QApplication.clipboard().image()
        if img.isNull():
            self.statusBar().showMessage("Ve schránce není obrázek.", 3000)
            return
        self._insert_image_layer(img.convertToFormat(FMT), "Vložená vrstva")

    # --- obraz -------------------------------------------------------------------------
    def apply_crop(self, rect: QRect):
        rect = rect.intersected(QRect(0, 0, self.doc.w, self.doc.h))
        if rect.width() < 1 or rect.height() < 1:
            return
        for l in self.doc.layers:
            l.x -= rect.x()
            l.y -= rect.y()
        self.doc.w, self.doc.h, self.doc.selection = rect.width(), rect.height(), None
        self.doc.rebuild_cache()
        self.canvas.fit_view()
        self.commit("Ořez")

    def crop_selection(self):
        if self.doc.selection is not None:
            self.apply_crop(self.doc.selection.boundingRect().toAlignedRect())

    def canvas_size(self):
        dlg = SizeDialog(self, "Velikost plátna", self.doc.w, self.doc.h, False)
        if dlg.exec_() != QDialog.Accepted:
            return
        nw, nh = dlg.w.value(), dlg.h.value()
        dx, dy = (nw - self.doc.w) // 2, (nh - self.doc.h) // 2
        for l in self.doc.layers:
            l.x += dx
            l.y += dy
        self.doc.w, self.doc.h, self.doc.selection = nw, nh, None
        self.doc.rebuild_cache()
        self.canvas.fit_view()
        self.commit("Velikost plátna")

    def image_size(self):
        dlg = SizeDialog(self, "Velikost obrázku", self.doc.w, self.doc.h, True)
        if dlg.exec_() != QDialog.Accepted:
            return
        nw, nh = dlg.w.value(), dlg.h.value()
        sx, sy = nw / float(self.doc.w), nh / float(self.doc.h)
        for l in self.doc.layers:
            l.image = l.image.scaled(max(1, int(l.image.width() * sx)), max(1, int(l.image.height() * sy)),
                                     Qt.IgnoreAspectRatio, Qt.SmoothTransformation).convertToFormat(FMT)
            l.x, l.y, l.kind, l.params = int(l.x * sx), int(l.y * sy), "raster", {}
        self.doc.w, self.doc.h, self.doc.selection = nw, nh, None
        self.doc.rebuild_cache()
        self.canvas.fit_view()
        self.commit("Velikost obrázku")

    def _doc_transform(self, kind):
        d = self.doc
        W, H = d.w, d.h
        for l in d.layers:
            w, h = l.image.width(), l.image.height()
            if kind == "cw":
                l.image, l.x, l.y = l.image.transformed(QTransform().rotate(90)), H - (l.y + h), l.x
            elif kind == "ccw":
                l.image, l.x, l.y = l.image.transformed(QTransform().rotate(-90)), l.y, W - (l.x + w)
            elif kind == "180":
                l.image, l.x, l.y = l.image.transformed(QTransform().rotate(180)), W - (l.x + w), H - (l.y + h)
            elif kind == "fh":
                l.image, l.x = l.image.mirrored(True, False), W - (l.x + w)
            else:
                l.image, l.y = l.image.mirrored(False, True), H - (l.y + h)
            l.image = l.image.convertToFormat(FMT)
            l.kind, l.params = "raster", {}
        if kind in ("cw", "ccw"):
            d.w, d.h = H, W
        d.selection = None
        d.rebuild_cache()
        self.canvas.fit_view()
        self.commit("Transformace obrazu")

    # --- vrstvy ---------------------------------------------------------------------------
    def insert_layer(self, layer: Layer):
        self.doc.layers.insert(self.doc.active + 1, layer)
        self.doc.active += 1
        self.doc.render(layer.rect())
        self.canvas.update()

    def new_layer(self):
        n = len(self.doc.layers) + 1
        self.insert_layer(Layer("Vrstva %d" % n, transparent_image(self.doc.w, self.doc.h)))
        self.commit("Nová vrstva")

    def duplicate_layer(self):
        l = self.doc.active_layer()
        if l is None:
            return
        c = l.clone()
        c.name += " kopie"
        c.image = QImage(l.image)
        self.insert_layer(c)
        self.commit("Duplikace vrstvy")

    def delete_layer(self):
        d = self.doc
        if len(d.layers) <= 1:
            self.statusBar().showMessage("Dokument musí mít alespoň jednu vrstvu.", 3000)
            return
        r = d.layers[d.active].rect()
        del d.layers[d.active]
        d.active = max(0, d.active - 1)
        d.render(r)
        self.canvas.update()
        self.commit("Smazání vrstvy")

    def move_layer(self, direction):
        d = self.doc
        j = d.active + direction
        if 0 <= j < len(d.layers):
            d.layers[d.active], d.layers[j] = d.layers[j], d.layers[d.active]
            d.active = j
            d.rebuild_cache()
            self.canvas.update()
            self.commit("Pořadí vrstev")

    def _merge(self, layers: List[Layer], name: str) -> Layer:
        rect = layers[0].rect()
        for l in layers[1:]:
            rect = rect.united(l.rect())
        img = transparent_image(rect.width(), rect.height())
        p = QPainter(img)
        for l in layers:
            if l.visible:
                p.setOpacity(l.opacity)
                p.setCompositionMode(BLEND_BY_KEY.get(l.blend, QPainter.CompositionMode_SourceOver))
                p.drawImage(l.x - rect.x(), l.y - rect.y(), l.image)
        p.end()
        out = Layer(name, img)
        out.x, out.y = rect.x(), rect.y()
        return out

    def merge_down(self):
        d = self.doc
        i = d.active
        if i < 1:
            return
        merged = self._merge([d.layers[i - 1], d.layers[i]], d.layers[i - 1].name)
        d.layers[i - 1:i + 1] = [merged]
        d.active = i - 1
        d.rebuild_cache()
        self.canvas.update()
        self.commit("Sloučení dolů")

    def merge_visible(self):
        d = self.doc
        vis = [l for l in d.layers if l.visible]
        if len(vis) < 2:
            return
        merged = self._merge(vis, "Sloučená vrstva")
        first = d.layers.index(vis[0])
        d.layers = [l for l in d.layers if not l.visible]
        d.layers.insert(min(first, len(d.layers)), merged)
        d.active = d.layers.index(merged)
        d.rebuild_cache()
        self.canvas.update()
        self.commit("Sloučení viditelných")

    def flatten(self):
        d = self.doc
        if len(d.layers) < 2:
            return
        merged = self._merge(d.layers, "Pozadí")
        d.layers, d.active = [merged], 0
        d.rebuild_cache()
        self.canvas.update()
        self.commit("Sloučení všech vrstev")

    def layer_props(self):
        l = self.doc.active_layer()
        dlg = LayerPropsDialog(self, l)
        if dlg.exec_() == QDialog.Accepted:
            l.name, l.opacity, l.blend = dlg.name.text() or l.name, dlg.opacity.value() / 100.0, dlg.blend.currentData()
            self.doc.rebuild_cache()
            self.canvas.update()
            self.commit("Vlastnosti vrstvy")

    def edit_text_dialog(self, params: Optional[dict]) -> Optional[dict]:
        dlg = TextDialog(self, params, self.fg)
        return dlg.params() if dlg.exec_() == QDialog.Accepted else None

    def edit_text_layer(self):
        l = self.doc.active_layer()
        if l is None or l.kind != "text":
            self.statusBar().showMessage("Vyberte textovou vrstvu.", 3000)
            return
        params = self.edit_text_dialog(dict(l.params))
        if params:
            l.params = params
            l.rerender()
            self.doc.rebuild_cache()
            self.canvas.update()
            self.commit("Úprava textu")

    def edit_shape_layer(self):
        l = self.doc.active_layer()
        if l is None or l.kind != "shape":
            self.statusBar().showMessage("Vyberte tvarovou vrstvu.", 3000)
            return
        dlg = ShapeDialog(self, l.params)
        if dlg.exec_() == QDialog.Accepted:
            old_pad = int(math.ceil(float(l.params.get("stroke_w", 0)) / 2.0)) + 3
            l.params = dlg.params()
            l.rerender()
            l.x += old_pad - (int(math.ceil(float(l.params["stroke_w"]) / 2.0)) + 3)
            l.y += old_pad - (int(math.ceil(float(l.params["stroke_w"]) / 2.0)) + 3)
            self.doc.rebuild_cache()
            self.canvas.update()
            self.commit("Úprava tvaru")

    def rasterize(self):
        l = self.doc.active_layer()
        if l is not None and l.kind != "raster":
            l.kind, l.params = "raster", {}
            self.commit("Rasterizace")

    def transform_layer(self):
        l = self._raster_layer()
        if l is None:
            return
        dlg = TransformDialog(self)
        if dlg.exec_() != QDialog.Accepted:
            return
        cx, cy = l.x + l.image.width() / 2.0, l.y + l.image.height() / 2.0
        t = QTransform().rotate(dlg.angle.value()).scale(dlg.sx.value() / 100.0, dlg.sy.value() / 100.0)
        l.image = l.image.transformed(t, Qt.SmoothTransformation).convertToFormat(FMT)
        l.x, l.y = int(cx - l.image.width() / 2.0), int(cy - l.image.height() / 2.0)
        self.doc.rebuild_cache()
        self.canvas.update()
        self.commit("Transformace vrstvy")

    def flip_layer(self, horizontal):
        l = self._raster_layer()
        if l is None:
            return
        l.image = l.image.mirrored(horizontal, not horizontal)
        self.doc.rebuild_cache()
        self.canvas.update()
        self.commit("Překlopení vrstvy")

    # --- úpravy barev a filtry ------------------------------------------------------------
    def run_param(self, title, params, func):
        l = self._raster_layer()
        if l is None:
            return
        dlg = ParamDialog(self, title, params, func)
        if dlg.exec_() == QDialog.Accepted:
            self.canvas.update()
            self.commit(title)
        else:
            self.canvas.update()

    def run_direct(self, label, func):
        l = self._raster_layer()
        if l is None:
            return
        arr = qimage_to_array(l.image)
        res = blend_with_mask(arr, func(arr), self.doc.selection_mask(l))
        l.image = array_to_qimage(res)
        self.doc.render(l.rect())
        self.canvas.update()
        self.commit(label)

    # --- ostatní ----------------------------------------------------------------------------
    def about(self):
        QMessageBox.about(self, "O aplikaci Photkovytvářeč",
                          "<h2>%s</h2><p>Grafický editor ze sady VLČR Kancelář.</p><p>Verze %s</p>"
                          "<p>Vrstvy, výběry, štětce, úpravy barev a filtry. Soubory se ukládají do formátu .vlcr.</p>"
                          % (APP_NAME, APP_VERSION))

    def closeEvent(self, e):
        if self._confirm_discard():
            e.accept()
        else:
            e.ignore()

    def dragEnterEvent(self, e):
        if any(u.isLocalFile() and u.toLocalFile().lower().endswith((".vlcr",) + IMAGE_EXT) for u in e.mimeData().urls()):
            e.acceptProposedAction()

    def dropEvent(self, e):
        for u in e.mimeData().urls():
            if u.isLocalFile() and u.toLocalFile().lower().endswith((".vlcr",) + IMAGE_EXT):
                e.acceptProposedAction()
                path = u.toLocalFile()
                QTimer.singleShot(0, lambda p=path: self.open_path(p))
                break


def QInputDialogGetInt(parent, title, label, value, lo, hi):
    from PyQt5.QtWidgets import QInputDialog
    return QInputDialog.getInt(parent, title, label, value, lo, hi)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--version" in argv:
        print(APP_VERSION)
        return 0
    initial = next((a for a in argv if not a.startswith("-")), None)
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("VLCR")
    app.setDesktopFileName("vlcr-photkovytvarec")
    app.setFont(QFont("Segoe UI", 9))
    app.setWindowIcon(app_icon())
    win = PhotoWindow(initial)
    win.show()
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())