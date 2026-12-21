"""Additional stated levels for postings with no primary level or years.

All inputs have already passed through fit_score._norm. Keep matches local to
the advertised role. A preference, another job or a conflicting band is not
sufficient to change which jobs someone sees.
"""
import re
from typing import NamedTuple, Optional


class Evidence(NamedTuple):
    level: Optional[str] = None
    minimum: Optional[float] = None
    maximum: Optional[int] = None


# Stop before recommendations and unrelated requisitions on scraped pages.
_END = re.compile(
    r"\b(?:other openings|other available roles|related jobs|related job openings|latest opportunities|"
    r"you may also like|similar jobs|previous post|next post)\b")
_UNSAFE = re.compile(
    r"\b(?:do not apply|test req(?:uisition)?|multiple seniority levels|"
    r"across (?:multiple|several) (?:career|experience) levels|"
    r"(?:mid[- ]level|junior|senior|staff)(?: developer| engineer)?"
    r"(?:\s*/\s*| (?:or|and) (?:a )?)(?:junior|mid[- ]level|senior|staff)\b|"
    r"master'?s?(?: degree)?.{0,320}?\bor (?:a )?bachelor|"
    r"in lieu of (?:a |the )?(?:degree|bachelor)|(?:year|years) to \d+ months)")
# Glued archive fields and multiple requisition blocks require a clean detail
# page before interpreting a nearby duration as this role's minimum.
_MIXED_PAGE = re.compile(
    r"posted on\d|posting date:.{0,32}\d{4}requirements|\(#\w+\) requires\b")
_FIELD = re.compile(
    r"\bexperience level\s*:?\s*(recent college graduate|mid[- ]level professional)"
    r"(?= job type\b|$)|"
    r"\b(?:hybrid|on-?site|remote|software engineering) (entry level|internship)"
    r"(?= (?:multiple cities\b|[\w .'-]{2,40}, [a-z]{2}\b)|$)")
_ROLE = re.compile(
    r"\b(?:looking for|seeking|hiring|opportunity for|as) an? (?:experienced )?"
    r"(senior|staff|mid[- ]level|early[- ]career|junior) "
    r"(?:(?!(?:or|and a|and an|team|manager|leadership|mentor|staff|senior|junior) )"
    r"[a-z&+#./-]+ ){0,6}(?:developer|engineer)\b")
_OTHER_ROLES = (
    ("entry", re.compile(r"\b(?:appropriate to|designed for) an? early[- ]career software developer\b")),
    ("mid", re.compile(r"\b(?:looking for|hiring) an? desenvolvedor (?:[\w.-]+ ){0,4}pleno\b")),
    ("senior", re.compile(r"\bthe (?:[\w.-]+ ){0,2}senior developer position (?:will|is)\b")),
)
_RUNG = re.compile(
    r"\b(?:as an? ((?:[a-z]+ ){0,2}(?:sde|engineer|developer) (?:ii|2)) (?:on this team|at|within)\b"
    r"|the ((?:software|security|application) (?:engineer|developer) (?:ii|2)) "
    r"(?:codes|develops|designs|is responsible for)\b)")
_BANDS = {"early career": "entry", "junior": "entry", "entry level": "entry",
          "recent college graduate": "entry", "internship": "intern",
          "mid level": "mid", "mid level professional": "mid"}

_MONTHS = re.compile(
    r"(?<![\w$.,-])(\d{1,2}|six|twelve|eighteen)\s*\+? (?:months?|mons) "
    r"(?:of )?(?:(?:related|relevant|work|professional|hands-on|prior) ){0,3}"
    r"(?:experience\b|exp\.)")
_YEARS = re.compile(
    r"(?:minimum of [a-z]+ \((\d{1,2})\) years of experience"
    r"|minimum (?:of )?[a-z]+ \((\d{1,2})\) years? of [^.;]{0,100}?experience required"
    r"|^job summary[: ]+(\d{1,2})\+ (?:yrs?|years?) (?:full[ -]?stack|back[ -]?end|front[ -]?end)\b"
    r"|experience:\s*(\d{1,2})\+? years(?=shift\b|$|[ .,])"
    r"|minimum (\d{1,2})-year experience\b"
    r"|experience (?:[\w&+#./-]+ ){1,6}\((\d{1,2})\+ years\)"
    r"|(?<![\w$.,-])(\d{1,2}) yrs\. of exp\."
    r"|경력\s*(\d{1,2})년 이상"
    r"|(?:mínimo de|pelos menos|mais de) (\d{1,2}) anos de experiência\b"
    r"|mínimo (\d{1,2}) años en desarrollo\b"
    r"|mindestens (\d{1,2}) jahre (?:berufs)?erfahrung\b)")
_RANGE = re.compile(r"\b[a-z]+ to [a-z]+ \((\d{1,2})-(\d{1,2})\) years of experience\b")
_WORDS = re.compile(r"\b([a-z]+) or more years (?:building|developing|designing) ")
_OPTIONAL = re.compile(r"\b(?:preferred|ideally|nice to have|desirable|optional|a plus|not required)\b")


