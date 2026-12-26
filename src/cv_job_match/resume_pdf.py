"""Render a Markdown resume as an A4 document for the Application Pack."""

import logging
from pathlib import Path

import mistune
from fpdf import FPDF, FontFace, TextStyle

from cv_job_match.constants import RESUME_PAPER_SIZE

logger = logging.getLogger(__name__)

FONT_DIR = Path(__file__).parent / "fonts"
FONT_FAMILY = "LiberationSans"
FONT_STYLES = {"": "Regular", "B": "Bold", "I": "Italic", "BI": "BoldItalic"}
ACCENT_COLOR = "#1D556F"
BODY_STYLE = "line-height: 1.5"
RULE_WIDTH_MM = 25.4 / 96  # One CSS pixel.
TAG_STYLES = {
    "h1": TextStyle(font_style="B", font_size_pt=20, color="#183450", b_margin=0.2),
    "h2": TextStyle(font_style="B", font_size_pt=14, color=ACCENT_COLOR, t_margin=4, b_margin=0.2),
    "h3": TextStyle(font_style="B", font_size_pt=12, color="#183450", t_margin=3, b_margin=0.1),
    "p": TextStyle(t_margin=2),
    "li": TextStyle(l_margin=5, t_margin=0.5),
    "ul": TextStyle(t_margin=0.7),
    "ol": TextStyle(t_margin=0.7),
    "code": FontFace(family=FONT_FAMILY),
    "pre": TextStyle(font_family=FONT_FAMILY, t_margin=2),
}


class ResumeRenderer(mistune.HTMLRenderer):
    """Provide section rules and body text spacing for the PDF template."""

    def heading(self, text: str, level: int, **attrs: object) -> str:
        """Add a horizontal rule below each second-level heading."""
        heading = super().heading(text, level, **attrs)
        return heading + self.thematic_break() if level == 2 else heading

    def paragraph(self, text: str) -> str:
        """Render a paragraph with the resume's body text spacing."""
        return f'<p style="{BODY_STYLE}">{text}</p>\n'

    def list(self, text: str, ordered: bool, **attrs: object) -> str:
        """Apply body text spacing and preserve the starting number of ordered lists."""
        tag = "ol" if ordered else "ul"
        start = attrs.get("start") if ordered else None
        attributes = self.render_attrs({"style": BODY_STYLE, "start": start})
        return f"<{tag}{attributes}>\n{text}</{tag}>\n"


def render_resume_pdf(resume_markdown: str) -> bytes:
    """Render a Markdown resume in memory using the bundled Liberation Sans fonts.

    Args:
        resume_markdown: The resume in Markdown.

    Returns:
        The PDF bytes ready to send as a document.
    """
    logger.debug("Rendering %d characters of resume Markdown", len(resume_markdown))
    pdf = FPDF(format=RESUME_PAPER_SIZE)
    pdf.set_margins(18, 18, 18)
    pdf.set_auto_page_break(True, margin=14)
    pdf.add_page()
    for style, suffix in FONT_STYLES.items():
        pdf.add_font(FONT_FAMILY, style=style, fname=FONT_DIR / f"{FONT_FAMILY}-{suffix}.ttf")
    pdf.set_font(FONT_FAMILY, size=11)
    pdf.set_text_color(31, 41, 52)
    pdf.set_draw_color(136, 136, 136)
    pdf.set_line_width(RULE_WIDTH_MM)
    markdown = mistune.create_markdown(renderer=ResumeRenderer())
    pdf.write_html(markdown(resume_markdown), tag_styles=TAG_STYLES, li_prefix_color=ACCENT_COLOR)
    document = bytes(pdf.output())
    logger.info("Rendered resume PDF with %d pages (%d bytes)", pdf.page_no(), len(document))
    return document
