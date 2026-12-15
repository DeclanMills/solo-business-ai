"""Server-rendered public pages: product page, thank-you, download, and errors.

Plain HTML with inline CSS (no JavaScript, no third-party assets). Every value
is HTML-escaped.
"""

from datetime import datetime
from html import escape

from app.db.models import Deliverable, StorefrontListing

_CSS = """
*{box-sizing:border-box}body{margin:0;font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",
Roboto,Arial,sans-serif;background:#f6f5f1;color:#17181a;line-height:1.55}
.wrap{max-width:980px;margin:0 auto;padding:40px 20px}
.card{background:#fff;border:1px solid #e6e3dc;border-radius:16px;padding:32px;box-shadow:0 1px 2px rgba(0,0,0,.04)}
.grid{display:grid;grid-template-columns:1.1fr 1fr;gap:36px;align-items:start}
@media(max-width:820px){.grid{grid-template-columns:1fr}}
img.hero{width:100%;border-radius:12px;border:1px solid #e6e3dc;background:#eee}
h1{font-size:2rem;line-height:1.2;margin:0 0 8px}.sub{color:#555;font-size:1.08rem;margin:0 0 18px}
.price{font-size:1.9rem;font-weight:700;margin:18px 0}
button,.btn{display:inline-block;background:#17181a;color:#fff;border:0;border-radius:10px;padding:14px 26px;
font-size:1rem;font-weight:600;cursor:pointer;text-decoration:none}
button:hover,.btn:hover{background:#33353a}
ul.b{padding-left:20px;margin:16px 0}ul.b li{margin:6px 0}
.desc{white-space:pre-line;color:#2b2d31}.muted{color:#6b6e75;font-size:.88rem}
.files a{display:flex;justify-content:space-between;padding:14px 16px;border:1px solid #e6e3dc;border-radius:10px;
margin:10px 0;color:#17181a;text-decoration:none}.files a:hover{background:#faf9f6}
.note{background:#fff8e6;border:1px solid #f1dfae;border-radius:10px;padding:12px 14px;margin-top:18px}
"""


def _page(title: str, body: str) -> str:
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{escape(title)}</title><meta name=\"robots\" content=\"noindex\" />"
        f"<style>{_CSS}</style></head><body><div class=\"wrap\">{body}</div></body></html>"
    )


def _money(listing: StorefrontListing) -> str:
    symbols = {"GBP": "£", "USD": "$", "EUR": "€"}
    sym = symbols.get(listing.currency)
    return f"{sym}{listing.price}" if sym else f"{listing.price} {listing.currency}"


def listing_page(listing: StorefrontListing, *, can_buy: bool, notice: str | None = None) -> str:
    bullets = "".join(f"<li>{escape(b)}</li>" for b in (listing.bullet_points or []))
    image = (
        f"<img class=\"hero\" src=\"/store/{escape(listing.slug)}/image\" alt=\"{escape(listing.title)}\">"
        if listing.image_deliverable_id
        else ""
    )
    buy = (
        f"<form method=\"post\" action=\"/store/{escape(listing.slug)}/checkout\">"
        "<button type=\"submit\">Buy now</button></form>"
        "<p class=\"muted\">Secure payment by Stripe. Your files are emailed instantly after payment.</p>"
        if can_buy
        else "<p class=\"note\">This product is not available to buy right now.</p>"
    )
    note = f"<p class=\"note\">{escape(notice)}</p>" if notice else ""
    body = (
        "<div class=\"card\"><div class=\"grid\">"
        f"<div>{image}</div><div>"
        f"<h1>{escape(listing.title)}</h1>"
        + (f"<p class=\"sub\">{escape(listing.headline)}</p>" if listing.headline else "")
        + f"<div class=\"price\">{escape(_money(listing))}</div>{buy}{note}"
        + (f"<ul class=\"b\">{bullets}</ul>" if bullets else "")
        + f"<div class=\"desc\">{escape(listing.description or '')}</div>"
        "</div></div></div>"
    )
    return _page(listing.title, body)


def thanks_page(listing: StorefrontListing) -> str:
    body = (
        "<div class=\"card\"><h1>Thank you!</h1>"
        f"<p class=\"sub\">Your payment for <strong>{escape(listing.title)}</strong> is being confirmed.</p>"
        "<p>A download link is on its way to the email address you used at checkout. "
        "It usually arrives within a minute; please check your spam folder too.</p>"
        f"<p><a class=\"btn\" href=\"/store/{escape(listing.slug)}\">Back to the product</a></p></div>"
    )
    return _page("Thank you", body)


def download_page(token: str, listing: StorefrontListing, files: list[Deliverable],
                  remaining: int, expires_at: datetime) -> str:
    links = "".join(
        f"<a href=\"/d/{escape(token)}/{f.id}\"><span>{escape(f.title)}<br>"
        f"<span class=\"muted\">{escape(f.file_name)}</span></span>"
        f"<span class=\"muted\">{max(1, f.file_size_bytes // 1024)} KB &darr;</span></a>"
        for f in files
    )
    body = (
        f"<div class=\"card\"><h1>Your files</h1><p class=\"sub\">{escape(listing.title)}</p>"
        f"<div class=\"files\">{links}</div>"
        f"<p class=\"muted\">{remaining} download(s) left &middot; link expires "
        f"{expires_at.strftime('%d %b %Y %H:%M UTC')}</p></div>"
    )
    return _page("Your files", body)


MESSAGES = {
    "invalid": "This download link is not valid.",
    "expired": "This download link has expired. Reply to your receipt email for a new one.",
    "revoked": "This download link is no longer active.",
    "limit": "This download link has reached its download limit.",
}


def message_page(title: str, message: str) -> str:
    return _page(title, f"<div class=\"card\"><h1>{escape(title)}</h1><p>{escape(message)}</p></div>")
