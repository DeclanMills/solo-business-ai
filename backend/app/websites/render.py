"""Server-rendered business website theme (one theme, styled by brand tokens).

No JavaScript and no third-party assets. Every value from the spec, listings or
URL is HTML-escaped; colours are validated hex and fonts come from a fixed map,
so the only dynamic CSS is known-safe tokens.

``prefix`` is the path prefix links use for the current request: ``""`` on a
custom domain (paths are rewritten by the host middleware) and
``/s/<business-slug>`` on the shared domain. ``canonical`` is the business's
canonical base URL (used for <link rel=canonical>, sitemap and robots).
"""

from datetime import datetime
from html import escape
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from app.db.models import Deliverable, StorefrontListing
from app.websites.spec import FONT_PAIRINGS

LEGAL_PAGES = {"refunds": "Refund policy", "terms": "Terms of sale", "privacy": "Privacy policy"}
_SYMBOLS = {"GBP": "£", "USD": "$", "EUR": "€"}


def money(listing: StorefrontListing) -> str:
    sym = _SYMBOLS.get(listing.currency)
    return f"{sym}{listing.price}" if sym else f"{listing.price} {listing.currency}"


def _rgb(hex_colour: str) -> tuple[int, int, int]:
    h = hex_colour.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _luminance(hex_colour: str) -> float:
    def ch(c: int) -> float:
        v = c / 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = _rgb(hex_colour)
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def on_colour(hex_colour: str) -> str:
    """Readable text colour (#ffffff or #111111) on top of ``hex_colour``."""
    lum = _luminance(hex_colour)
    white = 1.05 / (lum + 0.05)
    black = (lum + 0.05) / 0.0611  # luminance of #111111 ~= 0.0056
    return "#ffffff" if white >= black else "#111111"


def theme_css(spec: dict[str, Any]) -> str:
    brand = spec["brand"]
    primary, accent = brand["primary_color"], brand["accent_color"]
    heading_font, body_font = FONT_PAIRINGS.get(brand.get("font_pairing"), FONT_PAIRINGS["modern_sans"])
    dark = brand.get("theme") == "dark"
    bg, fg, card, line, muted = (
        ("#0f1115", "#eceef2", "#171a21", "#262b36", "#a3a9b6") if dark
        else ("#fbfaf7", "#17181a", "#ffffff", "#e7e4dd", "#62656c")
    )
    link = accent if dark else primary
    return f"""
*{{box-sizing:border-box}}html{{-webkit-text-size-adjust:100%}}
body{{margin:0;font-family:{body_font};background:{bg};color:{fg};line-height:1.6}}
h1,h2,h3,.logo{{font-family:{heading_font};line-height:1.2}}
a{{color:{link}}}
.wrap{{max-width:1080px;margin:0 auto;padding:0 20px}}
header.site{{border-bottom:1px solid {line};background:{card}}}
header.site .wrap{{display:flex;align-items:center;justify-content:space-between;gap:16px;padding-top:14px;padding-bottom:14px;flex-wrap:wrap}}
.logo{{display:flex;align-items:center;gap:10px;font-weight:700;font-size:1.15rem;color:{fg};text-decoration:none}}
.mark{{display:inline-grid;place-items:center;width:34px;height:34px;border-radius:9px;background:{primary};color:{on_colour(primary)};font-size:1rem}}
nav a{{color:{fg};text-decoration:none;margin-left:18px;font-size:.95rem}}nav a:hover{{color:{primary}}}
.hero{{padding:72px 0 56px}}.hero h1{{font-size:clamp(2rem,4.5vw,3.2rem);margin:0 0 14px;max-width:820px}}
.hero p{{font-size:1.15rem;color:{muted};max-width:680px;margin:0 0 26px}}
.btn,button{{display:inline-block;background:{primary};color:{on_colour(primary)};border:0;border-radius:10px;padding:13px 24px;font-size:1rem;font-weight:600;cursor:pointer;text-decoration:none;font-family:inherit}}
.btn.alt{{background:{accent};color:{on_colour(accent)}}}
section.block{{padding:36px 0;border-top:1px solid {line}}}section.block h2{{margin:0 0 10px}}
.body{{white-space:pre-line}}.muted{{color:{muted};font-size:.9rem}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:22px;margin:22px 0}}
.card{{background:{card};border:1px solid {line};border-radius:14px;padding:22px;text-decoration:none;color:{fg};display:block}}
a.card:hover{{border-color:{primary}}}.card h3{{margin:0 0 6px;font-size:1.1rem}}
.card img{{width:100%;border-radius:10px;margin-bottom:12px;background:{line}}}
.price{{font-weight:700;font-size:1.15rem;color:{fg}}}.pd .price{{font-size:1.8rem;margin:16px 0}}
.pd{{display:grid;grid-template-columns:1.1fr 1fr;gap:36px;align-items:start;padding:40px 0}}
@media(max-width:820px){{.pd{{grid-template-columns:1fr}}nav a{{margin:0 14px 0 0}}}}
.pd img{{width:100%;border-radius:12px;border:1px solid {line}}}
.note{{border:1px solid {accent};border-left-width:5px;border-radius:10px;padding:12px 14px;margin:18px 0;background:{card}}}
.page{{padding:44px 0;max-width:760px}}
.files a{{display:flex;justify-content:space-between;padding:14px 16px;border:1px solid {line};border-radius:10px;margin:10px 0;color:{fg};text-decoration:none;background:{card}}}
footer.site{{border-top:1px solid {line};margin-top:56px;padding:28px 0;color:{muted};font-size:.9rem}}
footer.site a{{color:{muted};margin-right:16px}}
"""


