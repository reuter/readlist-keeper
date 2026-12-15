"""Read comic barcodes from a phone photo (works over plain http, unlike live camera access)."""
import io
import math
import re

from PIL import Image, ImageFilter, ImageOps

try:
    import zxingcpp
except ImportError:   # the app still works without scanning
    zxingcpp = None


def _formats():
    """EAN/UPC formats; the name differs between zxing-cpp versions."""
    F = zxingcpp.BarcodeFormat
    if hasattr(F, "EANUPC"):
        return F.EANUPC
    return F.EAN13 | F.EAN8 | F.UPCA | F.UPCE


def _scan(img, addon):
    """(digits, result) pairs found in one image."""
    out = []
    for r in zxingcpp.read_barcodes(img, formats=_formats(), ean_add_on_symbol=addon):
        text = re.sub(r"\D", "", r.text)   # some versions put a space before the add-on
        if text:
            out.append((text, r))
    return out


def _variants(img):
    yield img
    yield ImageOps.autocontrast(img, cutoff=2)
    yield img.filter(ImageFilter.UnsharpMask(radius=3, percent=200, threshold=2))
    eq = ImageOps.equalize(img)
    yield eq
    for t in (100, 128, 156):
        yield eq.point(lambda v, t=t: 255 if v > t else 0)


def _addon_zoom(img, r) -> str | None:
    """The main barcode was found but not the small add-on: straighten, crop the area to its right, zoom in."""
    p = r.position
    tl, tr, bl = p.top_left, p.top_right, p.bottom_left
    angle = math.degrees(math.atan2(tr.y - tl.y, tr.x - tl.x))
    rot = img.rotate(angle, center=(tl.x, tl.y), resample=Image.BICUBIC, fillcolor=255)
    w = math.hypot(tr.x - tl.x, tr.y - tl.y)
    h = max(math.hypot(bl.x - tl.x, bl.y - tl.y), w * 0.25)
    box = (int(tl.x - w * 0.15), int(tl.y - h * 0.6), int(tl.x + w * 1.8), int(tl.y + h * 1.4))
    crop = rot.crop(box)
    scale = max(1.0, 1800 / max(1, crop.width))
    if scale > 1:
        crop = crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.LANCZOS)
    for v in _variants(crop):
        for text, _ in _scan(v, zxingcpp.EanAddOnSymbol.Require):
            if len(text) >= 17:
                return text
    return None


def read(photo: bytes) -> list[str]:
    """All EAN/UPC codes found, with the 5-digit add-on appended when present (17-18 digits)."""
    if zxingcpp is None:
        raise RuntimeError("Barcode reading isn't available in this install.")
    full = ImageOps.exif_transpose(Image.open(io.BytesIO(photo))).convert("L")
    found, hits = [], []
    for size in (2400, 1600, 3200):
        img = full.copy()
        if max(img.size) > size:
            img.thumbnail((size, size))
        for v in _variants(img):
            for text, r in _scan(v, zxingcpp.EanAddOnSymbol.Read):
                if text not in found:
                    found.append(text)
                hits.append((img, r))
            if any(len(t) >= 17 for t in found):
                break
        if any(len(t) >= 17 for t in found):
            break
        # main barcode only: zoom in on where the add-on should be
        for img_, r in hits[:3]:
            text = _addon_zoom(img_, r)
            if text:
                found.append(text)
                break
        if found:
            break
    found.sort(key=len, reverse=True)   # prefer the read that includes the add-on
    return found


def parse(code: str) -> dict:
    """Work out what a code is.
    ISBN (trades): 978/979 + 10 digits.  Comic UPC: 12/13 digits + 5-digit add-on
    (first 3 = issue number, 4th = cover variant, 5th = printing)."""
    digits = re.sub(r"\D", "", code)
    if len(digits) == 13 and digits[:3] in ("978", "979"):
        return {"kind": "isbn", "isbn": digits}
    if len(digits) == 10:
        return {"kind": "isbn", "isbn": digits}
    if len(digits) in (17, 18):
        base, add = digits[:-5], digits[-5:]
        base = base.lstrip("0") if len(base) == 13 and base.startswith("0") else base
        base = base.zfill(12)
        return {"kind": "upc", "base": base, "issue": str(int(add[:3])), "cover": add[3], "printing": add[4],
                "code": digits}
    if len(digits) in (12, 13):
        return {"kind": "upc", "base": digits[-12:], "issue": None, "cover": None, "printing": None, "code": digits}
    return {"kind": "unknown", "code": digits}
