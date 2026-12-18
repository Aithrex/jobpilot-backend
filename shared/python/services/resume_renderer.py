"""
Resume document renderer — PDF (fpdf2) and DOCX (python-docx).

One LayoutSpec is the source of truth for page size, type scale, gaps,
section order, and headings. Both renderers consume it. The layout solver
always terminates in an explicit PageResolution — never silent clipping.
"""
from __future__ import annotations

import copy
import io
import logging
import os
import dataclasses
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Tuple

logger = logging.getLogger(__name__)


def _two_page_enabled() -> bool:
    """Legacy env flag. The solver may still emit two pages when content
    cannot fit one page without clipping — clipping is never allowed.
    This flag only changes the *allocator* budget (see bullet_allocator)."""
    default = "true" if os.environ.get("ENVIRONMENT", "development") == "development" else "false"
    return os.environ.get("ALLOW_TWO_PAGE", default).strip().lower() in ("1", "true", "yes", "on")


ALLOW_TWO_PAGE = _two_page_enabled()

Outcome = Literal[
    "fit_one",
    "fit_two",
    "trimmed_to_one",
    "trimmed_to_two",
    "needs_shortening_choice",
]


# ---------------------------------------------------------------------------
# Layout spec — the single frozen definition of the page
# ---------------------------------------------------------------------------

PAGE_SIZES = {
    "letter": (215.9, 279.4),
    "a4": (210.0, 297.0),
}


_IN = 25.4  # mm per inch


@dataclass(frozen=True)
class LayoutSpec:
    """Every literal both renderers (and the preview) must share."""

    page: str = "letter"  # "letter" | "a4"

    # Dense-end values transcribed from the reference (0.42 / 0.30 / 0.24 in).
    # Sparse pages interpolate toward the wide end; sides never go below dense.
    side_margin_dense_in: float = 0.42
    side_margin_sparse_in: float = 0.70
    top_margin_dense_in: float = 0.30
    top_margin_sparse_in: float = 0.45
    bottom_margin_dense_in: float = 0.24
    bottom_margin_sparse_in: float = 0.40

    # PDF embeds Charis SIL. DOCX names Georgia: Charis is not installed on
    # most machines, and Word's silent substitute is worse than a deliberate
    # near-match (Georgia, similar x-height). Intentional, not drift.
    pdf_font_family: str = "CharisSIL"
    pdf_font_fallback_family: str = "Tinos"
    docx_font_family: str = "Georgia"

    name_pt: float = 19.0
    section_pt: float = 11.5
    entry_pt: float = 10.2
    contact_pt: float = 9.4
    body_pt: float = 9.4
    min_heading_body_gap_pt: float = 1.5
    # 3.77 mm at 9.4 pt → 1.137 ratio. Other tiers scale from this.
    body_lh_mm_at_ref: float = 3.77
    text_align: str = "L"  # never "J" — short resume lines river when justified
    # Name, section headings and their rules. Black by default; see
    # services.resume_format.ACCENTS for the user-selectable accent.
    accent_rgb: Tuple[int, int, int] = (0, 0, 0)
    # Smallest body size the one-page cascade may use. 9.0 = today's ladder;
    # the "comfortable" density raises it so lines are trimmed, not shrunk.
    min_body_pt: float = 9.0

    section_order: Tuple[str, ...] = (
        "summary", "experience", "projects", "skills", "education", "certifications",
    )
    headings: Tuple[Tuple[str, str], ...] = (
        ("summary", "SUMMARY"),
        ("experience", "EXPERIENCE"),
        ("projects", "PROJECTS"),
        ("skills", "TECHNICAL SKILLS"),
        ("education", "EDUCATION"),
        ("certifications", "CERTIFICATIONS"),
    )

    # Tight inside a section, wider between sections. Dense = reference.
    # Heading chrome prefers the reference look (max_post_header) but the
    # solver may compress post_header toward min when content would otherwise
    # spill a page. Freezing min==max caused median_tailored to page_mismatch
    # (solver predicted 1 page, render was 2) — see docs/ops/manual-steps.md.
    min_section_gap: float = 1.82   # before heading
    max_section_gap: float = 3.20
    min_entry_gap: float = 1.13
    max_entry_gap: float = 2.00
    min_post_header: float = 0.33   # after rule → first content (compressible)
    max_post_header: float = 0.80
    min_header_gap: float = 0.33    # company → role title
    max_header_gap: float = 0.50
    min_skill_gap: float = 0.0
    max_skill_gap: float = 0.0
    min_bullet_gap: float = 0.30
    max_bullet_gap: float = 0.45
    min_pre_bullet: float = 0.46
    max_pre_bullet: float = 0.60
    edu_entry_gap: float = 1.13
    name_contact_gap_mm: float = 1.20
    contact_line_gap_mm: float = 0.42
    contact_section_gap_mm: float = 1.82  # same as min_section_gap
    heading_rule_gap_mm: float = 1.10
    bullet_indent_mm: float = 3.48   # text indent from left margin
    bullet_text_gap_mm: float = 1.39  # marker → text
    bullet_glyph: str = "\u2022"
    bullet_glyph_fallback: str = "-"
    split_row_gap_mm: float = 2.0
    section_hr_width: float = 0.25
    heading_cell_h: float = 4.70     # 11.5 pt + Charis descender (SUMMARY Y)
    name_cell_h: float = 6.70        # 19.0 pt
    job_title_cell_h: float = 3.77
    entry_row_h: float = 4.50        # company / project / school first line
    max_skill_leading: float = 3.77
    docx_max_skill_spacing: float = 1.137
    # Fallback if Charis cannot be measured. Re-derived at 10pt / 0.42in sides.
    docx_chars_per_line_at_10pt: float = 110.0

    target_fill: float = 0.95
    max_fill: float = 0.97
    min_second_page_fill: float = 0.55
    sparse_fill_floor: float = 0.62
    fill_ramp_lo: float = 0.55
    fill_ramp_hi: float = 0.68
    max_leading_mm: float = 6.0
    stretch_cap: float = 1.40

    def heading(self, key: str) -> str:
        return dict(self.headings).get(key, key.upper())

    @property
    def page_width_mm(self) -> float:
        return PAGE_SIZES[self.page][0]

    @property
    def page_height_mm(self) -> float:
        return PAGE_SIZES[self.page][1]

    @property
    def margin_lr_mm(self) -> float:
        return self.side_margin_dense_in * _IN

    @property
    def margin_lr_wide_mm(self) -> float:
        return self.side_margin_sparse_in * _IN

    @property
    def margin_top_mm(self) -> float:
        return self.top_margin_dense_in * _IN

    @property
    def margin_bottom_mm(self) -> float:
        return self.bottom_margin_dense_in * _IN

    @property
    def margin_top_sparse_mm(self) -> float:
        return self.top_margin_sparse_in * _IN

    @property
    def margin_bottom_sparse_mm(self) -> float:
        return self.bottom_margin_sparse_in * _IN

    # Compat aliases used as stretch bases.
    @property
    def bullet_gap(self) -> float:
        return self.min_bullet_gap

    @property
    def pre_bullet_gap(self) -> float:
        return self.min_pre_bullet

    def usable_height(self, top: Optional[float] = None, bottom: Optional[float] = None) -> float:
        t = self.margin_top_mm if top is None else top
        b = self.margin_bottom_mm if bottom is None else bottom
        return self.page_height_mm - t - b

    def usable_width(self, margin_lr: float) -> float:
        return self.page_width_mm - 2 * margin_lr

    def to_public_dict(self) -> Dict[str, Any]:
        """JSON the frontend preview consumes — headings, order, type scale."""
        return {
            "page": self.page,
            "page_width_mm": self.page_width_mm,
            "page_height_mm": self.page_height_mm,
            "margin_top_mm": self.margin_top_mm,
            "margin_bottom_mm": self.margin_bottom_mm,
            "margin_lr_mm": self.margin_lr_mm,
            "name_pt": self.name_pt,
            "section_pt": self.section_pt,
            "entry_pt": self.entry_pt,
            "contact_pt": self.contact_pt,
            "body_pt": self.body_pt,
            "text_align": self.text_align,
            "pdf_font_family": self.pdf_font_family,
            "docx_font_family": self.docx_font_family,
            "section_order": list(self.section_order),
            "headings": {k: v for k, v in self.headings},
        }


DEFAULT_SPEC = LayoutSpec()


@dataclass(frozen=True)
class FontTier:
    body_pt: float
    lh: float
    lh_s: float


@dataclass(frozen=True)
class GapPlan:
    section_gap: float
    entry_gap: float
    post_header: float
    header_gap: float
    skill_gap: float
    margin_lr: float
    margin_top: float = 7.62    # 0.30in dense default
    margin_bottom: float = 6.10  # 0.24in dense default
    pre_bullet: float = 0.46
    bullet_gap: float = 0.30


@dataclass(frozen=True)
class DroppedItem:
    kind: str          # "project_bullet" | "project" | "experience_bullet" | "experience"
    index: int
    preview: str

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "index": self.index, "preview": self.preview}


@dataclass
class PageResolution:
    tier: FontTier
    gaps: GapPlan
    stretch: float
    pages: int
    predicted_height_mm: float
    fill_ratio: float
    dropped: List[DroppedItem] = field(default_factory=list)
    outcome: Outcome = "fit_one"
    # Layout warnings (sparse final page, stranded heading avoided, etc.).
    # Advisory only — never reduce JD requirement coverage.
    layout_warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pages": self.pages,
            "outcome": self.outcome,
            "fill_ratio": round(self.fill_ratio, 4),
            "dropped": [d.to_dict() for d in self.dropped],
            "body_pt": self.tier.body_pt,
            "predicted_height_mm": round(self.predicted_height_mm, 2),
            "layout_warnings": list(self.layout_warnings),
        }


class UnrenderableTextError(ValueError):
    """Raised when the resume contains codepoints no loaded font can draw."""


def _body_lh(pt: float, scale: float = 1.0) -> float:
    """Line height at `pt`, scaled from the 9.4pt / 3.77mm reference."""
    ref = LayoutSpec.body_pt
    return pt * (LayoutSpec.body_lh_mm_at_ref / ref) * scale


def _body_tier(pt: float, lh_scale: float = 1.0) -> FontTier:
    lh = _body_lh(pt, lh_scale)
    return FontTier(pt, lh, lh)


# Density ladder (body only — headings stay on LayoutSpec).
# Max body is 10.0 so section_pt (11.5) stays ≥ 1.5pt above the body.
_UP_TIERS = (
    _body_tier(10.0),
    _body_tier(9.7),
)
_BASE_TIER = _body_tier(9.4)
_TIGHT_BASE = (
    _body_tier(9.4, 0.97),
    _body_tier(9.4, 0.93),
    _body_tier(9.4, 0.90),
)
_TIER_92 = _body_tier(9.2)
_TIER_90 = _body_tier(9.0)
_TWO_PAGE_FLOOR = _body_tier(9.4)

_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]"
)
_FLOOR_RECENT = 3
_FLOOR_OTHER = 2