def _nav(spec: dict[str, Any], prefix: str) -> str:
    brand = spec["brand"]
    mark = brand.get("logo_mark") or brand["display_name"][:1]
    p = escape(prefix)
    return (
        "<header class=\"site\"><div class=\"wrap\">"
        f"<a class=\"logo\" href=\"{p}/\"><span class=\"mark\" aria-hidden=\"true\">{escape(mark)}</span>"
        f"<span>{escape(brand.get('logo_text') or brand['display_name'])}</span></a>"
        f"<nav aria-label=\"Main\"><a href=\"{p}/products\">Products</a><a href=\"{p}/about\">About</a>"
        f"<a href=\"{p}/contact\">Contact</a></nav></div></header>"
    )


def _footer(spec: dict[str, Any], prefix: str) -> str:
    p = escape(prefix)
    links = "".join(f"<a href=\"{p}/legal/{k}\">{escape(v)}</a>" for k, v in LEGAL_PAGES.items())
    year = datetime.now().year
    return (
        f"<footer class=\"site\"><div class=\"wrap\">{links}"
        f"<p>&copy; {year} {escape(spec['brand']['display_name'])}. Payments by Stripe.</p></div></footer>"
    )


def layout(spec: dict[str, Any], *, prefix: str, title: str, body: str, canonical: str | None = None,
           description: str | None = None, noindex: bool = False) -> str:
    brand = spec["brand"]
    full_title = title if title == brand["display_name"] else f"{title} | {brand['display_name']}"
    desc = description if description is not None else (spec.get("seo") or {}).get("meta_description", "")
    head = [
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        f"<title>{escape(full_title)}</title>",
        f"<meta name=\"description\" content=\"{escape(desc or '')}\">",
        f"<meta name=\"theme-color\" content=\"{brand['primary_color']}\">",
        f"<meta property=\"og:title\" content=\"{escape(full_title)}\">",
        f"<meta property=\"og:site_name\" content=\"{escape(brand['display_name'])}\">",
    ]
    if canonical:
        head.append(f"<link rel=\"canonical\" href=\"{escape(canonical)}\">")
    if noindex:
        head.append("<meta name=\"robots\" content=\"noindex\">")
    head.append(f"<style>{theme_css(spec)}</style></head><body>")
    return (
        "".join(head) + _nav(spec, prefix) + f"<main id=\"main\">{body}</main>"
        + _footer(spec, prefix) + "</body></html>"
    )


def _listing_card(listing: StorefrontListing, prefix: str) -> str:
    p = escape(prefix)
    img = (
        f"<img src=\"{p}/p/{escape(listing.slug)}/image\" alt=\"\" loading=\"lazy\">"
        if listing.image_deliverable_id else ""
    )
    return (
        f"<a class=\"card\" href=\"{p}/p/{escape(listing.slug)}\">{img}<h3>{escape(listing.title)}</h3>"
        + (f"<p class=\"muted\">{escape(listing.headline)}</p>" if listing.headline else "")
        + f"<div class=\"price\">{escape(money(listing))}</div></a>"
    )


