
import sys
import json
import zipfile
import tempfile
import subprocess
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pymupdf as fitz
from rmscene import read_blocks


INKSCAPE = r"C:\Program Files\Inkscape\bin\inkscape.com"
RM_WIDTH = 1872 * 72 / 226
PADDING = 5
RENDERER_VERSION = "0.3.1"


# GlyphRange rectangles are in native tablet pixels, unlike rmc SVG units.
GLYPH_COLORS = {"YELLOW": (1, 1, 0), "GREEN": (0.3, 0.85, 0.3),
                "PINK": (1, 0.4, 0.65), "BLUE": (0.3, 0.65, 1),
                "GRAY": (0.65, 0.65, 0.65), "GREY": (0.65, 0.65, 0.65)}


def glyph_highlights(rm_path, pw):
    scale = pw / 1872
    result = []
    with rm_path.open("rb") as stream:
        for block in read_blocks(stream):
            if type(block).__name__ != "SceneGlyphItemBlock":
                continue
            item = block.item
            if item.deleted_length or item.value is None:
                continue
            glyph = item.value
            color = GLYPH_COLORS.get(glyph.color.name)
            if color is None:
                print(f"Warning: unverified highlight color {glyph.color.name}; using yellow")
                color = GLYPH_COLORS["YELLOW"]
            rects = [fitz.Rect(pw/2 + r.x*scale, r.y*scale,
                               pw/2 + (r.x+r.w)*scale, (r.y+r.h)*scale)
                     for r in glyph.rectangles if r.w > 0 and r.h > 0]
            if rects:
                result.append((rects, color))
    return result


def render_rmdoc(archive_path, output_path):

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)

        # Extract native reMarkable document
        with zipfile.ZipFile(archive_path) as archive:
            archive.extractall(folder)

        content_path = next(folder.glob("*.content"))
        content = json.loads(
            content_path.read_text(encoding="utf-8")
        )

        document_id = content_path.stem
        pdf_path = folder / f"{document_id}.pdf"

        original = fitz.open(stream=pdf_path.read_bytes(),filetype="pdf")
        output = fitz.open()

        # Get page order and original PDF page mapping
        if "cPages" in content:
            ordered_pages = sorted(
                content["cPages"]["pages"],
                key=lambda p: p["idx"]["value"]
            )

            pages = [p["id"] for p in ordered_pages]

            page_map = [
                p.get("redir", {}).get("value", -1)
                for p in ordered_pages
            ]

        else:
            pages = content["pages"]
            page_map = content.get(
                "redirectionPageMap",
                list(range(len(pages)))
            )

        print("Page mapping:", page_map)

        rmc = shutil.which("rmc")

        if not rmc:
            raise RuntimeError("rmc executable not found")

        for i, page_id in enumerate(pages):

            source_index = page_map[i]

            rm_path = (
                folder / document_id / f"{page_id}.rm"
            )

            has_original = (
                0 <= source_index < len(original)
            )

            # Determine original page dimensions
            if has_original:
                pw = original[source_index].rect.width
                ph = original[source_index].rect.height
            else:
                pw = original[0].rect.width
                ph = original[0].rect.height

            # Preserve unannotated pages directly
            if not rm_path.exists():

                if has_original:
                    output.insert_pdf(
                        original,
                        from_page=source_index,
                        to_page=source_index
                    )
                else:
                    output.new_page(width=pw, height=ph)

                print(f"Page {i+1}: no annotations")
                continue

            svg_path = folder / f"{page_id}.svg"
            annotation_path = folder / f"{page_id}.pdf"

            # Render native annotations to SVG
            subprocess.run(
                [
                    rmc,
                    "-f", "rm",
                    "-t", "svg",
                    "-o", str(svg_path),
                    str(rm_path)
                ],
                check=True
            )

            highlights = glyph_highlights(rm_path, pw)

            # Convert SVG to transparent PDF
            subprocess.run(
                [
                    INKSCAPE,
                    str(svg_path),
                    "--export-type=pdf",
                    f"--export-filename={annotation_path}"
                ],
                check=True
            )

            # Recover native annotation boundaries
            svg = ET.parse(svg_path).getroot()

            x, y, w, h = map(
                float, svg.attrib["viewBox"].split()
            )

            # Validated coordinate transformation
            scale = pw / RM_WIDTH

            ax = x * scale + pw / 2
            ay = y * scale
            aw = w * scale
            ah = h * scale

            # Expand page only where necessary
            left = min(0, ax - PADDING)
            top = min(0, ay - PADDING)
            right = max(pw, ax + aw + PADDING)
            bottom = max(ph, ay + ah + PADDING)

            for rects, color in highlights:
                for rect in rects:
                    left = min(left, rect.x0 - PADDING)
                    top = min(top, rect.y0 - PADDING)
                    right = max(right, rect.x1 + PADDING)
                    bottom = max(bottom, rect.y1 + PADDING)

            new_page = output.new_page(
                width=right - left,
                height=bottom - top
            )

            # Place original PDF page
            if has_original:
                new_page.show_pdf_page(
                    fitz.Rect(
                        -left,
                        -top,
                        pw-left,
                        ph-top
                    ),
                    original,
                    source_index
                )

            # Overlay rendered annotations
            with fitz.open(annotation_path) as annotations:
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

            # Create highlight appearances; bake them into page content before saving.
            for rects, color in highlights:
                shifted = [fitz.Rect(r.x0-left, r.y0-top, r.x1-left, r.y1-top)
                           for r in rects]
                annot = new_page.add_highlight_annot(shifted)
                annot.set_colors(stroke=color)
                annot.set_opacity(0.35)
                annot.update()
            print(f"Page {i+1}: {len(highlights)} snap-to-text highlight(s)")

            print(
                f"Page {i+1}: rendered "
                f"(original page {source_index+1}), "
                f"dimensions {right-left:.1f} "
                f"x {bottom-top:.1f}"
            )

        # Flatten annotation appearances without rasterizing searchable text.
        output.bake(annots=True, widgets=False)
        output.save(
            str(output_path),
            garbage=4,
            deflate=True
        )

        output.close()
        original.close()

    print(f"Rendering complete: {output_path}")


if __name__ == "__main__":

    if len(sys.argv) != 3:
        print(
            "Usage: python render_rmdoc.py "
            "input.rmdoc output.pdf"
        )
        sys.exit(1)

    render_rmdoc(sys.argv[1], sys.argv[2])
