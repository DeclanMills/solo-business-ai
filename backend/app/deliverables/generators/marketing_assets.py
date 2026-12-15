"""Marketing Agent deliverable generator (Milestone 8).

Produces two business-type-agnostic files for owner review:

* ``listing`` — a Markdown storefront listing with headline, descriptions,
  benefit bullets, SEO keywords and promotional copy (social post + email).
* ``preview_image`` — a 1200x900 PNG product preview rendered locally with
  Pillow (zero cost). If the owner opted in to the OpenAI Image API, the
  runtime passes the generated artwork in ``context["ai_image_png"]`` and it is
  composited as the background instead.

Nothing here publishes anything; files go to the Approval Inbox.
"""

from io import BytesIO
import json
import textwrap
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageStat, UnidentifiedImageError

from app.deliverables.registry import GeneratedFile

PREVIEW_SIZE = (1200, 900)
MARKDOWN_MIME = "text/markdown"
PNG_MIME = "image/png"
MIN_KEYWORDS = 3
MAX_KEYWORDS = 20
MAX_LISTING_TITLE = 140

_REQUIRED_SECTIONS = (
    "## Short description",
    "## Description",
    "## Key benefits",
    "## SEO keywords",
    "## Promotional copy",
)

_PALETTE = {
    "bg_top": (24, 39, 66),
    "bg_bottom": (46, 84, 133),
    "accent": (245, 178, 66),
    "text": (255, 255, 255),
    "muted": (210, 222, 238),
}


