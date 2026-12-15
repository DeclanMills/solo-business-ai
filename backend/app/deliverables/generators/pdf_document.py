"""General PDF guide / document generator (Milestone 9, ReportLab).

Business-type-agnostic: ebooks and guides (digital products), long-form
articles and resource packs (content/affiliate), user manuals and onboarding
docs (micro-SaaS), and service proposals or welcome packs (online services).

Context::

    {
      "title": "...", "subtitle": "...", "author": "...",
      "document_type": "guide" | "ebook" | "manual" | "report" | "checklist",
      "sections": [{"heading": "...", "paragraphs": ["..."], "bullets": ["..."]}],
      "call_to_action": "...", "disclaimer": "..."
    }

Pages are written uncompressed so automated QA can verify the text actually
landed in the PDF. Nothing is published; files go to the Approval Inbox.
"""

from io import BytesIO
import re
from typing import Any

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    ListFlowable,
    ListItem,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
)
from xml.sax.saxutils import escape

from app.deliverables.common import (
    QAReport,
    clean_str,
    clean_str_list,
    find_placeholders,
    find_unverifiable_claims,
    slugify,
)
from app.deliverables.registry import GeneratedFile

PDF_MIME = "application/pdf"
MAX_SECTIONS = 30
MAX_PARAGRAPHS = 20
MAX_BULLETS = 25
DOCUMENT_TYPES = ("guide", "ebook", "manual", "report", "checklist", "document")


def normalise_pdf_context(context: dict[str, Any]) -> dict[str, Any]:
    title = clean_str(context.get("title"), 160) or "Untitled Guide"
    doc_type = clean_str(context.get("document_type"), 20).lower() or "guide"
    if doc_type not in DOCUMENT_TYPES:
        doc_type = "document"
    sections: list[dict[str, Any]] = []
    raw_sections = context.get("sections")
    if isinstance(raw_sections, list):
        for raw in raw_sections[:MAX_SECTIONS]:
            if not isinstance(raw, dict):
                continue
            heading = clean_str(raw.get("heading"), 160)
            paragraphs = clean_str_list(raw.get("paragraphs"), limit=MAX_PARAGRAPHS, item_limit=4000)
            bullets = clean_str_list(raw.get("bullets"), limit=MAX_BULLETS, item_limit=400)
            if heading and (paragraphs or bullets):
                sections.append({"heading": heading, "paragraphs": paragraphs, "bullets": bullets})
    return {
        "title": title,
        "subtitle": clean_str(context.get("subtitle"), 240),
        "author": clean_str(context.get("author"), 120),
        "document_type": doc_type,
        "sections": sections,
        "call_to_action": clean_str(context.get("call_to_action"), 600),
        "disclaimer": clean_str(context.get("disclaimer"), 1000),
    }


def _styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    return {
        "cover_title": ParagraphStyle(
            "CoverTitle", parent=base["Title"], fontSize=28, leading=34, alignment=TA_CENTER,
            textColor=colors.HexColor("#182742"), spaceAfter=12,
        ),
        "cover_sub": ParagraphStyle(
            "CoverSub", parent=base["Normal"], fontSize=14, leading=18, alignment=TA_CENTER,
            textColor=colors.HexColor("#2E5485"),
        ),
        "h1": ParagraphStyle(
            "H1", parent=base["Heading1"], fontSize=18, leading=22,
            textColor=colors.HexColor("#182742"), spaceBefore=6, spaceAfter=8,
        ),
        "body": ParagraphStyle("Body", parent=base["BodyText"], fontSize=11, leading=15, spaceAfter=8),
        "small": ParagraphStyle("Small", parent=base["BodyText"], fontSize=9, leading=12, textColor=colors.grey),
        "toc": ParagraphStyle("Toc", parent=base["BodyText"], fontSize=11, leading=16),
    }


