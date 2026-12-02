"""Annotation rendering engine for reMarkable v6 .rm files.

Parses rmscene data and overlays annotations onto the original PDF using PyMuPDF.
"""

import io
import warnings
from dataclasses import dataclass
from pathlib import Path

import fitz  # PyMuPDF
from rmscene import read_tree
from rmscene.scene_items import Line, PenColor, Pen


# reMarkable coordinate system: both axes use 1872 as reference dimension.
# Y ranges from 0 (top) downward. X is centered at 0, ranging -936 to +936.
RM_COORD_REF = 1872
RM_X_OFFSET = RM_COORD_REF / 2  # 936

# Pen color mapping to RGB tuples (0-1 range for PyMuPDF)
COLOR_MAP: dict[int, tuple[float, float, float]] = {
    PenColor.BLACK: (0, 0, 0),
    PenColor.GRAY: (0.5, 0.5, 0.5),
    PenColor.WHITE: (1, 1, 1),
    PenColor.YELLOW: (0.98, 0.86, 0.0),
    PenColor.GREEN: (0.0, 0.7, 0.0),
    PenColor.PINK: (0.95, 0.3, 0.5),
    PenColor.BLUE: (0.1, 0.3, 0.9),
    PenColor.RED: (0.9, 0.1, 0.1),
    PenColor.GRAY_OVERLAP: (0.4, 0.4, 0.4),
    PenColor.HIGHLIGHT: (1.0, 0.95, 0.0),
    PenColor.GREEN_2: (0.0, 0.6, 0.3),
    PenColor.CYAN: (0.0, 0.7, 0.8),
    PenColor.MAGENTA: (0.8, 0.0, 0.6),
    PenColor.YELLOW_2: (0.95, 0.8, 0.0),
}

# Pen types that are erasers (skip rendering)
ERASER_PENS = {Pen.ERASER, Pen.ERASER_AREA}

# Pen types that should render as highlighter (semi-transparent, wide)
HIGHLIGHTER_PENS = {Pen.HIGHLIGHTER_1, Pen.HIGHLIGHTER_2}

# Base width multipliers by pen type
PEN_WIDTH_SCALE: dict[int, float] = {
    Pen.BALLPOINT_1: 1.0,
    Pen.BALLPOINT_2: 1.0,
    Pen.FINELINER_1: 0.8,
    Pen.FINELINER_2: 0.8,
    Pen.MARKER_1: 2.5,
    Pen.MARKER_2: 2.5,
    Pen.HIGHLIGHTER_1: 8.0,
    Pen.HIGHLIGHTER_2: 8.0,
    Pen.PENCIL_1: 1.0,
    Pen.PENCIL_2: 1.0,
    Pen.MECHANICAL_PENCIL_1: 0.6,
    Pen.MECHANICAL_PENCIL_2: 0.6,
    Pen.PAINTBRUSH_1: 2.0,
    Pen.PAINTBRUSH_2: 2.0,
    Pen.CALIGRAPHY: 1.5,
    Pen.SHADER: 3.0,
}


@dataclass
class RenderStats:
    """Statistics from a rendering operation."""
    pages_processed: int = 0
    strokes_rendered: int = 0
    pages_skipped: int = 0
    warnings: list[str] = None

    def __post_init__(self):
        if self.warnings is None:
            self.warnings = []


def render_annotations(
    pdf_path: str | Path,
    rm_files: dict[int, Path],
    output_path: str | Path,
) -> RenderStats:
    """Overlay annotations from .rm files onto a PDF.

    Args:
        pdf_path: Path to the original PDF.
        rm_files: Dict mapping page index to .rm file path.
        output_path: Where to save the annotated PDF.

    Returns:
        RenderStats with counts of processed pages and strokes.
    """
    pdf_path = Path(pdf_path)
    output_path = Path(output_path)
    stats = RenderStats()

    doc = fitz.open(str(pdf_path))

    for page_idx, rm_path in sorted(rm_files.items()):
        if page_idx >= len(doc):
            stats.warnings.append(f"Page {page_idx} exceeds PDF page count ({len(doc)}), skipping")
            stats.pages_skipped += 1
            continue

        try:
            page = doc[page_idx]
            strokes = _render_page(page, rm_path)
            stats.strokes_rendered += strokes
            stats.pages_processed += 1
        except Exception as e:
            stats.warnings.append(f"Failed to render page {page_idx}: {e}")
            stats.pages_skipped += 1

    doc.save(str(output_path))
    doc.close()

    return stats


