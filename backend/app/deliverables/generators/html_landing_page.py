"""Self-contained HTML landing page generator (Milestone 9).

Business-type-agnostic: product sales pages, micro-SaaS waitlist/launch pages,
content-site lead magnets and service enquiry pages. Produces ONE static file
with inline CSS, no JavaScript and no external resources, so it can be reviewed
safely and uploaded anywhere later (after owner approval).

Context::

    {"title", "headline", "subheadline", "description",
     "benefits": [...], "features": [{"title", "description"}],
     "faq": [{"question", "answer"}],
     "cta_text", "cta_url", "price", "currency", "meta_description",
     "accent_color": "#RRGGBB"}

All text is HTML-escaped. ``cta_url`` must be https:// or a #fragment; anything
else is replaced with ``#`` and flagged for manual review.
"""

from html import escape
from html.parser import HTMLParser
import re
from typing import Any

from app.deliverables.common import (
    QAReport,
    clean_str,
    clean_str_list,
    find_placeholders,
    find_unverifiable_claims,
    slugify,
)
from app.deliverables.registry import GeneratedFile

HTML_MIME = "text/html"
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
_SAFE_URL = re.compile(r"^(https://[^\s\"'<>]+|#[A-Za-z0-9_-]*)$")
DEFAULT_ACCENT = "#2E5485"


def _pairs(value: Any, a: str, b: str, *, limit: int) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                x, y = clean_str(item.get(a), 160), clean_str(item.get(b), 800)
                if x and y:
                    out.append({a: x, b: y})
            if len(out) >= limit:
                break
    return out


def normalise_landing_context(context: dict[str, Any]) -> dict[str, Any]:
    title = clean_str(context.get("title"), 120) or "Untitled"
    cta_url = clean_str(context.get("cta_url"), 500)
    cta_url_safe = bool(cta_url) and bool(_SAFE_URL.match(cta_url))
    accent = clean_str(context.get("accent_color"), 7)
    return {
        "title": title,
        "headline": clean_str(context.get("headline"), 120) or title,
        "subheadline": clean_str(context.get("subheadline"), 240),
        "description": clean_str(context.get("description"), 2000),
        "benefits": clean_str_list(context.get("benefits"), limit=8, item_limit=200),
        "features": _pairs(context.get("features"), "title", "description", limit=9),
        "faq": _pairs(context.get("faq"), "question", "answer", limit=10),
        "cta_text": clean_str(context.get("cta_text"), 40) or "Get started",
        "cta_url": cta_url if cta_url_safe else "#",
        "cta_url_supplied": bool(cta_url),
        "cta_url_rejected": bool(cta_url) and not cta_url_safe,
        "price": clean_str(context.get("price"), 20),
        "currency": clean_str(context.get("currency"), 3).upper(),
        "meta_description": clean_str(context.get("meta_description"), 160)
        or clean_str(context.get("subheadline"), 160)
        or title,
        "accent_color": accent if _HEX.match(accent or "") else DEFAULT_ACCENT,
    }