class ResumeRenderer:
    """Generates PDF and DOCX from a structured (tailored) resume dict."""

    RENDER_VERSION = "2026-12-18.1"  # one-page type and spacing

    SKILLS_TITLES = (
        "Technical Skills",
        "Skills",
        "Core Skills",
        "Professional Skills",
        "Key Skills",
    )

    def __init__(self, spec: Optional[LayoutSpec] = None):
        self.spec = spec or DEFAULT_SPEC
        self._FONT_FAMILY = self.spec.pdf_font_family
        self._FALLBACK_SANS = "NotoSans"
        self._FALLBACK_CJK = "NotoSansSC"
        self._loaded_fonts: set = set()

    def for_preferences(self, prefs: Optional[Dict[str, Any]]) -> "ResumeRenderer":
        """This renderer, or a cached variant whose spec carries the user's
        format choices (density, accent). No preferences = self, unchanged."""
        from services.resume_format import layout_overrides
        # Variants are always derived from, and cached on, the base renderer,
        # so asking a variant for its own preferences returns itself.
        base = self.__dict__.get("_base") or self
        over = layout_overrides(prefs)
        if not over:
            return base
        key = tuple(sorted(over.items()))
        cache = base.__dict__.setdefault("_variants", {})
        variant = cache.get(key)
        if variant is None:
            variant = ResumeRenderer(spec=dataclasses.replace(base.spec, **over))
            variant._base = base
            cache[key] = variant
        return variant

    @staticmethod
    def _section_sequence(tailored: Optional[Dict[str, Any]]) -> Tuple[str, ...]:
        """Education first for students and recent graduates; see
        services.resume_format.education_first."""
        from services.resume_format import section_sequence
        return section_sequence(tailored)

    def for_resume(self, tailored: Optional[Dict[str, Any]]) -> "ResumeRenderer":
        from services.resume_format import preferences_of
        return self.for_preferences(preferences_of(tailored))

    # Compatibility aliases so augmenter / allocator / tests keep working.
    @property
    def _AVAIL_H(self) -> float:
        return self.spec.usable_height()

    @property
    def _MIN_SECTION_GAP(self) -> float:
        return self.spec.min_section_gap

    @property
    def _MAX_SECTION_GAP(self) -> float:
        return self.spec.max_section_gap

    @property
    def _MIN_ENTRY_GAP(self) -> float:
        return self.spec.min_entry_gap

    @property
    def _MAX_ENTRY_GAP(self) -> float:
        return self.spec.max_entry_gap

    @property
    def _MIN_POST_HEADER(self) -> float:
        return self.spec.min_post_header

    @property
    def _MAX_POST_HEADER(self) -> float:
        return self.spec.max_post_header

    @property
    def _MIN_HEADER_GAP(self) -> float:
        return self.spec.min_header_gap

    @property
    def _MAX_HEADER_GAP(self) -> float:
        return self.spec.max_header_gap

    @property
    def _MIN_SKILL_GAP(self) -> float:
        return self.spec.min_skill_gap

    @property
    def _MAX_SKILL_GAP(self) -> float:
        return self.spec.max_skill_gap

    @property
    def _MAX_SKILL_LEADING(self) -> float:
        return self.spec.max_skill_leading

    @property
    def _DOCX_MAX_SKILL_SPACING(self) -> float:
        return self.spec.docx_max_skill_spacing

    @property
    def _STRETCH_CAP(self) -> float:
        return self.spec.stretch_cap

    @property
    def _MAX_LEADING_MM(self) -> float:
        return self.spec.max_leading_mm

    @property
    def _SPARSE_FILL_FLOOR(self) -> float:
        return self.spec.sparse_fill_floor

    @property
    def _FILL_RAMP_LO(self) -> float:
        return self.spec.fill_ramp_lo

    @property
    def _FILL_RAMP_HI(self) -> float:
        return self.spec.fill_ramp_hi

    @classmethod
    def _skills_title(cls, tailored: Dict[str, Any]) -> str:
        title = str(tailored.get("skills_section_title") or "").strip()
        return title if title in cls.SKILLS_TITLES else "Technical Skills"

    _BAD_SKILL_CATEGORIES = frozenset({
        "", "unknown", "< unknown >", "<unknown>", "none", "n/a",
    })
    _ROLE_LABEL_SKILLS = frozenset({
        "backend", "frontend", "fullstack", "full-stack", "full stack",
        "back-end", "front-end", "full-stack development",
        "fullstack development", "full stack development",
        "backend development", "frontend development",
        "software engineering", "software development",
        "full-stack developer", "fullstack developer", "full stack developer",
    })

    @classmethod
    def _language_item_display(cls, term: str) -> Optional[str]:
        """Canonical language if `term` is a language, including 'Java 17'."""
        raw = re.sub(r"\s*\([^)]*\)\s*$", "", str(term or "")).strip()
        if not raw:
            return None
        versionless = re.sub(r"\s+v?\d+(?:\.\d+)*\s*$", "", raw, flags=re.I).strip()
        try:
            from utils.keyword_normalizer import is_programming_language, normalize_single
        except Exception:
            return None
        for cand in (raw, versionless):
            if cand and is_programming_language(cand):
                return normalize_single(versionless or raw) or (versionless or raw)
        return None

    @classmethod
    def _prepare_skill_rows(
        cls, skills: Dict[str, Any],
    ) -> List[Tuple[str, List[str]]]:
        """Drop broken headings / role labels; file versioned languages."""
        rows: List[Tuple[str, List[str]]] = []
        langs_extra: List[str] = []
        orphans: List[str] = []
        seen_lang = set()

        def _keep_lang(name: str) -> None:
            key = name.lower()
            if key in seen_lang:
                return
            seen_lang.add(key)
            langs_extra.append(name)

        for cat, items in (skills or {}).items():
            if not items:
                continue
            name = str(cat or "").strip()
            raw_items = items if isinstance(items, list) else [items]
            cleaned: List[str] = []
            is_lang_cat = "language" in name.lower()
            is_concept = "concept" in name.lower() or "methodolog" in name.lower()
            for raw in raw_items:
                item = str(raw).strip()
                if not item:
                    continue
                low = re.sub(r"\s+", " ", item.lower())
                if low in cls._ROLE_LABEL_SKILLS or low.strip("<> ") == "unknown":
                    continue
                lang = cls._language_item_display(item)
                has_version = bool(re.search(r"\s+v?\d+(?:\.\d+)*\s*$", item, flags=re.I))
                # Only relocate misfiled languages (Java 17 under Concepts).
                # Do not steal "Python" out of a custom heading — that
                # collapsed every category into Languages and zeroed height.
                if lang and not is_lang_cat and (is_concept or has_version):
                    _keep_lang(lang)
                    continue
                if lang and is_lang_cat:
                    item = lang
                cleaned.append(item)
            if not cleaned:
                continue
            if name.lower() in cls._BAD_SKILL_CATEGORIES or name.startswith("<"):
                orphans.extend(cleaned)
                continue
            rows.append((name, cleaned))

        if langs_extra:
            placed = False
            for i, (cat, items) in enumerate(rows):
                if "language" in cat.lower():
                    merged = list(items)
                    have = {s.lower() for s in merged}
                    for lang in langs_extra:
                        if lang.lower() not in have:
                            merged.append(lang)
                            have.add(lang.lower())
                    rows[i] = (cat, merged)
                    placed = True
                    break
            if not placed:
                rows.append(("Languages", list(langs_extra)))
        if orphans:
            if rows:
                last_cat, last_items = rows[-1]
                rows[-1] = (last_cat, list(last_items) + orphans)
            else:
                rows.append(("Skills", orphans))
        return [(c, v) for c, v in rows if v]

    @staticmethod
    def _contact_display(key: str, value: str) -> tuple:
        if not value:
            return ("", None)
        if key in ("linkedin", "github", "portfolio"):
            display = re.sub(r"^https?://", "", value).rstrip("/")
            href = value if value.startswith("http") else f"https://{value}"
            return (display, href)
        if key == "email":
            return (value, f"mailto:{value}")
        return (value, None)

    @staticmethod
    def _title_case_name(name: str) -> str:
        if not name:
            return name
        out = []
        for tok in name.split():
            if tok.isupper() or tok.islower():
                out.append(tok[:1].upper() + tok[1:].lower())
            else:
                out.append(tok)
        return " ".join(out)

    @staticmethod
    def _sanitize_text(text) -> str:
        """Normalize punctuation. Does NOT replace unrenderable glyphs with '?'."""
        if not text:
            return ""
        text = str(text)
        replacements = {
            "\u2022": "\xb7",
            "\u2013": " - ",
            "\u2014": " - ",
            "\u2015": " - ",
            "\u2212": "-",
            "\u2018": "'",
            "\u2019": "'",
            "\u201c": '"',
            "\u201d": '"',
            "\u2026": "...",
            "\u00a0": " ",
            "\u200b": "",
        }
        for char, repl in replacements.items():
            text = text.replace(char, repl)
        return re.sub(r"  +", " ", text)

    @staticmethod
    def _employer_key(entry: Dict[str, Any]) -> str:
        from services.content_manifest import employer_key
        return employer_key(entry or {})

    @classmethod
    def _grouped_with_previous(cls, prev: Optional[Dict[str, Any]], curr: Dict[str, Any]) -> bool:
        if not prev or not curr:
            return False
        a, b = cls._employer_key(prev), cls._employer_key(curr)
        return bool(a) and a == b

    @staticmethod
    def _iter_additional_sections(tailored: Dict[str, Any]):
        contact_name = " ".join(str((tailored.get("contact") or {}).get("name") or "").split()).casefold()
        for sec in tailored.get("additional_sections") or []:
            if not isinstance(sec, dict):
                continue
            if str(sec.get("parse_status") or "") == "empty":
                continue
            heading = (
                str(sec.get("original_heading") or sec.get("heading")
                    or sec.get("semantic_type") or "ADDITIONAL")
            ).strip()
            entries = [e for e in (sec.get("entries") or []) if isinstance(e, dict)]
            raw = str(sec.get("raw_text") or "").strip()
            # Older manifests mistook the contact name for an unresolved
            # section. Suppress only the empty duplicate, preserving real content.
            if (contact_name and " ".join(heading.split()).casefold() == contact_name
                    and not entries and not raw):
                continue
            if not entries and not raw and str(sec.get("parse_status") or "") != "unresolved":
                continue
            yield sec, heading, entries, raw

    def _assert_renderable(self, text: str, context: str = "") -> None:
        """Fail loudly if a codepoint cannot be drawn by any loaded font."""
        if not text:
            return
        if _CJK_RE.search(text) and "cjk" not in self._loaded_fonts:
            sample = "".join(ch for ch in text if _CJK_RE.search(ch))[:8]
            raise UnrenderableTextError(
                f"Resume contains characters this renderer cannot draw "
                f"({context or 'text'}: {sample!r}). "
                "Add NotoSansSC-Regular.otf to services/fonts/."
            )
        # Core Times is latin-1 only. Charis/Tinos cover Latin/Greek/Cyrillic.
        if self._FONT_FAMILY == "Times":
            try:
                text.encode("latin-1")
            except UnicodeEncodeError:
                if "sans" not in self._loaded_fonts and "cjk" not in self._loaded_fonts:
                    raise UnrenderableTextError(
                        f"Resume contains characters the Times fallback cannot "
                        f"draw ({context or 'text'}). Install Charis SIL in services/fonts/."
                    )

    def _pick_face(self, text: str) -> str:
        if _CJK_RE.search(text) and "cjk" in self._loaded_fonts:
            return self._FALLBACK_CJK
        return self._FONT_FAMILY

    def _set_font(self, pdf, style: str, size: float, text: str = "") -> None:
        face = self._pick_face(text) if text else self._FONT_FAMILY
        try:
            pdf.set_font(face, style, size)
        except Exception:
            pdf.set_font(self._FONT_FAMILY, style, size)

    # ------------------------------------------------------------------
    # Fonts
    # ------------------------------------------------------------------

    def _register_fonts(self, pdf, *, need_cjk: bool = False) -> None:
        fonts_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
        self._loaded_fonts = set()
        s = self.spec
        charis_ok = False
        try:
            pdf.add_font(s.pdf_font_family, "", os.path.join(fonts_dir, "CharisSIL-Regular.ttf"))
            pdf.add_font(s.pdf_font_family, "B", os.path.join(fonts_dir, "CharisSIL-Bold.ttf"))
            pdf.add_font(s.pdf_font_family, "I", os.path.join(fonts_dir, "CharisSIL-Italic.ttf"))
            pdf.add_font(s.pdf_font_family, "BI", os.path.join(fonts_dir, "CharisSIL-BoldItalic.ttf"))
            self._FONT_FAMILY = s.pdf_font_family
            self._loaded_fonts.add("charis")
            charis_ok = True
        except Exception as e:
            logger.warning("resume_render Charis SIL missing — %s", e)

        if not charis_ok:
            try:
                pdf.add_font(s.pdf_font_fallback_family, "", os.path.join(fonts_dir, "Tinos-Regular.ttf"))
                pdf.add_font(s.pdf_font_fallback_family, "B", os.path.join(fonts_dir, "Tinos-Bold.ttf"))
                pdf.add_font(s.pdf_font_fallback_family, "I", os.path.join(fonts_dir, "Tinos-Italic.ttf"))
                pdf.add_font(s.pdf_font_fallback_family, "BI", os.path.join(fonts_dir, "Tinos-BoldItalic.ttf"))
                self._loaded_fonts.add("tinos")
                self._FONT_FAMILY = s.pdf_font_fallback_family
                logger.warning("resume_render fell back to Tinos")
            except Exception:
                self._FONT_FAMILY = "Times"
                logger.warning("resume_render Tinos missing — fell back to core Times")

        if not charis_ok:
            sans = os.path.join(fonts_dir, "NotoSans-Regular.ttf")
            if os.path.isfile(sans):
                try:
                    pdf.add_font(self._FALLBACK_SANS, "", sans)
                    pdf.add_font(self._FALLBACK_SANS, "B", sans)
                    pdf.add_font(self._FALLBACK_SANS, "I", sans)
                    pdf.add_font(self._FALLBACK_SANS, "BI", sans)
                    self._loaded_fonts.add("sans")
                except Exception as e:
                    logger.warning("resume_render NotoSans load failed: %s", e)

        if need_cjk:
            for name in ("NotoSansSC-Regular.otf", "NotoSansSC-Regular.ttf"):
                cjk = os.path.join(fonts_dir, name)
                if os.path.isfile(cjk):
                    try:
                        pdf.add_font(self._FALLBACK_CJK, "", cjk)
                        pdf.add_font(self._FALLBACK_CJK, "B", cjk)
                        pdf.add_font(self._FALLBACK_CJK, "I", cjk)
                        pdf.add_font(self._FALLBACK_CJK, "BI", cjk)
                        self._loaded_fonts.add("cjk")
                    except Exception as e:
                        logger.warning("resume_render NotoSansSC load failed: %s", e)
                    break

    # ------------------------------------------------------------------
    # Measure / render PDF
    # ------------------------------------------------------------------

    def _min_gaps(self) -> GapPlan:
        s = self.spec
        return GapPlan(
            s.min_section_gap, s.min_entry_gap, s.min_post_header,
            s.min_header_gap, s.min_skill_gap, s.margin_lr_mm,
            s.margin_top_mm, s.margin_bottom_mm,
            s.min_pre_bullet, s.min_bullet_gap,
        )

    def _max_gaps(self, margin_lr: Optional[float] = None) -> GapPlan:
        s = self.spec
        return GapPlan(
            s.max_section_gap, s.max_entry_gap, s.max_post_header,
            s.max_header_gap, s.max_skill_gap,
            margin_lr if margin_lr is not None else s.margin_lr_wide_mm,
            s.margin_top_sparse_mm, s.margin_bottom_sparse_mm,
            s.max_pre_bullet, s.max_bullet_gap,
        )

    def _measure(self, tailored: Dict[str, Any], tier: FontTier,
                 gaps: Optional[GapPlan] = None, stretch: float = 1.0) -> float:
        g = gaps or self._min_gaps()
        _, height = self._render_pdf(
            tailored,
            section_gap=g.section_gap, entry_gap=g.entry_gap,
            post_header=g.post_header, header_gap=g.header_gap,
            skill_gap=g.skill_gap, margin_lr=g.margin_lr,
            margin_top=g.margin_top, margin_bottom=g.margin_bottom,
            pre_bullet=g.pre_bullet, bullet_gap=g.bullet_gap,
            body_size=tier.body_pt, lh=tier.lh, lh_s=tier.lh_s,
            stretch=stretch, measure_only=True,
        )
        return height

    def _measure_min(self, tailored: Dict[str, Any], body_size: float,
                     lh: float, lh_s: float) -> float:
        return self._measure(tailored, FontTier(body_size, lh, lh_s))

    def _count_spacing_slots(self, tailored: Dict[str, Any]) -> Dict[str, int]:
        section_count = 0
        entry_gaps = 0
        skill_rows = 0
        if tailored.get("summary"):
            section_count += 1
        experience = tailored.get("experience") or []
        if experience:
            section_count += 1
            entry_gaps += max(0, len(experience) - 1)
        projects = tailored.get("projects") or []
        if projects:
            section_count += 1
            entry_gaps += max(0, len(projects) - 1)
        skills = tailored.get("skills") or {}
        if skills:
            section_count += 1
            skill_rows = sum(1 for v in skills.values() if v)
        if tailored.get("education"):
            section_count += 1
        certs = [c for c in (tailored.get("certifications") or []) if str(c).strip()]
        if certs:
            section_count += 1
        return {"sections": section_count, "entry_gaps": entry_gaps, "skill_rows": skill_rows}

    @staticmethod
    def _lerp(a: float, b: float, t: float) -> float:
        t = max(0.0, min(1.0, t))
        return a + (b - a) * t

    def _distribute_gaps(self, tailored: Dict[str, Any], remaining: float,
                         ramp: float) -> GapPlan:
        s = self.spec
        slots = self._count_spacing_slots(tailored)
        n_sections = max(slots["sections"], 1)
        n_entry_gaps = max(slots["entry_gaps"], 1)
        n_skill_gaps = max(slots["skill_rows"] - 1, 1)
        total_slots = (
            n_sections * 0.5 + n_entry_gaps * 0.6 + n_sections * 0.3
            + 1 + n_skill_gaps * 0.3
        )
        unit = (remaining / total_slots) * ramp if total_slots > 0 and remaining > 0 else 0
        return GapPlan(
            min(s.min_section_gap + unit * 0.5, s.max_section_gap),
            min(s.min_entry_gap + unit * 0.6, s.max_entry_gap),
            min(s.min_post_header + unit * 0.3, s.max_post_header),
            min(s.min_header_gap + unit * 1, s.max_header_gap),
            min(s.min_skill_gap + unit * 0.3, s.max_skill_gap),
            max(self._lerp(s.margin_lr_mm, s.margin_lr_wide_mm, ramp), s.margin_lr_mm),
            self._lerp(s.margin_top_mm, s.margin_top_sparse_mm, ramp),
            self._lerp(s.margin_bottom_mm, s.margin_bottom_sparse_mm, ramp),
            self._lerp(s.min_pre_bullet, s.max_pre_bullet, ramp),
            self._lerp(s.min_bullet_gap, s.max_bullet_gap, ramp),
        )

    def _choose_up_tier(self, tailored: Dict[str, Any]
                        ) -> Tuple[float, float, float, float]:
        """Largest up-tier that fits under its max_fill, or the 9.4pt base.

        Sparse pages may take 10pt (the max that keeps section_pt 1.5pt above
        body). The old sparse-floor skip that forced 10pt on half-empty pages
        is gone; 11pt is gone because it would sit 0.5pt under the heading.
        """
        avail = self._AVAIL_H
        max_fills = {10.0: 0.78, 9.7: 0.88}
        # Prefer a readable body over stretching short lines. Leave room
        # for headings and let the measured layout choose a smaller tier
        # when wrapping the larger type would consume the full page.
        from services.resume_format import page_budget
        if (tailored.get("tailoring_preferences") or {}).get("page_length") and page_budget(tailored) == 1:
            max_fills = {10.0: 0.95, 9.7: 0.97}
        for tier in _UP_TIERS:
            height = self._measure_min(tailored, tier.body_pt, tier.lh, tier.lh_s)
            if height <= avail * max_fills[tier.body_pt]:
                return tier.body_pt, tier.lh, tier.lh_s, height
        t = _BASE_TIER if _BASE_TIER.body_pt >= self.spec.min_body_pt else _body_tier(self.spec.min_body_pt)
        return t.body_pt, t.lh, t.lh_s, self._measure_min(tailored, t.body_pt, t.lh, t.lh_s)

    def _try_one_page_cascade(self, tailored: Dict[str, Any]
                              ) -> Optional[Tuple[FontTier, float]]:
        """Return (tier, min_height) if content fits one page at that tier."""
        avail = self._AVAIL_H
        body, lh, lh_s, height = self._choose_up_tier(tailored)
        tier = FontTier(body, lh, lh_s)
        if height <= avail:
            return tier, height
        floor = self.spec.min_body_pt - 1e-9
        for t in _TIGHT_BASE:
            if t.body_pt < floor:
                continue
            h = self._measure_min(tailored, t.body_pt, t.lh, t.lh_s)
            if h <= avail:
                return t, h
        for t in (_TIER_92, _TIER_90):
            if t.body_pt < floor:
                continue
            h = self._measure_min(tailored, t.body_pt, t.lh, t.lh_s)
            if h <= avail:
                return t, h
        return None

    def _finish_one_page(self, tailored: Dict[str, Any], tier: FontTier,
                         min_height: float, dropped: List[DroppedItem],
                         outcome: Outcome) -> PageResolution:
        s = self.spec
        avail = s.usable_height()
        fill_at_min = min_height / avail if avail else 1.0
        sparse = fill_at_min < s.sparse_fill_floor and tier.body_pt >= _UP_TIERS[0].body_pt
        if sparse:
            gaps = self._max_gaps()
            stretch = 1.0
            predicted = self._measure(tailored, tier, gaps, stretch)
            resolved_avail = s.usable_height(gaps.margin_top, gaps.margin_bottom)
            # Wider margins can wrap more — if that overflows, fall back.
            if predicted > resolved_avail:
                gaps = GapPlan(
                    s.max_section_gap, s.max_entry_gap, s.max_post_header,
                    s.max_header_gap, s.max_skill_gap, s.margin_lr_mm,
                    s.margin_top_mm, s.margin_bottom_mm,
                    s.max_pre_bullet, s.max_bullet_gap,
                )
                predicted = self._measure(tailored, tier, gaps, stretch)
                resolved_avail = avail
                if predicted > avail:
                    gaps = self._min_gaps()
                    predicted = min_height
            last = predicted
            return PageResolution(
                tier=tier, gaps=gaps, stretch=stretch, pages=1,
                predicted_height_mm=predicted,
                fill_ratio=min(last / resolved_avail, s.max_fill) if resolved_avail else 0,
                dropped=list(dropped), outcome=outcome,
            )

        remaining = max(0.0, avail * s.target_fill - min_height)
        if fill_at_min >= s.fill_ramp_hi:
            ramp = 1.0
        elif fill_at_min <= s.fill_ramp_lo:
            ramp = 0.0
        else:
            span = s.fill_ramp_hi - s.fill_ramp_lo
            ramp = (fill_at_min - s.fill_ramp_lo) / span
        gaps = self._distribute_gaps(tailored, remaining, ramp)
        stretch = 1.0
        h1 = self._measure(tailored, tier, gaps, 1.0)
        resolved_avail = s.usable_height(gaps.margin_top, gaps.margin_bottom)
        if h1 > resolved_avail * s.max_fill + 0.2:
            gaps = GapPlan(
                gaps.section_gap, gaps.entry_gap, gaps.post_header,
                gaps.header_gap, gaps.skill_gap, s.margin_lr_mm,
                s.margin_top_mm, s.margin_bottom_mm,
                gaps.pre_bullet, gaps.bullet_gap,
            )
            resolved_avail = avail
            h1 = self._measure(tailored, tier, gaps, 1.0)
        target_h = resolved_avail * s.target_fill
        max_h = resolved_avail * s.max_fill
        s_max = min(s.stretch_cap, s.max_leading_mm / max(tier.lh, 0.1))
        s_max = 1.0 + (s_max - 1.0) * ramp
        predicted = h1
        if s_max > 1.01 and (target_h - h1) > 1.0:
            h2 = self._measure(tailored, tier, gaps, s_max)
            if h2 <= max_h:
                stretch = s_max
                predicted = h2
            elif h2 > h1:
                stretch = 1.0 + (target_h - h1) * (s_max - 1.0) / (h2 - h1)
                stretch = max(1.0, min(stretch, s_max))
                hv = self._measure(tailored, tier, gaps, stretch)
                if hv > max_h:
                    stretch = max(1.0, stretch - 0.02)
                    hv = self._measure(tailored, tier, gaps, stretch)
                predicted = hv
        if predicted > max_h and stretch > 1.0:
            stretch = 1.0
            predicted = h1
        fill = predicted / resolved_avail if resolved_avail else 0
        fill = min(fill, s.max_fill)
        return PageResolution(
            tier=tier, gaps=gaps, stretch=stretch, pages=1,
            predicted_height_mm=predicted, fill_ratio=fill,
            dropped=list(dropped), outcome=outcome,
        )

    def _finish_two_page(self, tailored: Dict[str, Any], dropped: List[DroppedItem],
                         outcome: Outcome) -> PageResolution:
        """Comfortable two-page density: start at 10pt, never below the 9.4 floor.

        Page count is computed from measured height, not hardcoded to 2 — a
        three-page measure must not be reported as fit_two. generate_pdf
        overwrites pages/outcome from the actual PDF bytes.
        """
        s = self.spec
        avail = s.usable_height()
        budget = avail * 2 + 0.5
        floor_tier = (_TWO_PAGE_FLOOR if _TWO_PAGE_FLOOR.body_pt >= s.min_body_pt
                      else _body_tier(s.min_body_pt))
        chosen = floor_tier
        height = self._measure_min(tailored, chosen.body_pt, chosen.lh, chosen.lh_s)
        ladder = [t for t in (_body_tier(10.0), _body_tier(9.7), _TWO_PAGE_FLOOR)
                  if t.body_pt >= s.min_body_pt - 1e-9] or [floor_tier]
        for tier in ladder:
            h = self._measure_min(tailored, tier.body_pt, tier.lh, tier.lh_s)
            chosen, height = tier, h
            if h <= budget:
                break
        gaps = self._min_gaps()
        predicted = height
        pages = self._pages_from_height(predicted, avail)
        if pages >= 3:
            outcome = "needs_shortening_choice"
        elif pages == 2 and outcome not in {"trimmed_to_two", "needs_shortening_choice"}:
            outcome = "fit_two"
        last = predicted - avail * max(pages - 1, 0)
        fill = max(0.0, last / avail) if avail else 0
        return PageResolution(
            tier=chosen, gaps=gaps, stretch=1.0, pages=pages,
            predicted_height_mm=predicted, fill_ratio=fill,
            dropped=list(dropped), outcome=outcome,
        )

    def _compute_pdf_layout(self, tailored: Dict[str, Any]) -> Tuple[Dict[str, Any], PageResolution]:
        """Solve typography/gaps only. Prefer one page; two pages only when needed.

        Content selection already packed for one page. This layer never drops
        bullets — if the selected set still overflows readable one-page limits,
        render two pages (rare) instead of silent truncation.
        """
        working = tailored
        dropped: List[DroppedItem] = []
        warnings: List[str] = []

        pref = str(
            (tailored or {}).get("page_length")
            or ((tailored or {}).get("tailoring_preferences") or {}).get("page_length")
            or "auto"
        ).strip().lower()
        want_two = pref in {"two", "2", "two_page"}

        if not want_two:
            found = self._try_one_page_cascade(working)
            if found:
                tier, height = found
                res = self._finish_one_page(working, tier, height, dropped, "fit_one")
                res.layout_warnings = list(warnings)
                return working, res

        h9 = self._measure_min(working, _TIER_90.body_pt, _TIER_90.lh, _TIER_90.lh_s)
        overflow_frac = (h9 - self._AVAIL_H) / self._AVAIL_H if self._AVAIL_H else 1.0
        sel = (tailored or {}).get("content_selection") or {}

        # Second page only when explicitly requested, or overflow is large enough
        # that a sparse second page is justified, or selection already reported
        # one-page impossible. Tiny overflows after a failed cascade still go to
        # two pages rather than clipping — selection should have made that rare.
        go_two = (
            want_two
            or overflow_frac >= self.spec.min_second_page_fill
            or sel.get("page_outcome") in {
                "one_page_not_possible", "needs_shortening_choice", "fit_two",
            }
            or overflow_frac > 0.0  # cannot clip; last resort after cascade miss
        )
        if go_two:
            outcome: Outcome = "fit_two"
            if sel.get("page_outcome") == "one_page_not_possible":
                warnings.append(
                    "Could not keep one readable page without dropping content."
                )
            elif sel.get("page_outcome") == "needs_shortening_choice":
                warnings.append(
                    "Content exceeds readable page budget; optional shortening available."
                )
            elif not want_two and overflow_frac < self.spec.min_second_page_fill:
                warnings.append(
                    "Slight one-page overflow after selection; paginated "
                    "instead of truncating bullets."
                )
            res = self._finish_two_page(working, dropped, outcome)
            res.layout_warnings = list(warnings) + list(res.layout_warnings)
            return working, res

        res = self._finish_two_page(working, dropped, "fit_two")
        res.layout_warnings = list(warnings)
        return working, res

    def _trim_to_fit(self, tailored: Dict[str, Any], max_pages: int = 1
                     ) -> Tuple[Dict[str, Any], List[DroppedItem]]:
        """Deprecated: content selection owns page budget. No silent drops.

        Kept as a no-op so older callers/tests that invoke it do not truncate.
        """
        logger.info(
            "resume_render _trim_to_fit is a no-op; use content_selection.select_resume_content"
        )
        return tailored, []

    # ------------------------------------------------------------------
    # PDF drawing
    # ------------------------------------------------------------------

    def _reset_pdf_paint(self, pdf) -> None:
        """fpdf2 markdown can leave fill/draw/text in a dirty state."""
        pdf.set_fill_color(255, 255, 255)
        pdf.set_draw_color(0, 0, 0)
        pdf.set_text_color(0, 0, 0)
        pdf.set_line_width(self.spec.section_hr_width)

    def _fit_prefix_width(self, pdf, text: str, width: float) -> tuple[str, str]:
        """Split `text` into (prefix that fits in `width`, remainder).

        Font must already be set. Prefers breaks on spaces so skill lists
        wrap on comma-space boundaries. Returns `("", text)` when the first
        token alone exceeds `width`.
        """
        if not text or width <= 0:
            return "", text
        if pdf.get_string_width(text) <= width:
            return text, ""
        words = text.split(" ")
        fitted: list[str] = []
        for i, word in enumerate(words):
            trial = word if not fitted else f"{' '.join(fitted)} {word}"
            if pdf.get_string_width(trial) <= width:
                fitted.append(word)
                continue
            if not fitted:
                return "", text
            return " ".join(fitted), " ".join(words[i:])
        return " ".join(fitted), ""

    def _draw_skill_row(
        self, pdf, category: str, items, *,
        lh: float, w: float, ml: float, body_size: float,
    ) -> None:
        """Bold category + regular items. Never markdown — `**cat:**` prints
        `<UNKNOWN>` when fpdf2 cannot resolve the style token.

        Height must stay a multiple of `lh` (the density tests difference
        two category counts). `write()` does not advance Y reliably after
        a section rule, so this uses cell / multi_cell only.

        Wrapped rows keep the category bold: label on the first line, body
        filling the remainder, then full-width continuation lines.
        """
        sanitize = self._sanitize_text
        align = self.spec.text_align
        sk = ", ".join(items) if isinstance(items, list) else str(items)
        label = f"{sanitize(category)}: "
        body = sanitize(sk)
        self._assert_renderable(label + body, "skills")
        self._reset_pdf_paint(pdf)
        pdf.set_x(ml)
        self._set_font(pdf, "B", body_size, label)
        lw = pdf.get_string_width(label)
        self._set_font(pdf, "", body_size, body)
        if lw < w * 0.55 and pdf.get_string_width(body) <= (w - lw):
            self._set_font(pdf, "B", body_size, label)
            pdf.cell(lw, lh, label)
            self._set_font(pdf, "", body_size, body)
            pdf.cell(w - lw, lh, body, new_x="LMARGIN", new_y="NEXT")
            return

        # Wrap path — never drop the category to regular weight.
        if lw >= w:
            self._set_font(pdf, "B", body_size, label)
            pdf.multi_cell(w, lh, label.rstrip(), align=align,
                           new_x="LMARGIN", new_y="NEXT")
            if body:
                self._set_font(pdf, "", body_size, body)
                pdf.set_x(ml)
                pdf.multi_cell(w, lh, body, align=align,
                               new_x="LMARGIN", new_y="NEXT")
            return

        first_w = w - lw
        self._set_font(pdf, "", body_size, body)
        first, rest = self._fit_prefix_width(pdf, body, first_w)
        y0 = pdf.get_y()
        self._set_font(pdf, "B", body_size, label)
        pdf.cell(lw, lh, label)
        self._set_font(pdf, "", body_size, body)
        if first:
            pdf.cell(first_w, lh, first, new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.set_xy(ml, y0 + lh)
        if rest:
            pdf.set_x(ml)
            pdf.multi_cell(w, lh, rest, align=align,
                           new_x="LMARGIN", new_y="NEXT")

    def _draw_project_row(self, pdf, proj: Dict[str, Any], name: str, dates: str, *,
                          body_size: float, line_h: float, w: float, ml: float) -> None:
        """Project header: bold name, then ' | <link>' (clickable), dates right.

        The link is the one the uploaded résumé shows (services.project_links).
        When name + link do not fit beside the dates, the link gets its own
        line under the name. Measurement renders through this same method.
        """
        from services.project_links import link_of

        s = self.spec
        link = link_of(proj)
        if not link:
            self._draw_split_row(
                pdf, name, dates,
                left_size=s.entry_pt, right_size=body_size, left_style="B",
                row_h=s.entry_row_h, w=w, ml=ml,
            )
            return
        shown, target = link
        shown = self._sanitize_text(shown)
        self._reset_pdf_paint(pdf)
        self._assert_renderable(name + shown + dates, "project row")
        sep = " | "
        gap = s.split_row_gap_mm
        date_w = 0.0
        if dates:
            self._set_font(pdf, "B", body_size, dates)
            date_w = pdf.get_string_width(dates) + 0.8
        left_w = w - date_w - (gap if dates else 0.0)
        self._set_font(pdf, "B", s.entry_pt, name)
        name_w = pdf.get_string_width(name) + 0.4
        self._set_font(pdf, "", body_size, sep + shown)
        link_w = pdf.get_string_width(sep + shown) + 0.4
        if name and name_w + link_w <= left_w:
            self._set_font(pdf, "B", s.entry_pt, name)
            pdf.cell(name_w, s.entry_row_h, name)
            self._set_font(pdf, "", body_size, sep + shown)
            pdf.cell(link_w, s.entry_row_h, sep + shown, link=target)
            if dates:
                pdf.cell(max(0.0, left_w - name_w - link_w), s.entry_row_h, "")
                pdf.cell(gap, s.entry_row_h, " ")
                self._set_font(pdf, "B", body_size, dates)
                pdf.cell(date_w, s.entry_row_h, dates, align="R", new_x="LMARGIN", new_y="NEXT")
            else:
                pdf.ln(s.entry_row_h)
            return
        self._draw_split_row(
            pdf, name, dates,
            left_size=s.entry_pt, right_size=body_size, left_style="B",
            row_h=s.entry_row_h, w=w, ml=ml,
        )
        self._set_font(pdf, "", body_size, shown)
        pdf.cell(w, line_h, shown, link=target, new_x="LMARGIN", new_y="NEXT")

    def _draw_split_row(self, pdf, left: str, right: str, *,
                        left_size: float, right_size: float, left_style: str,
                        row_h: float, w: float, ml: float,
                        right_style: str = "B") -> None:
        """Left + right-aligned dates with a reserved gap. Never overruns."""
        self._reset_pdf_paint(pdf)
        s = self.spec
        gap = s.split_row_gap_mm
        align = s.text_align
        left = self._sanitize_text(left)
        right = self._sanitize_text(right)
        self._assert_renderable(left + right, "header row")
        if not right:
            self._set_font(pdf, left_style, left_size, left)
            pdf.multi_cell(w, row_h, left, align=align, new_x="LMARGIN", new_y="NEXT")
            return

        self._set_font(pdf, right_style, right_size, right)
        date_w = pdf.get_string_width(right) + 0.8
        left_w = w - date_w - gap
        if left_w < 20:
            # Pathological: dates take most of the line — wrap left fully, dates below.
            self._set_font(pdf, left_style, left_size, left)
            pdf.multi_cell(w, row_h, left, align=align, new_x="LMARGIN", new_y="NEXT")
            self._set_font(pdf, right_style, right_size, right)
            pdf.cell(w, row_h, right, align="R", new_x="LMARGIN", new_y="NEXT")
            return

        self._set_font(pdf, left_style, left_size, left)
        if pdf.get_string_width(left) <= left_w:
            pdf.cell(left_w, row_h, left)
            # Explicit space cell so pypdf cannot glue location+date.
            pdf.cell(gap, row_h, " ")
            self._set_font(pdf, right_style, right_size, right)
            pdf.cell(date_w, row_h, right, align="R", new_x="LMARGIN", new_y="NEXT")
            return

        # Wrap left into left_w; dates sit on the first line.
        y0 = pdf.get_y()
        self._set_font(pdf, left_style, left_size, left)
        pdf.multi_cell(left_w, row_h, left, align=align, new_x="RIGHT", new_y="TOP")
        y1 = pdf.get_y()
        pdf.set_xy(ml + left_w, y0)
        pdf.cell(gap, row_h, " ")
        self._set_font(pdf, right_style, right_size, right)
        pdf.cell(date_w, row_h, right, align="R")
        pdf.set_y(max(y1, y0 + row_h))
        pdf.set_x(ml)

    def _render_pdf(
        self,
        tailored: Dict[str, Any],
        *,
        section_gap: float,
        entry_gap: float,
        post_header: float,
        header_gap: float,
        skill_gap: float,
        body_size: float = 10.0,
        lh: float = 3.4,
        lh_s: float = 3.08,
        stretch: float = 1.0,
        measure_only: bool = False,
        max_pages: int = 1,
        margin_lr: Optional[float] = None,
        margin_top: Optional[float] = None,
        margin_bottom: Optional[float] = None,
        pre_bullet: Optional[float] = None,
        bullet_gap: Optional[float] = None,
    ) -> Tuple[Optional[bytes], float]:
        from fpdf import FPDF

        s = self.spec
        sanitize = self._sanitize_text
        lh = lh * stretch
        lh_s = lh_s * stretch
        resolved_bullet_gap = (s.min_bullet_gap if bullet_gap is None else bullet_gap) * stretch
        pre_bullet_gap = (s.min_pre_bullet if pre_bullet is None else pre_bullet) * stretch
        edu_entry_gap = s.edu_entry_gap * stretch
        job_title_h = s.job_title_cell_h * stretch

        contact = tailored.get("contact") or {}
        name = sanitize(contact.get("name", "")).strip() or "Resume"
        name = self._title_case_name(name)

        ml = s.margin_lr_mm if margin_lr is None else margin_lr
        mt = s.margin_top_mm if margin_top is None else margin_top
        mb = s.margin_bottom_mm if margin_bottom is None else margin_bottom
        avail = s.usable_height(mt, mb)

        pdf = FPDF(unit="mm", format=(s.page_width_mm, s.page_height_mm))
        # Never clip. If the solver is wrong, fpdf2 emitting a second page
        # is a visible bug, not silent data loss.
        pdf.set_auto_page_break(auto=True, margin=mb)
        need_cjk = bool(_CJK_RE.search(str(tailored)))
        self._register_fonts(pdf, need_cjk=need_cjk)
        self._assert_renderable(name, "name")
        align = s.text_align
        target_role = sanitize(str(tailored.get("target_role") or "")).strip()
        pdf.set_title(f"Resume - {name}")
        pdf.set_author(name)
        pdf.set_subject(target_role or "Resume")
        pdf.set_creator("Portfolio Resume Builder")
        pdf.add_page()
        pdf.set_margins(ml, mt, ml)
        pdf.set_y(mt)
        w = pdf.w - 2 * ml

        self._set_font(pdf, "B", s.name_pt, name)
        pdf.set_text_color(*s.accent_rgb)
        pdf.cell(w, s.name_cell_h, name, align="C", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        pdf.ln(s.name_contact_gap_mm)

        contact_fields = []
        for key in ("location", "phone", "email", "portfolio", "linkedin", "github"):
            val = contact.get(key, "")
            if val:
                display, href = self._contact_display(key, val)
                contact_fields.append((sanitize(display), href))
        if contact_fields:
            self._set_font(pdf, "", s.contact_pt)
            pdf.set_text_color(0, 0, 0)
            sep = " | "
            sep_w = pdf.get_string_width(sep)
            lines: List[List[Tuple[str, Optional[str]]]] = []
            current_line: List[Tuple[str, Optional[str]]] = []
            current_width = 0.0
            for display, href in contact_fields:
                field_w = pdf.get_string_width(display)
                added_w = field_w if not current_line else (sep_w + field_w)
                if current_line and (current_width + added_w) > w:
                    lines.append(current_line)
                    current_line = [(display, href)]
                    current_width = field_w
                else:
                    current_line.append((display, href))
                    current_width += added_w
            if current_line:
                lines.append(current_line)
            lh_c = s.contact_pt * 25.4 / 72.0
            for li, line in enumerate(lines):
                if li:
                    pdf.ln(s.contact_line_gap_mm)
                line_w = sum(pdf.get_string_width(d) for d, _ in line)
                line_w += sep_w * max(0, len(line) - 1)
                x_start = ml + max(0.0, (w - line_w) / 2)
                pdf.set_x(x_start)
                for i, (display, _href) in enumerate(line):
                    cell_w = pdf.get_string_width(display)
                    pdf.cell(cell_w, lh_c, display)
                    if i < len(line) - 1:
                        pdf.cell(sep_w, lh_c, sep)
                pdf.ln(lh_c)

        pdf.ln(s.contact_section_gap_mm)
        first_section = True

        def _heading_chrome_mm() -> float:
            """Height of section gap + heading cell + rule gap + post_header."""
            before = 0.0 if first_section else section_gap
            return before + s.heading_cell_h + s.heading_rule_gap_mm + post_header

        def _ensure_keep_with(first_block_mm: float) -> None:
            """Page-break before a heading when heading+first block won't fit.

            Prevents stranded headings (EDUCATION at foot of page 1 with the
            school line alone on page 2). Does not keep an entire large
            section together.
            """
            if measure_only:
                return
            need = _heading_chrome_mm() + max(0.0, first_block_mm) + 1.0
            remaining = pdf.page_break_trigger - pdf.get_y()
            if remaining < need:
                pdf.add_page()
                pdf.set_y(mt)

        def section_header(title: str, *, keep_with_mm: float = 0.0):
            nonlocal first_section
            if keep_with_mm > 0:
                _ensure_keep_with(keep_with_mm)
            self._reset_pdf_paint(pdf)
            if first_section:
                first_section = False
            else:
                pdf.ln(section_gap)
            self._set_font(pdf, "B", s.section_pt, title)
            pdf.set_text_color(*s.accent_rgb)
            pdf.cell(w, s.heading_cell_h, title.upper(), new_x="LMARGIN", new_y="NEXT")
            pdf.set_text_color(0, 0, 0)
            pdf.ln(s.heading_rule_gap_mm)
            ry = pdf.get_y()
            pdf.set_draw_color(*s.accent_rgb)
            pdf.set_line_width(s.section_hr_width)
            pdf.line(ml, ry, ml + w, ry)
            pdf.set_draw_color(0, 0, 0)
            pdf.ln(post_header)

        def bullet(text: str, is_first: bool = False):
            gap = pre_bullet_gap if is_first else resolved_bullet_gap
            # Keep marker + first text line on the same page. Drawing the
            # glyph then multi_cell at a stale Y produced a ghost page that
            # contained only "•" while the sentence jumped to the next page.
            need = gap + lh + 0.2
            remaining = pdf.page_break_trigger - pdf.get_y()
            if remaining < need:
                pdf.add_page()
                pdf.set_y(mt)
            else:
                pdf.ln(gap)
                if (pdf.page_break_trigger - pdf.get_y()) < (lh + 0.2):
                    pdf.add_page()
                    pdf.set_y(mt)
            safe = sanitize(text)
            self._assert_renderable(safe, "bullet")
            glyph = s.bullet_glyph
            self._set_font(pdf, "", body_size, glyph)
            try:
                marker_w = pdf.get_string_width(glyph)
                if marker_w <= 0:
                    raise ValueError("empty glyph")
            except Exception:
                glyph = s.bullet_glyph_fallback
                self._set_font(pdf, "", body_size, glyph)
                marker_w = pdf.get_string_width(glyph)
            text_indent = s.bullet_indent_mm
            marker_gap = s.bullet_text_gap_mm
            marker_x = ml + text_indent - marker_gap
            text_x = ml + text_indent
            y0 = pdf.get_y()
            page0 = pdf.page
            pdf.set_xy(marker_x, y0)
            self._set_font(pdf, "", body_size, glyph)
            pdf.cell(marker_gap, lh, glyph)
            if pdf.page != page0:
                y0 = pdf.get_y() - lh
                if y0 < mt:
                    y0 = mt
            pdf.set_xy(text_x, y0)
            self._set_font(pdf, "", body_size, safe)
            pdf.multi_cell(w - text_indent, lh, safe, align=align,
                           new_x="LMARGIN", new_y="NEXT")

        def _pdf_summary():
            # SUMMARY
            summary = tailored.get("summary", "")
            if summary:
                section_header(s.heading("summary"))
                safe_summary = sanitize(summary)
                self._assert_renderable(safe_summary, "summary")
                self._set_font(pdf, "", body_size, safe_summary)
                lead_match = re.match(
                    r'^([^,—\-]+?)(?=\s+(?:with|who|experienced|skilled|specializing|focused|that|building|designing)\b|\s*[—,]\s*|\s+-\s+)',
                    safe_summary, flags=re.IGNORECASE,
                )
                lead = lead_match.group(1).strip() if lead_match else ""
                if lead and 3 < len(lead) <= 60 and "**" not in safe_summary:
                    rest = safe_summary[len(lead):]
                    pdf.multi_cell(w, lh, f"**{lead}**{rest}", markdown=True,
                                   align=align, new_x="LMARGIN", new_y="NEXT")
                    self._reset_pdf_paint(pdf)
                else:
                    pdf.multi_cell(w, lh, safe_summary, align=align,
                                   new_x="LMARGIN", new_y="NEXT")

        def _pdf_experience():
            # EXPERIENCE
            experience = tailored.get("experience") or []
            if experience:
                first_exp = experience[0]
                first_need = s.entry_row_h + (
                    header_gap + job_title_h if (first_exp.get("title") or "").strip() else 0.0
                )
                if first_exp.get("bullets"):
                    first_need += pre_bullet_gap + lh
                section_header(s.heading("experience"), keep_with_mm=first_need)
                prev_exp: Optional[Dict[str, Any]] = None
                for i, exp in enumerate(experience):
                    grouped = self._grouped_with_previous(prev_exp, exp)
                    company = sanitize(exp.get("company", ""))
                    location = sanitize(exp.get("location", ""))
                    dates = sanitize(exp.get("dates", ""))
                    title = sanitize(exp.get("title", ""))
                    role_type = sanitize(exp.get("type", "")).strip()
                    title_line = f"{title} · {role_type}" if title and role_type else title
                    if grouped:
                        # Continuation role under the same employer: keep each
                        # role's title and dates; do not reprint the company.
                        if title_line:
                            self._draw_split_row(
                                pdf, title_line, dates,
                                left_size=body_size, right_size=body_size,
                                left_style="I",
                                row_h=job_title_h, w=w, ml=ml,
                            )
                        elif dates:
                            self._draw_split_row(
                                pdf, "", dates,
                                left_size=body_size, right_size=body_size, left_style="",
                                row_h=s.entry_row_h, w=w, ml=ml,
                            )
                    else:
                        company_line = f"{company}, {location}" if location else company
                        self._draw_split_row(
                            pdf, company_line, dates,
                            left_size=s.entry_pt, right_size=body_size, left_style="B",
                            row_h=s.entry_row_h, w=w, ml=ml,
                        )
                        if title_line:
                            pdf.ln(header_gap)
                            self._assert_renderable(title_line, "title")
                            self._set_font(pdf, "I", body_size, title_line)
                            pdf.cell(w, job_title_h, title_line, new_x="LMARGIN", new_y="NEXT")
                    exp_bullets = exp.get("bullets") or []
                    for bi, b in enumerate(exp_bullets):
                        bullet(b, is_first=(bi == 0))
                    if i < len(experience) - 1:
                        pdf.ln(entry_gap)
                    prev_exp = exp

        def _pdf_projects():
            # PROJECTS
            projects = tailored.get("projects") or []
            if projects:
                first_proj = projects[0]
                first_need = s.entry_row_h
                if first_proj.get("bullets"):
                    first_need += pre_bullet_gap + lh
                section_header(s.heading("projects"), keep_with_mm=first_need)
                for i, proj in enumerate(projects):
                    proj_name = sanitize(proj.get("name", ""))
                    proj_dates = sanitize(proj.get("dates", ""))
                    self._draw_project_row(
                        pdf, proj, proj_name, proj_dates,
                        body_size=body_size, line_h=job_title_h, w=w, ml=ml,
                    )
                    proj_bullets = proj.get("bullets") or []
                    for bi, b in enumerate(proj_bullets):
                        bullet(b, is_first=(bi == 0))
                    if i < len(projects) - 1:
                        pdf.ln(entry_gap)

        def _pdf_skills():
            # SKILLS
            skill_rows = self._prepare_skill_rows(tailored.get("skills") or {})
            if skill_rows:
                skills_heading = self._skills_title(tailored)
                lh_skill = max(min(lh_s, s.max_skill_leading), 3.45)
                section_header(skills_heading, keep_with_mm=lh_skill)
                for i, (category, skill_list) in enumerate(skill_rows):
                    self._draw_skill_row(
                        pdf, category, skill_list,
                        lh=lh_skill, w=w, ml=ml, body_size=body_size,
                    )
                    if i < len(skill_rows) - 1:
                        pdf.ln(skill_gap)
                self._reset_pdf_paint(pdf)

        def _pdf_education():
            # EDUCATION
            education = tailored.get("education") or []
            if education:
                seen_edu = set()
                deduped = []
                for edu in education:
                    inst = sanitize(edu.get("institution", "")).strip()
                    degree = sanitize(edu.get("degree", "")).strip()
                    if not inst and not degree:
                        continue
                    key = (inst.lower(), degree.lower())
                    if key in seen_edu:
                        continue
                    seen_edu.add(key)
                    deduped.append(edu)
                if deduped:
                    first = deduped[0]
                    first_need = s.entry_row_h
                    if sanitize(first.get("degree", "")).strip():
                        first_need += header_gap + lh
                    if sanitize(first.get("coursework", "")).strip():
                        first_need += lh_s
                    # Keep EDUCATION heading with its first school line — never
                    # draw the heading then page-break before the entry.
                    section_header(s.heading("education"), keep_with_mm=first_need)
                    for ei, edu in enumerate(deduped):
                        if ei > 0:
                            pdf.ln(edu_entry_gap)
                        inst = sanitize(edu.get("institution", ""))
                        location = sanitize(edu.get("location", ""))
                        degree = sanitize(edu.get("degree", ""))
                        dates = sanitize(edu.get("dates", ""))
                        gpa = sanitize(edu.get("gpa", ""))
                        coursework = sanitize(edu.get("coursework", "")).strip()
                        if degree and re.search(
                            r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+\d{4}\b",
                            degree, re.IGNORECASE,
                        ):
                            cleaned = re.sub(
                                r"\s*\|?\s*\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*"
                                r"\s+\d{4}\b",
                                "", degree, flags=re.IGNORECASE,
                            ).strip().rstrip("|").strip()
                            if cleaned:
                                degree = cleaned
                        if inst and location and location.lower() in inst.lower():
                            loc_part = ""
                        else:
                            loc_part = location
                        left_bits = [p for p in [inst, loc_part] if p]
                        if gpa:
                            left_bits.append(f"GPA: {gpa}")
                        left_text = " | ".join(left_bits)
                        # Subsequent entries: keep school line + degree together,
                        # but never orphan from a heading already drawn.
                        if ei > 0 and not measure_only:
                            need = s.entry_row_h
                            if degree:
                                need += header_gap + lh
                            if coursework:
                                need += lh_s
                            if (pdf.page_break_trigger - pdf.get_y()) < (need + 1.0):
                                pdf.add_page()
                                pdf.set_y(mt)
                        self._draw_split_row(
                            pdf, left_text, dates,
                            left_size=s.entry_pt, right_size=body_size, left_style="B",
                            row_h=s.entry_row_h, w=w, ml=ml,
                        )
                        if degree:
                            pdf.ln(header_gap)
                            self._assert_renderable(degree, "degree")
                            self._set_font(pdf, "I", body_size, degree)
                            pdf.multi_cell(w, lh, degree, align=align,
                                           new_x="LMARGIN", new_y="NEXT")
                        if coursework:
                            self._set_font(pdf, "", body_size, coursework)
                            pdf.multi_cell(w, lh_s, coursework, align=align,
                                           new_x="LMARGIN", new_y="NEXT")

        def _pdf_certifications():
            # CERTIFICATIONS — last, never trimmed
            certs = [sanitize(c).strip() for c in (tailored.get("certifications") or []) if str(c).strip()]
            if certs:
                section_header(s.heading("certifications"), keep_with_mm=lh_s)
                joined = ", ".join(certs)
                self._assert_renderable(joined, "certifications")
                self._set_font(pdf, "", body_size, joined)
                if pdf.get_string_width(joined) <= w:
                    pdf.multi_cell(w, lh_s, joined, align=align, new_x="LMARGIN", new_y="NEXT")
                else:
                    for c in certs:
                        pdf.multi_cell(w, lh_s, c, align=align, new_x="LMARGIN", new_y="NEXT")

        _drawers = {"summary": _pdf_summary, "experience": _pdf_experience, "projects": _pdf_projects, "skills": _pdf_skills, "education": _pdf_education, "certifications": _pdf_certifications}
        for _section in self._section_sequence(tailored):
            _drawers[_section]()

        # Additional labeled sections — generic entry layout; never dropped here.
        for _sec, heading, entries, raw in self._iter_additional_sections(tailored):
            paint_heading = sanitize(heading).upper() if heading else "ADDITIONAL"
            first_need = lh_s
            if entries:
                first_need = s.entry_row_h
                if entries[0].get("bullets") or entries[0].get("body"):
                    first_need += pre_bullet_gap + lh
            section_header(paint_heading, keep_with_mm=first_need)
            if raw and not entries:
                safe_raw = sanitize(raw)
                self._assert_renderable(safe_raw, "additional")
                self._set_font(pdf, "", body_size, safe_raw)
                pdf.multi_cell(w, lh, safe_raw, align=align, new_x="LMARGIN", new_y="NEXT")
            for ei, entry in enumerate(entries):
                left = sanitize(
                    entry.get("title") or entry.get("name") or entry.get("organization") or ""
                )
                org = sanitize(entry.get("organization") or "")
                if org and org.lower() not in left.lower():
                    left = f"{left} | {org}" if left else org
                loc = sanitize(entry.get("location") or "")
                if loc and loc.lower() not in left.lower():
                    left = f"{left}, {loc}" if left else loc
                dates = sanitize(entry.get("dates") or "")
                if left or dates:
                    self._draw_split_row(
                        pdf, left, dates,
                        left_size=s.entry_pt, right_size=body_size, left_style="B",
                        row_h=s.entry_row_h, w=w, ml=ml,
                    )
                body = sanitize(entry.get("body") or "")
                if body:
                    self._set_font(pdf, "", body_size, body)
                    pdf.multi_cell(w, lh, body, align=align, new_x="LMARGIN", new_y="NEXT")
                for bi, b in enumerate(entry.get("bullets") or []):
                    bullet(b, is_first=(bi == 0 and not body))
                if ei < len(entries) - 1:
                    pdf.ln(entry_gap)

        if getattr(pdf, "page", 1) > 1:
            content_h = (pdf.page - 1) * avail + (pdf.get_y() - mt)
        else:
            content_h = pdf.get_y() - mt
        if measure_only:
            return None, content_h
        return bytes(pdf.output()), content_h

    def generate_pdf(self, tailored: Dict[str, Any]) -> Tuple[bytes, PageResolution]:
        """Render a PDF. Never clips. Returns (bytes, PageResolution)."""
        variant = self.for_resume(tailored)
        if variant is not self:
            return variant.generate_pdf(tailored)
        working, resolution = self._compute_pdf_layout(tailored)
        pdf_bytes, height, resolution = self._render_and_reconcile_pages(
            working, resolution,
        )
        logger.info(
            "resume_render outcome=%s pages=%d fill_ratio=%.3f body_pt=%.1f dropped=%d warnings=%s",
            resolution.outcome, resolution.pages, resolution.fill_ratio,
            resolution.tier.body_pt, len(resolution.dropped),
            resolution.layout_warnings,
        )
        return pdf_bytes or b"", resolution

    def _render_and_reconcile_pages(
        self, working: Dict[str, Any], resolution: PageResolution,
    ) -> Tuple[bytes, float, PageResolution]:
        """Render once; if keep-with-next forces a sparse second page, retry denser.

        Page count, outcome, and warnings always come from the painted PDF,
        never from a solver guess that can claim fit_two for a 3-page file.
        """
        pdf_bytes, height = self._paint_pdf(working, resolution)
        artifact_pages = self._pdf_page_count(pdf_bytes)
        if artifact_pages != resolution.pages:
            logger.error(
                "resume_render page_mismatch solver=%d actual=%d h=%.1f",
                resolution.pages, artifact_pages, height,
            )

        # Avoidable overflow: solver wanted 1 page but keep-with-next spilled a
        # short final section. Retry at min gaps / no stretch before accepting
        # a mostly empty second page.
        if (
            artifact_pages >= 2
            and resolution.outcome in {"fit_one", "trimmed_to_one"}
        ):
            denser = PageResolution(
                tier=resolution.tier,
                gaps=self._min_gaps(),
                stretch=1.0,
                pages=1,
                predicted_height_mm=resolution.predicted_height_mm,
                fill_ratio=resolution.fill_ratio,
                dropped=list(resolution.dropped),
                outcome=resolution.outcome,
                layout_warnings=list(resolution.layout_warnings),
            )
            retry_bytes, retry_h = self._paint_pdf(working, denser)
            retry_pages = self._pdf_page_count(retry_bytes)
            if retry_pages < artifact_pages:
                pdf_bytes, height, resolution = retry_bytes, retry_h, denser
                artifact_pages = retry_pages
                resolution.layout_warnings.append(
                    "Compressed section spacing to keep a short final section on page 1."
                )
            elif retry_pages == artifact_pages:
                pdf_bytes, height, resolution = retry_bytes, retry_h, denser
                artifact_pages = retry_pages

        # Two-page path painted 3+ pages at a comfortable tier — step down to
        # the readable 9.4pt floor before accepting overflow.
        if artifact_pages >= 3 and resolution.tier.body_pt > _TWO_PAGE_FLOOR.body_pt + 1e-9:
            floor = PageResolution(
                tier=_TWO_PAGE_FLOOR,
                gaps=self._min_gaps(),
                stretch=1.0,
                pages=2,
                predicted_height_mm=resolution.predicted_height_mm,
                fill_ratio=resolution.fill_ratio,
                dropped=list(resolution.dropped),
                outcome=resolution.outcome,
                layout_warnings=list(resolution.layout_warnings),
            )
            retry_bytes, retry_h = self._paint_pdf(working, floor)
            retry_pages = self._pdf_page_count(retry_bytes)
            if retry_pages < artifact_pages:
                pdf_bytes, height, resolution = retry_bytes, retry_h, floor
                artifact_pages = retry_pages

        self._apply_artifact_metadata(resolution, pdf_bytes, height)
        return pdf_bytes or b"", height, resolution

    @staticmethod
    def _pdf_page_count(pdf_bytes: Optional[bytes]) -> int:
        if not pdf_bytes:
            return 1
        from pypdf import PdfReader
        return max(1, len(PdfReader(io.BytesIO(pdf_bytes)).pages))

    @staticmethod
    def _outcome_from_pages(pages: int, dropped: List[DroppedItem]) -> Outcome:
        if dropped:
            return "trimmed_to_one" if pages <= 1 else "trimmed_to_two"
        if pages <= 1:
            return "fit_one"
        if pages == 2:
            return "fit_two"
        return "needs_shortening_choice"

    def _apply_artifact_metadata(
        self,
        resolution: PageResolution,
        pdf_bytes: Optional[bytes],
        height: float,
    ) -> None:
        """Overwrite pages/outcome/warnings from the rendered bytes."""
        actual = self._pdf_page_count(pdf_bytes)
        resolution.pages = actual
        resolution.predicted_height_mm = height
        resolution.outcome = self._outcome_from_pages(actual, resolution.dropped)

        cleaned: List[str] = []
        for warning in resolution.layout_warnings:
            lower = warning.lower()
            if "used two pages" in lower and actual != 2:
                continue
            cleaned.append(warning)
        if actual >= 3:
            cleaned.append(
                "Selected content needs more than two readable pages; "
                "optional shortening is available without silent truncation."
            )
        avail = self.spec.usable_height(
            resolution.gaps.margin_top, resolution.gaps.margin_bottom,
        )
        if actual <= 1:
            resolution.fill_ratio = min(height / avail, self.spec.max_fill) if avail else 0
        else:
            last = height - avail * (actual - 1)
            resolution.fill_ratio = min(max(last, 0) / avail, 1.0) if avail else 0
            if resolution.fill_ratio < 0.25:
                cleaned.append(
                    "Final page has little content after keep-together rules; "
                    "content was preserved rather than deleted."
                )
        resolution.layout_warnings = cleaned

    @staticmethod
    def _pages_from_height(height: float, avail: float) -> int:
        if not avail or height <= avail + 0.5:
            return 1
        return max(1, int((height - 1e-6) / avail) + 1)

    def _paint_pdf(
        self, working: Dict[str, Any], resolution: PageResolution,
    ) -> Tuple[bytes, float]:
        return self._render_pdf(
            working,
            section_gap=resolution.gaps.section_gap,
            entry_gap=resolution.gaps.entry_gap,
            post_header=resolution.gaps.post_header,
            header_gap=resolution.gaps.header_gap,
            skill_gap=resolution.gaps.skill_gap,
            margin_lr=resolution.gaps.margin_lr,
            margin_top=resolution.gaps.margin_top,
            margin_bottom=resolution.gaps.margin_bottom,
            pre_bullet=resolution.gaps.pre_bullet,
            bullet_gap=resolution.gaps.bullet_gap,
            body_size=resolution.tier.body_pt,
            lh=resolution.tier.lh,
            lh_s=resolution.tier.lh_s,
            stretch=resolution.stretch,
            max_pages=max(resolution.pages, 2),
        )

    # ------------------------------------------------------------------
    # DOCX — same LayoutSpec + same PageResolution knobs
    # ------------------------------------------------------------------

    def _chars_per_line(self, body_size: float, margin_lr: Optional[float] = None) -> float:
        """Empirical wrap for the PDF face at `body_size` on the current page."""
        s = self.spec
        ml = s.margin_lr_mm if margin_lr is None else margin_lr
        try:
            from fpdf import FPDF
            pdf = FPDF(unit="mm", format=(s.page_width_mm, s.page_height_mm))
            self._register_fonts(pdf)
            sample = "abcdefghijklmnopqrstuvwxyz 0123456789.,"
            self._set_font(pdf, "", body_size, sample)
            avg = pdf.get_string_width(sample) / max(len(sample), 1)
            if avg <= 0:
                raise ValueError("zero width")
            return s.usable_width(ml) / avg
        except Exception:
            scale = 10.0 / max(body_size, 6.0)
            return s.docx_chars_per_line_at_10pt * scale

    def _estimate_docx_height_pt(self, tailored, *, body_size, line_spacing,
                                 section_gap, entry_gap, skill_gap, header_gap) -> float:
        s = self.spec
        chars_per_line = self._chars_per_line(body_size)
        mm_pt = 72.0 / 25.4
        h = 0.0

        def para(text: str, size: float = None, bullet: bool = False,
                 spacing: float = None) -> float:
            sz = size or body_size
            line_h = sz * (line_spacing if spacing is None else spacing)
            if not text:
                return line_h + 1
            n = len(str(text)) + (2 if bullet else 0)
            cpl = max(int(chars_per_line), 1)
            lines = max(1, -(-n // cpl))
            return lines * line_h + 0.35

        h += s.name_pt * 1.15 + s.name_contact_gap_mm * mm_pt
        contact = tailored.get("contact") or {}
        if any(contact.get(k) for k in ("location", "phone", "email", "portfolio", "linkedin", "github")):
            h += s.contact_pt * 1.15 + s.contact_line_gap_mm * mm_pt
        h += s.contact_section_gap_mm * mm_pt

        def section(_title: str) -> float:
            return (s.section_pt * 1.15 + s.heading_rule_gap_mm * mm_pt
                    + section_gap * mm_pt)

        if tailored.get("summary"):
            h += section("SUMMARY")
            h += para(tailored["summary"])
        experience = tailored.get("experience") or []
        if experience:
            h += section("EXPERIENCE")
            for i, exp in enumerate(experience):
                h += max(s.entry_pt * 1.15, body_size * 1.15)
                if exp.get("title") or exp.get("type"):
                    h += header_gap * mm_pt + body_size * line_spacing
                for b in exp.get("bullets") or []:
                    h += para(b, bullet=True)
                if i < len(experience) - 1:
                    h += entry_gap * mm_pt
        projects = tailored.get("projects") or []
        if projects:
            h += section("PROJECTS")
            for i, proj in enumerate(projects):
                h += max(s.entry_pt * 1.15, body_size * 1.15)
                for b in proj.get("bullets") or []:
                    h += para(b, bullet=True)
                if i < len(projects) - 1:
                    h += entry_gap * mm_pt
        skill_rows = self._prepare_skill_rows(tailored.get("skills") or {})
        if skill_rows:
            h += section("SKILLS")
            skill_spacing = min(line_spacing, s.docx_max_skill_spacing)
            for cat, sk in skill_rows:
                items = ", ".join(sk) if isinstance(sk, list) else str(sk)
                h += para(f"{cat}: {items}", spacing=skill_spacing) + skill_gap * mm_pt
        education = tailored.get("education") or []
        if education:
            h += section("EDUCATION")
            for edu in education:
                if edu.get("institution") or edu.get("location"):
                    h += s.entry_pt * 1.15
                if edu.get("degree"):
                    h += header_gap * mm_pt + body_size * line_spacing
                if edu.get("coursework"):
                    h += para(str(edu.get("coursework")))
        certs = [c for c in (tailored.get("certifications") or []) if str(c).strip()]
        if certs:
            h += section("CERTIFICATIONS")
            h += para(", ".join(str(c) for c in certs))
        for _sec, heading, entries, raw in self._iter_additional_sections(tailored):
            h += section((heading or "ADDITIONAL").upper())
            if raw and not entries:
                h += para(raw)
            for i, entry in enumerate(entries):
                h += max(s.entry_pt * 1.15, body_size * 1.15)
                if entry.get("body"):
                    h += para(str(entry.get("body")))
                for b in entry.get("bullets") or []:
                    h += para(b, bullet=True)
                if i < len(entries) - 1:
                    h += entry_gap * mm_pt
        return h

    def _render_docx(
        self,
        tailored: Dict[str, Any],
        *,
        body_size: float,
        section_gap: float,
        entry_gap: float,
        skill_gap: float,
        header_gap: float,
        line_spacing: float,
        margin_lr_in: float,
        margin_top_in: Optional[float] = None,
        margin_bottom_in: Optional[float] = None,
        post_header: Optional[float] = None,
    ) -> bytes:
        from docx import Document
        from docx.shared import Pt, Inches, Mm, Emu, Twips
        from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
        from docx.oxml.ns import qn
        from docx.oxml import OxmlElement

        s = self.spec
        FONT = s.docx_font_family
        doc = Document()
        top_in = s.top_margin_dense_in if margin_top_in is None else margin_top_in
        bottom_in = s.bottom_margin_dense_in if margin_bottom_in is None else margin_bottom_in
        for section in doc.sections:
            section.page_width = Mm(s.page_width_mm)
            section.page_height = Mm(s.page_height_mm)
            section.top_margin = Inches(top_in)
            section.bottom_margin = Inches(bottom_in)
            section.left_margin = Inches(margin_lr_in)
            section.right_margin = Inches(margin_lr_in)

        style = doc.styles["Normal"]
        style.font.name = FONT
        style.font.size = Pt(body_size)
        style.paragraph_format.space_after = Pt(0)
        style.paragraph_format.space_before = Pt(0)
        style.paragraph_format.line_spacing = line_spacing

        usable_w_emu = section.page_width - section.left_margin - section.right_margin

        def set_run_font(run, size_pt: float, bold=False, italic=False, color="000000"):
            run.font.name = FONT
            run.font.size = Pt(size_pt)
            run.bold = bold
            run.italic = italic
            rPr = run._element.get_or_add_rPr()
            rFonts = rPr.find(qn("w:rFonts"))
            if rFonts is None:
                rFonts = OxmlElement("w:rFonts")
                rPr.append(rFonts)
            for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
                rFonts.set(qn(attr), FONT)
            c = OxmlElement("w:color")
            c.set(qn("w:val"), color)
            rPr.append(c)

        def tight(p, before=0.0, after=0.0, spacing=None):
            p.paragraph_format.space_before = Pt(before)
            p.paragraph_format.space_after = Pt(after)
            p.paragraph_format.line_spacing = line_spacing if spacing is None else spacing

        accent_hex = "%02X%02X%02X" % tuple(s.accent_rgb)

        def add_bottom_border(p, size="6", space="0"):
            pPr = p._p.get_or_add_pPr()
            pBdr = OxmlElement("w:pBdr")
            bottom = OxmlElement("w:bottom")
            bottom.set(qn("w:val"), "single")
            bottom.set(qn("w:sz"), size)
            bottom.set(qn("w:space"), space)
            bottom.set(qn("w:color"), accent_hex)
            pBdr.append(bottom)
            pPr.append(pBdr)

        first_section = True

        def add_section_header(title: str, *, keep_with_next: bool = True):
            """Section heading; keep_with_next avoids orphaned EDUCATION/etc."""
            nonlocal first_section
            p = doc.add_paragraph()
            run = p.add_run(title.upper())
            set_run_font(run, s.section_pt, bold=True, color=accent_hex)
            before = 0.0 if first_section else section_gap
            first_section = False
            after_pt = (s.min_post_header if post_header is None else post_header) * 72 / 25.4
            tight(p, before=before * 72 / 25.4, after=after_pt)
            if keep_with_next:
                p.paragraph_format.keep_with_next = True
            rule_space_pt = str(int(round(s.heading_rule_gap_mm * 72 / 25.4)))
            add_bottom_border(p, size="6", space=rule_space_pt)

        def add_bullet(text: str, is_first: bool = False):
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT
            r_dot = p.add_run(f"{s.bullet_glyph} ")
            set_run_font(r_dot, body_size)
            r = p.add_run(text)
            set_run_font(r, body_size)
            hang_in = s.bullet_text_gap_mm / 25.4
            p.paragraph_format.left_indent = Inches(s.bullet_indent_mm / 25.4)
            p.paragraph_format.first_line_indent = Inches(-hang_in)
            before_pt = (s.min_pre_bullet if is_first else s.min_bullet_gap) * 72 / 25.4
            tight(p, before=before_pt, after=0)

        def header_line(left_bold: str, dates: str, link_text: str = ""):
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT
            if dates:
                p.paragraph_format.tab_stops.add_tab_stop(
                    usable_w_emu, WD_TAB_ALIGNMENT.RIGHT)
            r1 = p.add_run(left_bold)
            set_run_font(r1, s.entry_pt, bold=True)
            if link_text:
                r_link = p.add_run(f" | {link_text}")
                set_run_font(r_link, body_size)
            if dates:
                # Leading space before the tab so extraction cannot glue tokens.
                r2 = p.add_run(f" \t{dates}")
                set_run_font(r2, body_size, bold=True)
            tight(p, before=0, after=0)
            return p

        contact = tailored.get("contact") or {}
        name = (contact.get("name", "") or "Resume").strip()
        name = self._title_case_name(name)
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = p.add_run(name)
        set_run_font(run, s.name_pt, bold=True, color=accent_hex)
        tight(p, before=0, after=s.name_contact_gap_mm * 72 / 25.4)

        contact_fields = []
        for key in ("location", "phone", "email", "portfolio", "linkedin", "github"):
            val = contact.get(key, "")
            if val:
                display, href = self._contact_display(key, val)
                contact_fields.append(display)
        if contact_fields:
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            for i, display in enumerate(contact_fields):
                run = p.add_run(display)
                set_run_font(run, s.contact_pt)
                if i < len(contact_fields) - 1:
                    sep = p.add_run(" | ")
                    set_run_font(sep, s.contact_pt)
            tight(p, before=0, after=s.contact_section_gap_mm * 72 / 25.4)

        def _docx_summary():
            summary = tailored.get("summary", "")
            if summary:
                add_section_header(s.heading("summary"))
                p = doc.add_paragraph()
                p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                run = p.add_run(summary)
                set_run_font(run, body_size)
                tight(p, before=0, after=0)

        def _docx_experience():
            experience = tailored.get("experience") or []
            if experience:
                add_section_header(s.heading("experience"))
                prev_exp: Optional[Dict[str, Any]] = None
                for i, exp in enumerate(experience):
                    grouped = self._grouped_with_previous(prev_exp, exp)
                    company = exp.get("company", "")
                    location = exp.get("location", "")
                    dates = exp.get("dates", "")
                    title = exp.get("title", "")
                    role_type = (exp.get("type") or "").strip()
                    title_line = f"{title} · {role_type}" if title and role_type else title
                    if grouped:
                        if title_line:
                            header_line(title_line, dates)
                        elif dates:
                            header_line("", dates)
                    else:
                        company_line = f"{company}, {location}" if location else company
                        header_line(company_line, dates)
                        if title_line:
                            p2 = doc.add_paragraph()
                            p2.alignment = WD_ALIGN_PARAGRAPH.LEFT
                            r = p2.add_run(title_line)
                            set_run_font(r, body_size, italic=True)
                            tight(p2, before=header_gap * 72 / 25.4, after=0)
                    for bi, b in enumerate(exp.get("bullets") or []):
                        add_bullet(b, is_first=(bi == 0))
                    if i < len(experience) - 1:
                        spacer = doc.add_paragraph()
                        tight(spacer, before=entry_gap, after=0)
                    prev_exp = exp

        def _docx_projects():
            projects = tailored.get("projects") or []
            if projects:
                add_section_header(s.heading("projects"))
                for i, proj in enumerate(projects):
                    from services.project_links import link_of
                    proj_link = link_of(proj)
                    header_line(proj.get("name", ""), proj.get("dates", ""),
                                link_text=proj_link[0] if proj_link else "")
                    for bi, b in enumerate(proj.get("bullets") or []):
                        add_bullet(b, is_first=(bi == 0))
                    if i < len(projects) - 1:
                        spacer = doc.add_paragraph()
                        tight(spacer, before=entry_gap, after=0)

        def _docx_skills():
            skill_rows = self._prepare_skill_rows(tailored.get("skills") or {})
            if skill_rows:
                add_section_header(self._skills_title(tailored))
                for category, skill_list in skill_rows:
                    p = doc.add_paragraph()
                    p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                    r_cat = p.add_run(f"{category}: ")
                    set_run_font(r_cat, body_size, bold=True)
                    sk = ", ".join(skill_list) if isinstance(skill_list, list) else str(skill_list)
                    r_sk = p.add_run(sk)
                    set_run_font(r_sk, body_size)
                    tight(p, before=skill_gap * 72 / 25.4, after=0,
                          spacing=min(line_spacing, s.docx_max_skill_spacing))

        def _docx_education():
            education = tailored.get("education") or []
            if education:
                seen = set()
                deduped = []
                for edu in education:
                    inst = (edu.get("institution", "") or "").strip()
                    degree = (edu.get("degree", "") or "").strip()
                    if not inst and not degree:
                        continue
                    key = (inst.lower(), degree.lower())
                    if key in seen:
                        continue
                    seen.add(key)
                    deduped.append(edu)
                if deduped:
                    add_section_header(s.heading("education"), keep_with_next=True)
                    for edu_i, edu in enumerate(deduped):
                        inst = edu.get("institution", "") or ""
                        location = edu.get("location", "") or ""
                        degree = edu.get("degree", "") or ""
                        dates = edu.get("dates", "") or ""
                        gpa = edu.get("gpa", "") or ""
                        if degree and re.search(
                            r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+\d{4}\b",
                            degree, re.IGNORECASE,
                        ):
                            cleaned = re.sub(
                                r"\s*\|?\s*\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*"
                                r"\s+\d{4}\b", "", degree, flags=re.IGNORECASE,
                            ).strip().rstrip("|").strip()
                            if cleaned:
                                degree = cleaned
                        if inst and location and location.lower() in inst.lower():
                            loc_part = ""
                        else:
                            loc_part = location
                        left_bits = [x for x in [inst, loc_part] if x]
                        if gpa:
                            left_bits.append(f"GPA: {gpa}")
                        school_p = header_line(" | ".join(left_bits), dates)
                        # Keep school line with degree so Education does not split mid-entry.
                        if degree and edu_i == 0:
                            school_p.paragraph_format.keep_with_next = True
                        if degree:
                            p = doc.add_paragraph()
                            p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                            r = p.add_run(degree)
                            set_run_font(r, body_size, italic=True)
                            tight(p, before=header_gap * 72 / 25.4, after=0)
                        coursework = (edu.get("coursework") or "").strip()
                        if coursework:
                            p = doc.add_paragraph()
                            p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                            r = p.add_run(coursework)
                            set_run_font(r, body_size)
                            tight(p, before=0, after=0)

        def _docx_certifications():
            certs = [str(c).strip() for c in (tailored.get("certifications") or []) if str(c).strip()]
            if certs:
                add_section_header(s.heading("certifications"))
                p = doc.add_paragraph()
                r = p.add_run(", ".join(certs))
                set_run_font(r, body_size)
                tight(p, before=0, after=0)

        _docx_drawers = {"summary": _docx_summary, "experience": _docx_experience, "projects": _docx_projects, "skills": _docx_skills, "education": _docx_education, "certifications": _docx_certifications}
        for _section in self._section_sequence(tailored):
            _docx_drawers[_section]()

        for _sec, heading, entries, raw in self._iter_additional_sections(tailored):
            add_section_header((heading or "ADDITIONAL").upper())
            if raw and not entries:
                p = doc.add_paragraph()
                r = p.add_run(raw)
                set_run_font(r, body_size)
                tight(p, before=0, after=0)
            for ei, entry in enumerate(entries):
                left = (
                    entry.get("title") or entry.get("name") or entry.get("organization") or ""
                )
                org = entry.get("organization") or ""
                if org and str(org).lower() not in str(left).lower():
                    left = f"{left} | {org}" if left else org
                loc = entry.get("location") or ""
                if loc and str(loc).lower() not in str(left).lower():
                    left = f"{left}, {loc}" if left else loc
                header_line(left, entry.get("dates") or "")
                body = (entry.get("body") or "").strip()
                if body:
                    p = doc.add_paragraph()
                    r = p.add_run(body)
                    set_run_font(r, body_size)
                    tight(p, before=0, after=0)
                for bi, b in enumerate(entry.get("bullets") or []):
                    add_bullet(b, is_first=(bi == 0 and not body))
                if ei < len(entries) - 1:
                    spacer = doc.add_paragraph()
                    tight(spacer, before=entry_gap, after=0)

        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()

    def generate_docx(self, tailored: Dict[str, Any]) -> bytes:
        """DOCX from the same PageResolution the PDF solver produced."""
        variant = self.for_resume(tailored)
        if variant is not self:
            return variant.generate_docx(tailored)
        working, resolution = self._compute_pdf_layout(tailored)
        s = self.spec
        margin_in = resolution.gaps.margin_lr / 25.4
        ref_ratio = (s.body_lh_mm_at_ref * 72 / 25.4) / s.body_pt
        line_spacing = ref_ratio * resolution.stretch
        line_spacing = max(ref_ratio, min(line_spacing, 1.40))
        return self._render_docx(
            working,
            body_size=resolution.tier.body_pt,
            section_gap=resolution.gaps.section_gap,
            entry_gap=resolution.gaps.entry_gap,
            skill_gap=resolution.gaps.skill_gap,
            header_gap=resolution.gaps.header_gap,
            line_spacing=line_spacing,
            margin_lr_in=margin_in,
            margin_top_in=resolution.gaps.margin_top / 25.4,
            margin_bottom_in=resolution.gaps.margin_bottom / 25.4,
            post_header=resolution.gaps.post_header,
        )

    # ------------------------------------------------------------------
    # Filename helpers (unchanged contract)
    # ------------------------------------------------------------------

    @staticmethod
    def build_filename(tailored: Dict[str, Any], jd_analysis: Dict[str, Any], ext: str) -> str:
        contact = tailored.get("contact", {})
        name = contact.get("name", "").strip()
        name = ResumeRenderer._title_case_name(name)
        parts = name.split()
        first = parts[0] if parts else "Resume"
        last = parts[-1] if len(parts) > 1 else ""
        job_title = jd_analysis.get("job_title", "")

        def clean(val: str) -> str:
            val = re.sub(r"[^a-zA-Z0-9 ]+", " ", val).strip()
            return re.sub(r"\s+", "_", val).strip("_")

        segments = [clean(first), clean(last), clean(job_title)]
        return "_".join(seg for seg in segments if seg) + f".{ext}"

    @staticmethod
    def build_cover_letter_filename(
        candidate_name: str, job_title: str, company: str, ext: str = "pdf",
    ) -> str:
        normalized = ResumeRenderer._title_case_name((candidate_name or "").strip())
        parts = normalized.split()
        first = parts[0] if parts else "Applicant"
        last = parts[-1] if len(parts) > 1 else ""

        def clean(val: str) -> str:
            val = re.sub(r"[^a-zA-Z0-9 ]+", " ", val).strip()
            return re.sub(r"\s+", "_", val).strip("_")

        segments = [clean(first), clean(last), clean(job_title), "Cover_Letter"]
        return "_".join(seg for seg in segments if seg) + f".{ext}"
