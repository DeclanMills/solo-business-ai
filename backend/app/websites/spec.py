"""Strict, sanitised site spec produced by the Website Agent.

The spec is DATA, never markup: every text field is reduced to plain text
(tags and control characters stripped) and is HTML-escaped again at render
time. Colours are validated hex values and fonts come from a fixed list, so
nothing the model writes can reach CSS or HTML unescaped.

Honesty rules enforced here (in addition to the prompt):
* No testimonials/reviews/ratings/social-proof sections exist in the schema.
* Text that looks like invented social proof ("1,000+ happy customers",
  "4.9/5", "as seen on") is rejected.
* Contact details are NOT part of the spec: the contact page only shows the
  real reply-to address from configuration.
* Legal pages are always rendered with a "template - under owner review" notice.
"""

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

FONT_PAIRINGS: dict[str, tuple[str, str]] = {
    # name: (heading stack, body stack) -- local/system fonts only, no CDN.
    "modern_sans": (
        'ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif',
        'ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif',
    ),
    "classic_serif": (
        'Georgia,"Times New Roman",ui-serif,serif',
        'ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif',
    ),
    "editorial": ('Georgia,"Times New Roman",ui-serif,serif', 'Georgia,"Times New Roman",ui-serif,serif'),
    "friendly_rounded": (
        'ui-rounded,"SF Pro Rounded","Nunito","Segoe UI",system-ui,sans-serif',
        'ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif',
    ),
    "technical": (
        'ui-monospace,"SFMono-Regular",Menlo,Consolas,monospace',
        'ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif',
    ),
}

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
_TAGS = re.compile(r"<[^>]{0,500}>")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
_FAKE_PROOF = re.compile(
    r"testimonial|\u2605|\u2b50|as seen (?:on|in)\b|trusted by\s+\d"
    r"|\b\d[\d,.]*\s*\+?\s*(?:happy |satisfied |loyal )?(?:customers|clients|buyers|users|downloads|sales|reviews|orders)\b"
    r"|\b\d(?:\.\d)?\s*(?:/|out of)\s*5\b",
    re.IGNORECASE,
)


class WebsiteSpecError(ValueError):
    pass


def clean_text(value: Any, max_len: int, *, multiline: bool = False) -> str:
    text = "" if value is None else str(value)
    text = _TAGS.sub("", text)
    text = _CONTROL.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    if multiline:
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    else:
        text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


class _Clean(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Brand(_Clean):
    display_name: str = Field(min_length=1, max_length=80)
    tagline: str = Field(default="", max_length=160)
    logo_text: str = Field(default="", max_length=40)
    logo_mark: str = Field(default="", max_length=2)
    primary_color: str
    accent_color: str
    theme: Literal["light", "dark"] = "light"
    font_pairing: Literal["modern_sans", "classic_serif", "editorial", "friendly_rounded", "technical"] = (
        "modern_sans"
    )
    tone: str = Field(default="", max_length=60)

    @field_validator("display_name", "tagline", "logo_text", "logo_mark", "tone", mode="before")
    @classmethod
    def _plain(cls, v: Any, info) -> str:
        limits = {"display_name": 80, "tagline": 160, "logo_text": 40, "logo_mark": 2, "tone": 60}
        return clean_text(v, limits[info.field_name])

    @field_validator("primary_color", "accent_color")
    @classmethod
    def _hex(cls, v: str) -> str:
        if not isinstance(v, str) or not _HEX.match(v.strip()):
            raise ValueError("colours must be #RRGGBB hex values")
        return v.strip().lower()


class Section(_Clean):
    heading: str = Field(min_length=1, max_length=120)
    body: str = Field(default="", max_length=1500)
    bullets: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("heading", mode="before")
    @classmethod
    def _h(cls, v: Any) -> str:
        return clean_text(v, 120)

    @field_validator("body", mode="before")
    @classmethod
    def _b(cls, v: Any) -> str:
        return clean_text(v, 1500, multiline=True)

    @field_validator("bullets", mode="before")
    @classmethod
    def _bl(cls, v: Any) -> list[str]:
        items = v if isinstance(v, list) else []
        return [t for t in (clean_text(x, 200) for x in items[:8]) if t]


class Home(_Clean):
    hero_headline: str = Field(min_length=1, max_length=120)
    hero_subheadline: str = Field(default="", max_length=300)
    cta_text: str = Field(default="See the products", max_length=40)
    sections: list[Section] = Field(default_factory=list, max_length=6)

    @field_validator("hero_headline", "hero_subheadline", "cta_text", mode="before")
    @classmethod
    def _plain(cls, v: Any, info) -> str:
        return clean_text(v, {"hero_headline": 120, "hero_subheadline": 300, "cta_text": 40}[info.field_name])


class TextPage(_Clean):
    heading: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=8000)

    @field_validator("heading", mode="before")
    @classmethod
    def _h(cls, v: Any) -> str:
        return clean_text(v, 120)

    @field_validator("body", mode="before")
    @classmethod
    def _b(cls, v: Any) -> str:
        return clean_text(v, 8000, multiline=True)


class Legal(_Clean):
    refunds: TextPage
    terms: TextPage
    privacy: TextPage


class Seo(_Clean):
    meta_description: str = Field(default="", max_length=160)
    keywords: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("meta_description", mode="before")
    @classmethod
    def _md(cls, v: Any) -> str:
        return clean_text(v, 160)

    @field_validator("keywords", mode="before")
    @classmethod
    def _kw(cls, v: Any) -> list[str]:
        items = v if isinstance(v, list) else []
        return [t for t in (clean_text(x, 40) for x in items[:20]) if t]


class WebsiteSpec(_Clean):
    brand: Brand
    home: Home
    about: TextPage
    contact_intro: str = Field(default="", max_length=600)
    legal: Legal
    seo: Seo = Field(default_factory=Seo)

    @field_validator("contact_intro", mode="before")
    @classmethod
    def _ci(cls, v: Any) -> str:
        return clean_text(v, 600, multiline=True)

    @model_validator(mode="after")
    def _no_invented_social_proof(self) -> "WebsiteSpec":
        def walk(obj: Any) -> list[str]:
            if isinstance(obj, str):
                return [obj]
            if isinstance(obj, dict):
                return [s for v in obj.values() for s in walk(v)]
            if isinstance(obj, list):
                return [s for v in obj for s in walk(v)]
            return []

        for text in walk(self.model_dump(exclude={"legal"})):
            match = _FAKE_PROOF.search(text)
            if match:
                raise ValueError(
                    f"invented social proof is not allowed (found '{match.group(0)}'); "
                    "use only real business data"
                )
        return self


def validate_spec(raw: Any) -> WebsiteSpec:
    if not isinstance(raw, dict):
        raise WebsiteSpecError("website_spec must be a JSON object")
    try:
        return WebsiteSpec.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ()))
        raise WebsiteSpecError(f"Invalid website spec at '{loc}': {first.get('msg')}"[:500]) from None