def home_page(spec: dict[str, Any], listings: list[StorefrontListing], *, prefix: str, canonical: str,
              noindex: bool = False) -> str:
    home = spec["home"]
    p = escape(prefix)
    sections = ""
    for sec in home.get("sections") or []:
        bullets = "".join(f"<li>{escape(b)}</li>" for b in sec.get("bullets") or [])
        sections += (
            f"<section class=\"block\"><div class=\"wrap\"><h2>{escape(sec['heading'])}</h2>"
            f"<div class=\"body\">{escape(sec.get('body') or '')}</div>"
            + (f"<ul>{bullets}</ul>" if bullets else "") + "</div></section>"
        )
    featured = "".join(_listing_card(li, prefix) for li in listings[:6])
    products = (
        f"<section class=\"block\"><div class=\"wrap\"><h2>Products</h2><div class=\"grid\">{featured}</div>"
        f"<a href=\"{p}/products\">All products &rarr;</a></div></section>"
        if featured else
        "<section class=\"block\"><div class=\"wrap\"><p class=\"muted\">New products are on the way.</p></div></section>"
    )
    body = (
        f"<section class=\"hero\"><div class=\"wrap\"><h1>{escape(home['hero_headline'])}</h1>"
        + (f"<p>{escape(home['hero_subheadline'])}</p>" if home.get("hero_subheadline") else "")
        + f"<a class=\"btn\" href=\"{p}/products\">{escape(home.get('cta_text') or 'See the products')}</a>"
        "</div></section>" + products + sections
    )
    return layout(spec, prefix=prefix, title=spec["brand"]["display_name"], body=body,
                  canonical=f"{canonical}/", noindex=noindex)


def catalogue_page(spec: dict[str, Any], listings: list[StorefrontListing], *, prefix: str, canonical: str,
                   noindex: bool = False) -> str:
    cards = "".join(_listing_card(li, prefix) for li in listings)
    body = (
        "<div class=\"wrap\"><div class=\"page\" style=\"max-width:none\"><h1>Products</h1>"
        + (f"<div class=\"grid\">{cards}</div>" if cards else "<p class=\"muted\">No products are for sale right now.</p>")
        + "</div></div>"
    )
    return layout(spec, prefix=prefix, title="Products", body=body, canonical=f"{canonical}/products",
                  noindex=noindex)


def product_page(spec: dict[str, Any], listing: StorefrontListing, *, prefix: str, canonical: str,
                 can_buy: bool, noindex: bool = False) -> str:
    p = escape(prefix)
    s = escape(listing.slug)
    bullets = "".join(f"<li>{escape(b)}</li>" for b in (listing.bullet_points or []))
    image = (
        f"<img src=\"{p}/p/{s}/image\" alt=\"{escape(listing.title)}\">" if listing.image_deliverable_id else ""
    )
    buy = (
        f"<form method=\"post\" action=\"{p}/p/{s}/checkout\"><button type=\"submit\">Buy now</button></form>"
        "<p class=\"muted\">Secure payment by Stripe. Your files are emailed straight after payment.</p>"
        if can_buy else "<p class=\"note\">This product is not available to buy right now.</p>"
    )
    body = (
        f"<div class=\"wrap\"><div class=\"pd\"><div>{image}</div><div><h1>{escape(listing.title)}</h1>"
        + (f"<p class=\"muted\">{escape(listing.headline)}</p>" if listing.headline else "")
        + f"<div class=\"price\">{escape(money(listing))}</div>{buy}"
        + (f"<ul>{bullets}</ul>" if bullets else "")
        + f"<div class=\"body\">{escape(listing.description or '')}</div></div></div></div>"
    )
    return layout(spec, prefix=prefix, title=listing.title, body=body, canonical=f"{canonical}/p/{listing.slug}",
                  description=(listing.headline or listing.description or "")[:160], noindex=noindex)


def text_page(spec: dict[str, Any], *, prefix: str, canonical_url: str, heading: str, body_text: str,
              notice: str | None = None, extra_html: str = "", noindex: bool = False) -> str:
    body = (
        f"<div class=\"wrap\"><div class=\"page\"><h1>{escape(heading)}</h1>"
        + (f"<p class=\"note\">{escape(notice)}</p>" if notice else "")
        + f"<div class=\"body\">{escape(body_text)}</div>{extra_html}</div></div>"
    )
    return layout(spec, prefix=prefix, title=heading, body=body, canonical=canonical_url, noindex=noindex)