def _clean_str(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _clean_list(value: Any, *, limit: int, item_limit: int) -> list[str]:
    if isinstance(value, str):
        value = [part for part in value.split(",")]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = str(item or "").strip()[:item_limit]
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
        if len(out) >= limit:
            break
    return out


def normalise_marketing_context(context: dict[str, Any]) -> dict[str, Any]:
    title = _clean_str(context.get("title"), 160) or "Product"
    promo = context.get("promo_copy") if isinstance(context.get("promo_copy"), dict) else {}
    return {
        "title": title,
        "listing_title": _clean_str(context.get("listing_title"), MAX_LISTING_TITLE) or title[:MAX_LISTING_TITLE],
        "headline": _clean_str(context.get("headline"), 80) or title[:80],
        "subheadline": _clean_str(context.get("subheadline"), 140),
        "short_description": _clean_str(context.get("short_description"), 500),
        "long_description": _clean_str(context.get("long_description"), 5000),
        "bullet_points": _clean_list(context.get("bullet_points"), limit=10, item_limit=200),
        "seo_keywords": _clean_list(context.get("seo_keywords"), limit=MAX_KEYWORDS, item_limit=60),
        "promo_copy": {
            "social_post": _clean_str(promo.get("social_post"), 600),
            "email_subject": _clean_str(promo.get("email_subject"), 150),
            "email_body": _clean_str(promo.get("email_body"), 3000),
        },
        "price": _clean_str(context.get("price"), 20),
        "currency": (_clean_str(context.get("currency"), 3) or "GBP").upper(),
    }


def render_listing_markdown(data: dict[str, Any]) -> str:
    price_line = (
        f"**Price:** {data['price']} {data['currency']}"
        if data["price"]
        else "**Price:** _not set — confirm before publishing_"
    )
    bullets = "\n".join(f"- {b}" for b in data["bullet_points"]) or "- _none supplied_"
    keywords = ", ".join(data["seo_keywords"]) or "_none supplied_"
    promo = data["promo_copy"]
    lines = [
        f"# {data['listing_title']}",
        "",
        f"_{data['subheadline']}_" if data["subheadline"] else "",
        "",
        price_line,
        "",
        "## Short description",
        data["short_description"] or "_none supplied_",
        "",
        "## Description",
        data["long_description"] or "_none supplied_",
        "",
        "## Key benefits",
        bullets,
        "",
        "## SEO keywords",
        keywords,
        "",
        "## Promotional copy",
        "### Social post",
        promo["social_post"] or "_none supplied_",
        "",
        "### Email",
        f"**Subject:** {promo['email_subject'] or '_none supplied_'}",
        "",
        promo["email_body"] or "_none supplied_",
        "",
        "---",
        "Draft for owner review. Not published. Contains no invented reviews, ratings or sales figures.",
        "",
    ]
    return "\n".join(lines)


def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # very old Pillow without sized default font
        return ImageFont.load_default()


def _gradient_background(size: tuple[int, int]) -> Image.Image:
    width, height = size
    img = Image.new("RGB", size, _PALETTE["bg_top"])
    draw = ImageDraw.Draw(img)
    top, bottom = _PALETTE["bg_top"], _PALETTE["bg_bottom"]
    for y in range(height):
        ratio = y / max(1, height - 1)
        colour = tuple(int(top[i] + (bottom[i] - top[i]) * ratio) for i in range(3))
        draw.line([(0, y), (width, y)], fill=colour)
    return img


def render_preview_png(data: dict[str, Any], *, ai_image_png: bytes | None = None) -> bytes:
    width, height = PREVIEW_SIZE
    background: Image.Image | None = None
    if ai_image_png:
        try:
            src = Image.open(BytesIO(ai_image_png)).convert("RGB")
            background = src.resize(PREVIEW_SIZE)
            # Darken so overlay text stays readable.
            shade = Image.new("RGB", PREVIEW_SIZE, (0, 0, 0))
            background = Image.blend(background, shade, 0.45)
        except (UnidentifiedImageError, OSError, ValueError):
            background = None
    img = background or _gradient_background(PREVIEW_SIZE)
    draw = ImageDraw.Draw(img)

    margin = 80
    draw.rectangle([margin, margin, margin + 120, margin + 10], fill=_PALETTE["accent"])

    y = margin + 50
    for line in textwrap.wrap(data["headline"], width=26)[:3]:
        draw.text((margin, y), line, font=_font(72), fill=_PALETTE["text"])
        y += 88

    if data["subheadline"]:
        y += 10
        for line in textwrap.wrap(data["subheadline"], width=48)[:2]:
            draw.text((margin, y), line, font=_font(36), fill=_PALETTE["muted"])
            y += 48

    y += 30
    for bullet in data["bullet_points"][:3]:
        text = textwrap.shorten(bullet, width=55, placeholder="…")
        draw.ellipse([margin, y + 12, margin + 16, y + 28], fill=_PALETTE["accent"])
        draw.text((margin + 32, y), text, font=_font(32), fill=_PALETTE["text"])
        y += 52

    if data["price"]:
        badge = f"{data['price']} {data['currency']}"
        bx, by = width - margin - 300, height - margin - 90
        draw.rounded_rectangle([bx, by, bx + 300, by + 90], radius=20, fill=_PALETTE["accent"])
        draw.text((bx + 30, by + 22), badge, font=_font(44), fill=_PALETTE["bg_top"])

    out = BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def validate_listing_markdown(content_bytes: bytes) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def add(name: str, passed: bool, detail: str) -> None:
        checks.append({"name": name, "passed": passed, "detail": detail})

    try:
        text = content_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return {"passed": False, "checks": [{"name": "utf8", "passed": False, "detail": "Not valid UTF-8."}]}

    first = text.splitlines()[0] if text else ""
    title = first[2:].strip() if first.startswith("# ") else ""
    add("title_present", bool(title), "Listing starts with a '# Title' line.")
    add(
        "title_length",
        0 < len(title) <= MAX_LISTING_TITLE,
        f"Title length {len(title)} (max {MAX_LISTING_TITLE}).",
    )
    for section in _REQUIRED_SECTIONS:
        add(f"section:{section[3:]}", section in text, f"Section '{section}' present.")

    keywords: list[str] = []
    if "## SEO keywords" in text:
        block = text.split("## SEO keywords", 1)[1].split("##", 1)[0].strip()
        if not block.startswith("_none"):
            keywords = [k.strip() for k in block.split(",") if k.strip()]
    add(
        "seo_keyword_count",
        MIN_KEYWORDS <= len(keywords) <= MAX_KEYWORDS,
        f"{len(keywords)} SEO keywords (required {MIN_KEYWORDS}-{MAX_KEYWORDS}).",
    )
    lowered = text.lower()
    banned = [p for p in ("5-star", "★★★★★", "best-selling", "#1 bestseller") if p in lowered]
    add(
        "no_unverifiable_claims",
        not banned,
        "No invented ratings/bestseller claims." if not banned else f"Found: {', '.join(banned)}",
    )
    return {"passed": all(c["passed"] for c in checks), "checks": checks}


def validate_preview_png(content_bytes: bytes) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def add(name: str, passed: bool, detail: str) -> None:
        checks.append({"name": name, "passed": passed, "detail": detail})

    try:
        img = Image.open(BytesIO(content_bytes))
        img.load()
    except (UnidentifiedImageError, OSError) as exc:
        return {"passed": False, "checks": [{"name": "png_opens", "passed": False, "detail": str(exc)}]}

    add("png_opens", True, "Image opens with Pillow.")
    add("format_png", img.format == "PNG", f"Format {img.format}.")
    add("dimensions", img.size == PREVIEW_SIZE, f"Size {img.size} (expected {PREVIEW_SIZE}).")
    stddev = ImageStat.Stat(img.convert("L")).stddev[0]
    add("not_blank", stddev > 5.0, f"Luminance std-dev {stddev:.1f} (must be > 5).")
    add(
        "file_size",
        len(content_bytes) <= 5 * 1024 * 1024,
        f"{len(content_bytes)} bytes (max 5 MiB).",
    )
    return {"passed": all(c["passed"] for c in checks), "checks": checks}


class MarketingAssetsGenerator:
    key: str = "marketing_assets"
    label: str = "Marketing Assets (listing, SEO, promo copy + preview image)"
    description: str = (
        "Generates a storefront listing in Markdown (headline, description, benefits, SEO "
        "keywords, social & email promo copy) and a 1200x900 PNG product preview image."
    )

    def generate(self, context: dict[str, Any]) -> list[GeneratedFile]:
        data = normalise_marketing_context(context)
        ai_image = context.get("ai_image_png")
        ai_image_bytes = ai_image if isinstance(ai_image, (bytes, bytearray)) else None
        slug = (
            "".join(ch if ch.isalnum() else "_" for ch in data["title"].lower()).strip("_")[:60]
            or "product"
        )
        meta = {
            "seo_keywords": data["seo_keywords"],
            "currency": data["currency"],
            "price": data["price"] or None,
            "image_source": "openai_image_api" if ai_image_bytes else "pillow_local",
        }
        listing_bytes = render_listing_markdown(data).encode("utf-8")
        preview_bytes = render_preview_png(data, ai_image_png=ai_image_bytes)
        return [
            GeneratedFile(
                variant="listing",
                title=f"{data['title']} — Storefront Listing & Promo Copy",
                file_name=f"{slug}_listing.md",
                mime_type=MARKDOWN_MIME,
                content_bytes=listing_bytes,
                metadata={
                    **meta,
                    "promo_copy": json.loads(json.dumps(data["promo_copy"])),
                    # Structured copy reused when the platform proposes a storefront listing.
                    "listing": {
                        "title": data["listing_title"],
                        "headline": data["headline"],
                        "subheadline": data["subheadline"],
                        "short_description": data["short_description"],
                        "long_description": data["long_description"],
                        "bullet_points": list(data["bullet_points"]),
                    },
                },
            ),
            GeneratedFile(
                variant="preview_image",
                title=f"{data['title']} — Preview Image",
                file_name=f"{slug}_preview.png",
                mime_type=PNG_MIME,
                content_bytes=preview_bytes,
                metadata=meta,
            ),
        ]

    def validate(self, generated: GeneratedFile) -> dict[str, Any]:
        if generated.mime_type == PNG_MIME:
            return validate_preview_png(generated.content_bytes)
        return validate_listing_markdown(generated.content_bytes)