def _render_page(page: fitz.Page, rm_path: Path) -> int:
    """Render annotations from one .rm file onto a PDF page.

    Returns the number of strokes rendered.
    """
    with open(rm_path, "rb") as f:
        data = f.read()

    try:
        tree = read_tree(io.BytesIO(data))
    except Exception as e:
        warnings.warn(f"Failed to parse {rm_path}: {e}")
        return 0

    page_rect = page.rect
    page_width = page_rect.width
    page_height = page_rect.height

    # The reMarkable uses UNIFORM scaling with 1872 as reference for both axes.
    # X is centered at 0 (offset 936), Y starts at 0 from the top.
    scale = page_width / RM_COORD_REF

    shape = page.new_shape()
    stroke_count = 0

    for item in tree.walk():
        if not isinstance(item, Line):
            continue

        tool = item.tool
        if isinstance(tool, Pen):
            tool_val = tool
        else:
            try:
                tool_val = Pen(tool)
            except ValueError:
                tool_val = None

        # Skip erasers
        if tool_val in ERASER_PENS:
            continue

        points = item.points
        if len(points) < 2:
            continue

        # Get color
        color_val = item.color
        if isinstance(color_val, PenColor):
            color_key = color_val
        else:
            try:
                color_key = PenColor(color_val)
            except ValueError:
                color_key = PenColor.BLACK

        rgb = COLOR_MAP.get(color_key, (0, 0, 0))

        # Determine if this is a highlighter stroke
        is_highlighter = tool_val in HIGHLIGHTER_PENS

        # Calculate stroke width
        pen_scale = PEN_WIDTH_SCALE.get(tool_val, 1.0) if tool_val else 1.0
        avg_width = sum(p.width for p in points) / len(points)
        # Map width: rm width units are roughly 1-30, scale to PDF points
        stroke_width = max(0.5, avg_width * 0.04 * item.thickness_scale * pen_scale * scale)

        # For highlighter, override color to use highlight yellow if using default black
        if is_highlighter and color_key == PenColor.BLACK:
            rgb = COLOR_MAP[PenColor.YELLOW]

        # Draw the stroke as connected line segments
        try:
            # Convert first point (x=0 in RM coords is the center, offset by 936)
            x0 = (points[0].x + RM_X_OFFSET) * scale
            y0 = points[0].y * scale

            for i in range(1, len(points)):
                x1 = (points[i].x + RM_X_OFFSET) * scale
                y1 = points[i].y * scale

                shape.draw_line(fitz.Point(x0, y0), fitz.Point(x1, y1))

                x0, y0 = x1, y1

            if is_highlighter:
                shape.finish(
                    color=rgb,
                    width=stroke_width,
                    stroke_opacity=0.3,
                    lineCap=1,  # round caps
                    lineJoin=1,  # round joins
                )
            else:
                shape.finish(
                    color=rgb,
                    width=stroke_width,
                    lineCap=1,
                    lineJoin=1,
                )

            stroke_count += 1
        except Exception as e:
            warnings.warn(f"Failed to draw stroke: {e}")
            continue

    shape.commit()
    return stroke_count


def pdf_to_png(
    pdf_path: str | Path,
    output_dir: str | Path,
    dpi: int = 200,
    pages: list[int] | None = None,
) -> list[Path]:
    """Convert PDF pages to PNG images.

    Args:
        pdf_path: Path to the PDF file.
        output_dir: Directory to save PNG files.
        dpi: Resolution for rendering. Default 200.
        pages: Optional list of page indices (0-based). None means all pages.

    Returns:
        List of paths to generated PNG files.
    """
    pdf_path = Path(pdf_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    doc = fitz.open(str(pdf_path))
    png_paths = []

    zoom = dpi / 72  # 72 is the default DPI for PDF
    matrix = fitz.Matrix(zoom, zoom)

    page_indices = pages if pages is not None else range(len(doc))

    for page_idx in page_indices:
        if page_idx >= len(doc):
            continue
        page = doc[page_idx]
        pixmap = page.get_pixmap(matrix=matrix)
        png_path = output_dir / f"page_{page_idx + 1}.png"
        pixmap.save(str(png_path))
        png_paths.append(png_path)

    doc.close()
    return png_paths