def about_page(spec: dict[str, Any], *, prefix: str, canonical: str, noindex: bool = False) -> str:
    return text_page(spec, prefix=prefix, canonical_url=f"{canonical}/about", heading=spec["about"]["heading"],
                     body_text=spec["about"]["body"], noindex=noindex)


def contact_page(spec: dict[str, Any], *, prefix: str, canonical: str, reply_to: str | None,
                 noindex: bool = False) -> str:
    contact = (
        f"<p><a class=\"btn\" href=\"mailto:{escape(reply_to)}\">{escape(reply_to)}</a></p>"
        if reply_to else
        "<p class=\"muted\">For order questions, reply to the receipt email you received after purchase.</p>"
    )
    return text_page(spec, prefix=prefix, canonical_url=f"{canonical}/contact", heading="Contact",
                     body_text=spec.get("contact_intro") or "", extra_html=contact, noindex=noindex)


LEGAL_NOTICE = (
    "Template: drafted automatically and awaiting the owner's review. It is not legal advice; "
    "your statutory rights are not affected."
)


def legal_page(spec: dict[str, Any], kind: str, *, prefix: str, canonical: str, noindex: bool = False) -> str:
    page = spec["legal"][kind]
    return text_page(spec, prefix=prefix, canonical_url=f"{canonical}/legal/{kind}", heading=page["heading"],
                     body_text=page["body"], notice=LEGAL_NOTICE, noindex=noindex)


def thanks_page(spec: dict[str, Any], listing: StorefrontListing, *, prefix: str) -> str:
    extra = f"<p><a class=\"btn\" href=\"{escape(prefix)}/p/{escape(listing.slug)}\">Back to the product</a></p>"
    return text_page(
        spec, prefix=prefix, canonical_url=None, heading="Thank you!",
        body_text=(f"Your payment for {listing.title} is being confirmed. A download link is on its way to the "
                   "email address you used at checkout; it usually arrives within a minute. Please check your "
                   "spam folder too."),
        extra_html=extra, noindex=True,
    )


def download_page(spec: dict[str, Any], *, prefix: str, token: str, listing: StorefrontListing,
                  files: list[Deliverable], remaining: int, expires_at: datetime) -> str:
    p = escape(prefix)
    links = "".join(
        f"<a href=\"{p}/d/{escape(token)}/{f.id}\"><span>{escape(f.title)}<br>"
        f"<span class=\"muted\">{escape(f.file_name)}</span></span>"
        f"<span class=\"muted\">{max(1, f.file_size_bytes // 1024)} KB &darr;</span></a>"
        for f in files
    )
    extra = (
        f"<div class=\"files\">{links}</div><p class=\"muted\">{remaining} download(s) left &middot; link expires "
        f"{expires_at.strftime('%d %b %Y %H:%M UTC')}</p>"
    )
    return text_page(spec, prefix=prefix, canonical_url=None, heading="Your files", body_text=listing.title,
                     extra_html=extra, noindex=True)


def message_page(spec: dict[str, Any], *, prefix: str, title: str, message: str) -> str:
    return text_page(spec, prefix=prefix, canonical_url=None, heading=title, body_text=message, noindex=True)


def unavailable_page(name: str) -> str:
    """Neutral page for a paused/archived business (no brand theme, no checkout)."""
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{escape(name)} - not available</title><meta name=\"robots\" content=\"noindex\">"
        "<style>body{margin:0;font-family:system-ui,sans-serif;background:#f6f5f1;color:#17181a;display:grid;"
        "place-items:center;min-height:100vh}div{max-width:520px;padding:32px;text-align:center}</style></head>"
        f"<body><div><h1>{escape(name)}</h1><p>This shop is not available right now. Please check back later.</p>"
        "</div></body></html>"
    )


def sitemap_xml(canonical: str, listings: list[StorefrontListing]) -> str:
    paths = ["/", "/products", "/about", "/contact"] + [f"/legal/{k}" for k in LEGAL_PAGES]
    paths += [f"/p/{li.slug}" for li in listings]
    urls = "".join(f"<url><loc>{xml_escape(canonical + path)}</loc></url>" for path in paths)
    return (
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
        f"<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">{urls}</urlset>"
    )


def robots_txt(canonical: str, prefix: str) -> str:
    return (
        "User-agent: *\n"
        f"Disallow: {prefix}/d/\n"
        f"Disallow: {prefix}/p/*/thanks\n"
        f"Allow: {prefix or ''}/\n"
        f"Sitemap: {canonical}/sitemap.xml\n"
    )