# Additional software evidence reviewed against full postings. Require the
# qualification context too: "at least N years" can refer to a product or
# company, and the year in a programme name is not experience.
_SOFTWARE = re.compile(r"\b(?:software|developer|développeu(?:r|se)|programmer|dev degree)\b")
_FRENCH_SENIOR = re.compile(
    r"^développeu(?:r|se)(?: (?!ou |et |junior |confirmé )[\w-]+){0,4} séniore?(?:,|$)")
_NEW_ENGINEERS = re.compile(
    r"\bthis (?:role|position) is (?:aimed at|designed for) newly qualified "
    r"engineers (?:and engineers )?with limited professional experience\b")
_INTERN_PROGRAM = re.compile(r"\bwhat does an? ([a-z]+ degree) intern do\?")
_SOFTWARE_YEARS = re.compile(
    r"(?:任职要求|岗位要求|职位要求)[：:][^。！？]{0,80}?[，,：:]\s*(\d{1,2})\s*年及以上工作经验(?=[。；;]|$)"
    r"|\b(?:din profil|kvalifikationer|krav)[: ]+minst (\d{1,2}) års erfarenhet av \w*utveckling\b"
    r"|\bдосвіду комерційної розробки [^.;!?]{0,90}?терміном не менше (\d{1,2})(?:-х)? (?:років|роки)\b")
_ALTERNATIVE = re.compile(
    r"或者|[。；]\s*或|"
    r"\b(?:meriterande|eller minst|бажано|або не менше)\b")


def localized_title_level(title):
    """Read the original spelling before inventory grouping drops accents."""
    if _FRENCH_SENIOR.match(title) and not _UNSAFE.search(title):
        return "senior"
    return None


def _software_evidence(title, text, bands, durations):
    if not _SOFTWARE.search(title) or re.search(r"\bhardware\b", title):
        return
    if _ALTERNATIVE.search(title) or _ALTERNATIVE.search(text):
        return
    if _NEW_ENGINEERS.search(text):
        bands.add("entry")
    program = _INTERN_PROGRAM.search(text)
    if program and re.fullmatch(re.escape(program[1]) + r"(?: 20\d\d)?", title):
        bands.add("intern")
    if text.count("年及以上工作经验") > 1:
        return
    for match in _SOFTWARE_YEARS.finditer(text):
        before = text[max(0, match.start() - 80):match.start()].rsplit(".", 1)[-1]
        if _OPTIONAL.search(before) or re.search(r"优先|加分|\d+\s*年[^。]{0,20}或", match[0]):
            continue
        years = int(next(g for g in match.groups() if g))
        if 0 < years <= 20:
            durations.add((years, None, False))


def _durations(text):
    from services import jd_profile

    for pattern in (_MONTHS, _YEARS, _RANGE, _WORDS):
        for match in pattern.finditer(text):
            before = text[max(0, match.start() - 90):match.start()].rsplit(".", 1)[-1]
            after = text[match.end():match.end() + 60].split(".", 1)[0]
            if _OPTIONAL.search(before) or _OPTIONAL.search(after):
                continue
            token = next(g for g in match.groups() if g)
            number = int(token) if token.isdigit() else jd_profile._NUMBER_NAMES.get(token)
            if number is None:
                continue
            if pattern is _MONTHS:
                number = round(number / 12, 2)
            upper = int(match[2]) if pattern is _RANGE else None
            if 0 < number <= 20 and (upper is None or number < upper <= 30):
                yield number, upper, match[0].startswith("mais de ")


def read(title: str, body: str) -> Evidence:
    """Reconcile explicit statements. Preserve fractional experience in jd."""
    from services import fit_score

    text = _END.split(" ".join(body.split()), 1)[0]
    if (not text or _UNSAFE.search(title) or _UNSAFE.search(text)
            or _MIXED_PAGE.search(text) or text.count("the jobholder works as") > 1):
        return Evidence()
    bands = set()
    # A posting open to junior and above admits entry candidates.
    if re.search(r"(?:^|[•|:])\s*junior and above(?:$|\s*apply\b|[•|.])", text[:500]):
        bands.add("entry")
    for pattern in (_FIELD, _ROLE):
        for match in pattern.finditer(text):
            value = next(g for g in match.groups() if g).replace("-", " ")
            bands.add(_BANDS.get(value, value))
    for band, pattern in _OTHER_ROLES:
        if pattern.search(text):
            bands.add(band)
    for match in _RUNG.finditer(text):
        bands.add(fit_score.title_level(match[1] or match[2]))

    durations = set(_durations(text))
    _software_evidence(title, text, bands, durations)
    for years, _, _ in durations:
        bands.add(fit_score._level_from_years(years))
    if len(bands) != 1:
        return Evidence()
    level = bands.pop()
    if len(durations) == 1:
        years, upper, exclusive = durations.pop()
        # "Mais de" is a strict lower bound, not an exact minimum.
        if not exclusive:
            return Evidence(level, years, upper)
    return Evidence(level)
