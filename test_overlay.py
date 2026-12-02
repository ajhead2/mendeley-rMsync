
import pymupdf as fitz
import xml.etree.ElementTree as ET
from pathlib import Path

# Load original PDF and rendered annotations
original = fitz.open(next(Path("render_test").glob("*.pdf")))
annotations = fitz.open("annotations_inkscape.pdf")

# Read annotation bounding box
svg = ET.parse("annotations_test.svg").getroot()
x, y, w, h = map(float, svg.attrib["viewBox"].split())

# Reference renderer coordinate convention
rm_width = 1872 * 72 / 226

# Original PDF dimensions
page = original[0]
pw = page.rect.width
ph = page.rect.height

# Uniform scaling based on PDF width
scale = pw / rm_width

# Transform annotation coordinates into PDF coordinates
ax = x * scale + pw / 2
ay = y * scale
aw = w * scale
ah = h * scale

# Expand page boundaries to include all annotations
left = min(0, ax)
top = min(0, ay)
right = max(pw, ax + aw)
bottom = max(ph, ay + ah)

# Create expanded PDF page
output = fitz.open()
new_page = output.new_page(
    width=right - left,
    height=bottom - top
)

# Place original PDF without distortion
new_page.show_pdf_page(
    fitz.Rect(-left, -top, pw-left, ph-top),
    original,
    0
)

# Overlay transparent annotations
new_page.show_pdf_page(
    fitz.Rect(
        ax-left,
        ay-top,
        ax+aw-left,
        ay+ah-top
    ),
    annotations,
    0,
    overlay=True
)

# Preserve remaining pages
if len(original) > 1:
    output.insert_pdf(original, from_page=1)

output.save("overlay_test.pdf")

print("Original dimensions:", pw, ph)
print("Coordinate scale:", scale)
print("Annotation position:", ax, ay)
print("Expanded dimensions:", right-left, bottom-top)
