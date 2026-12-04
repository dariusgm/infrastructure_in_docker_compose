"""Image work for scanned pages: analysis (blank, colour, crop box), thumbnails and PDF output.

The scanner returns each page as a JPEG at the full A4 scan area. The analysis works at 1/8 scale, which a
JPEG decodes cheaply and which is enough to find the ink. The crop box is then scaled to the full
resolution, so a page is decoded at full size only when a PDF is written, one page at a time.

Crop: the page is trimmed to its ink (everything darker than INK_LEVEL) plus a margin of MARGIN_MM. The
background is assumed to be the white scanner lid. A sheet with no ink at its edges is trimmed at its
last ink, not at its paper edge.
"""

import io
import math
import os

from PIL import Image
from pypdf import PdfWriter

RESOLUTION = int(os.environ.get("SCAN_RESOLUTION", "300"))
MARGIN_MM = 5
# A grey pixel darker than this counts as ink. Paper is about 251 of 255, handwriting is darker.
INK_LEVEL = 200
# A page with less ink than this share of its area is blank.
BLANK_INK_SHARE = 0.002
# A colour scan counts as coloured when the mean saturation is above this value (0-255).
COLOUR_SATURATION = 8
DRAFT_SCALE = 8
THUMB_PIXELS = 360


def _margin_px():
    return round(MARGIN_MM / 25.4 * RESOLUTION)


def _small(data):
    """Full size and a 1/8 scale RGB copy of a JPEG page."""
    with Image.open(io.BytesIO(data)) as image:
        full = image.size
        image.draft("RGB", (full[0] // DRAFT_SCALE, full[1] // DRAFT_SCALE))
        small = image.convert("RGB")
    return full, small


def analyse(data, colour_mode):
    """Blank, colour and crop box of one scanned page.

    Returns a dict: blank (bool), colour (bool: keep the page in colour), box ([left, top, right, bottom]
    in full resolution, or None for a blank page) and size (full width and height).
    """
    full, small = _small(data)
    grey = small.convert("L")
    ink = grey.point(lambda v: 255 if v < INK_LEVEL else 0)
    area = small.size[0] * small.size[1]
    blank = ink.histogram()[255] / area < BLANK_INK_SHARE

    colour = False
    if colour_mode == "colour" and not blank:
        saturation = small.convert("HSV").split()[1]
        histogram = saturation.histogram()
        mean = sum(value * count for value, count in enumerate(histogram)) / area
        colour = mean > COLOUR_SATURATION

    box = None
    bbox = None if blank else ink.getbbox()
    if bbox:
        sx = full[0] / small.size[0]
        sy = full[1] / small.size[1]
        margin = _margin_px()
        box = [
            max(0, math.floor(bbox[0] * sx) - margin),
            max(0, math.floor(bbox[1] * sy) - margin),
            min(full[0], math.ceil(bbox[2] * sx) + margin),
            min(full[1], math.ceil(bbox[3] * sy) + margin),
        ]
    return {"blank": blank, "colour": colour, "box": box, "size": list(full)}


def thumbnail(data, box=None):
    """A small JPEG preview of the page, cropped to box when given."""
    full, small = _small(data)
    if box:
        sx = small.size[0] / full[0]
        sy = small.size[1] / full[1]
        small = small.crop((
            round(box[0] * sx), round(box[1] * sy),
            max(round(box[0] * sx) + 1, round(box[2] * sx)), max(round(box[1] * sy) + 1, round(box[3] * sy)),
        ))
    small.thumbnail((THUMB_PIXELS, THUMB_PIXELS))
    out = io.BytesIO()
    small.save(out, "JPEG", quality=80)
    return out.getvalue()


def write_pdf(pages, out_path, work_dir):
    """Write one PDF from pages, given as (raw_path, box_or_None, colour) in order.

    Each page is decoded and written on its own, then merged, so memory stays at one page at a time. A
    cropped page keeps its real size: the crop is saved at the scan resolution.
    """
    writer = PdfWriter()
    try:
        for number, (raw_path, box, colour) in enumerate(pages, start=1):
            part = os.path.join(work_dir, f"part-{number:03d}.pdf")
            with Image.open(raw_path) as image:
                source = image.crop(tuple(box)) if box else image
                page = source.convert("RGB" if colour else "L")
                page.save(part, "PDF", resolution=float(RESOLUTION))
                page.close()
            writer.append(part)
        with open(out_path, "wb") as f:
            writer.write(f)
    finally:
        writer.close()
