"""Read comic barcodes from a phone photo (works over plain http, unlike live camera access)."""
import io
import re

from PIL import Image, ImageOps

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


def read(photo: bytes) -> list[str]:
    """All EAN/UPC codes found, with the 5-digit add-on appended when present (18 digits)."""
    if zxingcpp is None:
        raise RuntimeError("Barcode reading isn't available in this install.")
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(photo))).convert("L")
    if max(img.size) > 2400:   # big phone photos: shrink for speed
        img.thumbnail((2400, 2400))
    found = []
    for attempt in (img, ImageOps.autocontrast(img)):
        for r in zxingcpp.read_barcodes(attempt, formats=_formats(),
                                        ean_add_on_symbol=zxingcpp.EanAddOnSymbol.Read):
            text = re.sub(r"\D", "", r.text)   # some versions put a space before the add-on
            if text and text not in found:
                found.append(text)
        if any(len(t) >= 17 for t in found):
            break
    # prefer the read that includes the add-on
    found.sort(key=len, reverse=True)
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