def render_pdf(data: dict[str, Any]) -> bytes:
    buf = BytesIO()
    title = data["title"]

    def _footer(canvas, doc) -> None:  # pragma: no cover - drawing callback
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.grey)
        canvas.drawString(20 * mm, 12 * mm, title[:90])
        canvas.drawRightString(A4[0] - 20 * mm, 12 * mm, f"Page {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=22 * mm,
        bottomMargin=22 * mm,
        title=title,
        author=data["author"] or "Solo Business AI",
        subject=data["subtitle"] or data["document_type"].title(),
        pageCompression=0,
    )
    st = _styles()
    story: list[Any] = [Spacer(1, 60 * mm), Paragraph(escape(title), st["cover_title"])]
    if data["subtitle"]:
        story.append(Paragraph(escape(data["subtitle"]), st["cover_sub"]))
    if data["author"]:
        story += [Spacer(1, 10 * mm), Paragraph(escape(data["author"]), st["cover_sub"])]
    story.append(PageBreak())

    story.append(Paragraph("Contents", st["h1"]))
    for idx, section in enumerate(data["sections"], start=1):
        story.append(Paragraph(f"{idx}. {escape(section['heading'])}", st["toc"]))
    story.append(PageBreak())

    for idx, section in enumerate(data["sections"], start=1):
        story.append(Paragraph(f"{idx}. {escape(section['heading'])}", st["h1"]))
        for para in section["paragraphs"]:
            story.append(Paragraph(escape(para).replace("\n", "<br/>"), st["body"]))
        if section["bullets"]:
            story.append(
                ListFlowable(
                    [ListItem(Paragraph(escape(b), st["body"]), leftIndent=12) for b in section["bullets"]],
                    bulletType="bullet",
                    start="•",
                )
            )
        story.append(Spacer(1, 6 * mm))

    if data["call_to_action"]:
        story += [Paragraph("Next steps", st["h1"]), Paragraph(escape(data["call_to_action"]), st["body"])]
    if data["disclaimer"]:
        story += [Spacer(1, 8 * mm), Paragraph(escape(data["disclaimer"]), st["small"])]

    doc.build(story, onFirstPage=lambda c, d: None, onLaterPages=_footer)
    return buf.getvalue()


_PAGE_RE = re.compile(rb"/Type\s*/Page(?!s)")
_TEXT_RE = re.compile(rb"\((.*?)(?<!\\)\)\s*Tj")


def _extract_text(pdf: bytes) -> str:
    """Best-effort text extraction from uncompressed ReportLab output."""
    chunks = [m.group(1) for m in _TEXT_RE.finditer(pdf)]
    out = b" ".join(chunks).replace(rb"\(", b"(").replace(rb"\)", b")").replace(b"\\\\", b"\\")
    return out.decode("latin-1", errors="ignore")


def validate_pdf_bytes(content: bytes, *, expected_title: str = "", expected_sections: list[str] | None = None) -> dict[str, Any]:
    qa = QAReport()
    qa.add("pdf_header", content.startswith(b"%PDF-"), "File starts with a %PDF- header.")
    qa.add("pdf_trailer", content.rstrip().endswith(b"%%EOF"), "File ends with %%EOF.")
    pages = len(_PAGE_RE.findall(content))
    qa.add("page_count", pages >= 3, f"{pages} pages (cover, contents and at least one content page).")
    qa.add("size_reasonable", 1_000 < len(content) < 20_000_000, f"{len(content)} bytes.")
    text = _extract_text(content)
    if expected_title:
        qa.add("title_rendered", expected_title[:40] in text, "Cover title text is present in the PDF.")
    sections = expected_sections or []
    qa.add("has_sections", bool(sections), f"{len(sections)} content section(s).")
    missing = [s for s in sections if s[:40] not in text]
    qa.add(
        "sections_rendered",
        not missing,
        "All section headings rendered." if not missing else f"Missing: {', '.join(missing[:3])}",
    )
    claims = find_unverifiable_claims(text)
    qa.add("no_unverifiable_claims", not claims, "No invented ratings/sales claims." if not claims else f"Found: {', '.join(claims)}")
    placeholders = find_placeholders(text)
    qa.add("no_placeholders", not placeholders, "No placeholder text." if not placeholders else f"Found: {', '.join(placeholders)}")
    qa.manual = [
        "Open the PDF in Adobe Reader / a browser and check layout and page breaks.",
        "Proof-read the content for accuracy before selling or publishing.",
    ]
    return qa.result()


class PdfDocumentGenerator:
    key = "pdf_document"
    label = "PDF Guide / Document"
    description = (
        "Multi-section PDF (guide, ebook, manual, report or checklist) with cover page, contents "
        "and page numbers. Works for digital products, content sites, micro-SaaS docs and services."
    )

    def generate(self, context: dict[str, Any]) -> list[GeneratedFile]:
        data = normalise_pdf_context(context)
        pdf = render_pdf(data)
        return [
            GeneratedFile(
                variant=data["document_type"],
                title=data["title"],
                file_name=f"{slugify(data['title'])}.pdf",
                mime_type=PDF_MIME,
                content_bytes=pdf,
                metadata={
                    "document_type": data["document_type"],
                    "section_headings": [s["heading"] for s in data["sections"]],
                    "title": data["title"],
                },
            )
        ]

    def validate(self, generated: GeneratedFile) -> dict[str, Any]:
        return validate_pdf_bytes(
            generated.content_bytes,
            expected_title=generated.metadata.get("title", ""),
            expected_sections=generated.metadata.get("section_headings") or [],
        )