def render_landing_html(d: dict[str, Any]) -> str:
    e = escape
    benefits = "".join(f"<li>{e(b)}</li>" for b in d["benefits"])
    features = "".join(
        f'<div class="card"><h3>{e(f["title"])}</h3><p>{e(f["description"])}</p></div>'
        for f in d["features"]
    )
    faq = "".join(
        f"<details><summary>{e(q['question'])}</summary><p>{e(q['answer'])}</p></details>"
        for q in d["faq"]
    )
    price = (
        f'<p class="price">{e(d["currency"])} {e(d["price"])}</p>' if d["price"] else ""
    )
    cta = f'<a class="cta" href="{e(d["cta_url"], quote=True)}">{e(d["cta_text"])}</a>'
    sections = []
    if d["description"]:
        sections.append(f'<section><p class="lead">{e(d["description"])}</p></section>')
    if benefits:
        sections.append(f"<section><h2>Why it helps</h2><ul class=\"benefits\">{benefits}</ul></section>")
    if features:
        sections.append(f'<section><h2>What you get</h2><div class="grid">{features}</div></section>')
    if faq:
        sections.append(f"<section><h2>Questions</h2>{faq}</section>")
    sections.append(f'<section class="final">{price}{cta}</section>')
    accent = d["accent_color"]
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(d["title"])}</title>
<meta name="description" content="{e(d["meta_description"], quote=True)}">
<style>
:root {{ --accent: {accent}; --ink: #18202c; --muted: #5b6676; --bg: #f7f8fa; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; color: var(--ink); background: var(--bg); line-height: 1.6; }}
header {{ background: var(--accent); color: #fff; padding: 72px 24px 64px; text-align: center; }}
header h1 {{ font-size: clamp(2rem, 5vw, 3rem); margin: 0 0 12px; line-height: 1.15; }}
header p {{ font-size: 1.2rem; opacity: .92; margin: 0 auto 28px; max-width: 640px; }}
main {{ max-width: 960px; margin: 0 auto; padding: 24px; }}
section {{ margin: 40px 0; }}
h2 {{ font-size: 1.6rem; margin-bottom: 16px; }}
.lead {{ font-size: 1.15rem; color: var(--muted); }}
.benefits li {{ margin: 8px 0; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 16px; }}
.card {{ background: #fff; border-radius: 10px; padding: 20px; box-shadow: 0 1px 3px rgba(0,0,0,.08); }}
.card h3 {{ margin-top: 0; }}
details {{ background: #fff; border-radius: 8px; padding: 14px 18px; margin: 10px 0; }}
summary {{ font-weight: 600; cursor: pointer; }}
.cta {{ display: inline-block; background: #fff; color: var(--accent); font-weight: 700; padding: 14px 28px; border-radius: 8px; text-decoration: none; border: 2px solid var(--accent); }}
.final {{ text-align: center; }}
.final .cta {{ background: var(--accent); color: #fff; }}
.price {{ font-size: 1.6rem; font-weight: 700; }}
footer {{ text-align: center; color: var(--muted); font-size: .85rem; padding: 32px 24px; }}
</style>
</head>
<body>
<header>
<h1>{e(d["headline"])}</h1>
{f"<p>{e(d['subheadline'])}</p>" if d["subheadline"] else ""}
{cta}
</header>
<main>
{"".join(sections)}
</main>
<footer>{e(d["title"])}</footer>
</body>
</html>
"""


class _Inspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: dict[str, int] = {}
        self.external_refs: list[str] = []
        self.scripts = 0
        self.inline_handlers: list[str] = []
        self.meta_names: set[str] = set()
        self.links: list[str] = []
        self.text: list[str] = []
        self.has_viewport = False

    def handle_starttag(self, tag, attrs):
        self.tags[tag] = self.tags.get(tag, 0) + 1
        a = dict(attrs)
        if tag == "script":
            self.scripts += 1
        for name in a:
            if name.lower().startswith("on"):
                self.inline_handlers.append(f"{tag}.{name}")
        if tag == "meta" and a.get("name"):
            self.meta_names.add(a["name"].lower())
        for attr in ("src",):
            if a.get(attr):
                self.external_refs.append(a[attr])
        if tag == "link" and a.get("href"):
            self.external_refs.append(a["href"])
        if tag == "a" and a.get("href") is not None:
            self.links.append(a["href"])

    def handle_data(self, data):
        if data.strip():
            self.text.append(data.strip())


def validate_landing_html(content: bytes, *, cta_url_rejected: bool = False, cta_is_placeholder: bool = False) -> dict[str, Any]:
    qa = QAReport()
    try:
        html = content.decode("utf-8")
    except UnicodeDecodeError:
        qa.add("utf8", False, "Not valid UTF-8.")
        return qa.result()
    qa.add("doctype", html.lstrip().lower().startswith("<!doctype html>"), "Starts with <!DOCTYPE html>.")
    parser = _Inspector()
    parser.feed(html)
    qa.add("title_tag", parser.tags.get("title", 0) == 1, "Exactly one <title>.")
    qa.add("single_h1", parser.tags.get("h1", 0) == 1, f"{parser.tags.get('h1', 0)} <h1> (expected 1).")
    qa.add("meta_description", "description" in parser.meta_names, "Meta description present.")
    qa.add("viewport_meta", "viewport" in parser.meta_names, "Mobile viewport meta present.")
    qa.add("no_scripts", parser.scripts == 0 and not parser.inline_handlers, "No JavaScript or inline event handlers.")
    qa.add("no_external_resources", not parser.external_refs, "No external images, scripts or stylesheets." if not parser.external_refs else f"Found: {parser.external_refs[:3]}")
    bad_links = [h for h in parser.links if not _SAFE_URL.match(h)]
    qa.add("safe_links", not bad_links, "All links are https:// or in-page anchors." if not bad_links else f"Unsafe: {bad_links[:3]}")
    qa.add("has_cta", 'class="cta"' in html and bool(parser.links), "Call-to-action link present.")
    text = " ".join(parser.text)
    claims = find_unverifiable_claims(text)
    qa.add("no_unverifiable_claims", not claims, "No invented ratings/sales claims." if not claims else f"Found: {', '.join(claims)}")
    placeholders = find_placeholders(text)
    qa.add("no_placeholders", not placeholders, "No placeholder text." if not placeholders else f"Found: {', '.join(placeholders)}")
    qa.add("size_reasonable", len(content) < 500_000, f"{len(content)} bytes.")
    qa.manual = ["Open the file in a desktop and a phone browser to check the layout."]
    if cta_url_rejected:
        qa.manual.append("The supplied CTA link was not https:// and was replaced with '#'; set the real checkout/sign-up link.")
    elif cta_is_placeholder:
        qa.manual.append("The CTA button points to '#'; add the real checkout/sign-up link before publishing.")
    return qa.result()


class HtmlLandingPageGenerator:
    key = "html_landing_page"
    label = "HTML Landing Page"
    description = (
        "Single self-contained HTML landing page (hero, benefits, features, FAQ, call to action) "
        "with inline CSS and no scripts. For product sales pages, SaaS waitlists, lead magnets and services."
    )

    def generate(self, context: dict[str, Any]) -> list[GeneratedFile]:
        data = normalise_landing_context(context)
        html = render_landing_html(data)
        return [
            GeneratedFile(
                variant="landing_page",
                title=data["title"],
                file_name=f"{slugify(data['title'])}_landing.html",
                mime_type=HTML_MIME,
                content_bytes=html.encode("utf-8"),
                metadata={
                    "headline": data["headline"],
                    "cta_url": data["cta_url"],
                    "cta_url_rejected": data["cta_url_rejected"],
                },
            )
        ]

    def validate(self, generated: GeneratedFile) -> dict[str, Any]:
        return validate_landing_html(
            generated.content_bytes,
            cta_url_rejected=bool(generated.metadata.get("cta_url_rejected")),
            cta_is_placeholder=generated.metadata.get("cta_url") == "#",
        )
