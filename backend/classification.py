"""
Experience-level classification (student / junior / mid / senior) from title and description.
"""

import re


# --- Job level and required years, read from the title / description ---------

# "3+ years", "0-2 years", "1 to 3 yrs" ...
_YEARS_EN_RE = re.compile(
    r'(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*(\d{1,2})\s*\+?\s*)?(?:years?|yrs?)\b', re.I)


# "5 שנות ניסיון", "3-5 שנים"
_YEARS_HE_RE = re.compile(
    r'(\d{1,2})\s*\+?\s*(?:(?:-|–)\s*(\d{1,2})\s*)?(?:שנות|שנים|שנה)')


# --- Job level: student / junior / mid / senior --------------------------------
# A job's level is a LABEL (shown in the dashboard), decided by its title first and,
# when the title says nothing, by phrases in its description. It is not a filter and
# says nothing about years: each user filters by years with their own "years of experience"
# setting (see min_years below and my_jobs() in schema.sql).
_STUDENT_TITLE_RE = re.compile(
    r'\b(?:students?|interns?|internships?|סטודנט(?:ים|ית|ות)?|מתמחה|מתמחים|התמחות)\b', re.I)


_JUNIOR_TITLE_RE = re.compile(
    r'\b(?:junior|jr\b\.?|entry[- ]level|new\s+grads?|graduates?|early[- ]career|trainee|'
    r'ג\'וניור|ג׳וניור|זוטר(?:ה|ים|ות)?|בוגר(?:ים|ות|י)?[.\s/]*(?:ות\s+)?טרי(?:ים|ות)?)\b'
    r'|(?-i:\b(?:Engineer|Developer)\s+I(?![A-Za-z]))',
    re.I)


_MID_TITLE_RE = re.compile(
    r'\b(?:mid[- ]?level|intermediate|mid\s+(?:level\s+)?(?:engineer|developer))\b'
    r'|(?-i:\b(?:Engineer|Developer)\s+II(?![A-Za-z]))',
    re.I)


_SENIOR_TITLE_RE = re.compile(
    r'\b(?:senior|sr\b\.?|lead|leader|team\s+lead|principal|staff|architect|manager|management|'
    r'director|head\s+of|vp|chief|בכיר(?:ה)?|ראש\s+צוות|מוביל(?:ה)?|מנהל(?:ת)?|סמנכ"ל)\b'
    r'|(?-i:\b(?:Engineer|Developer)\s+(?:III|IV)(?![A-Za-z]))',
    re.I)


# Description phrases, used only when the title doesn't say. "team lead" is deliberately
# absent: descriptions mention the lead you will work WITH.
_SENIOR_DESC_RE = re.compile(
    r'\b(?:principal\s+(?:software\s+)?(?:engineer|developer)|'
    r'staff\s+(?:software\s+)?(?:engineer|developer)|(?:engineer|developer)\s+(?:iii|iv))\b', re.I)


_MID_DESC_RE = re.compile(
    r'\b(?:mid[- ]?level|intermediate[- ]level)\b|(?-i:\b(?:Engineer|Developer)\s+II(?![A-Za-z]))', re.I)


_JUNIOR_RE = re.compile(
    r'\b(?:entry[- ]level|new\s+grads?|recent\s+graduates?|fresh\s+graduates?|'
    r'graduate\s+(?:program|role|position|engineer|developer)|early[- ]career|trainee|'
    r'no\s+(?:prior\s+|previous\s+)?experience\s+(?:is\s+)?(?:required|needed|necessary))\b'
    # NOT a bare "בוגר": "בוגר.ת תואר ראשון" is an ordinary degree requirement, not entry level
    r'|ללא\s+ניסיון|ללא\s+צורך\s+בניסיון|בוגר(?:ים|ות|י)?[.\s/]*(?:ות\s+)?טרי(?:ים|ות)?|בתחילת\s+דרכ'
    r'|\b(?-i:(?:Engineer|Developer)\s+I(?![A-Za-z]))',  # case-sensitive on purpose: "Engineer I", not "engineer i will"
    re.I)


LEVELS = ("student", "junior", "mid", "senior", "unknown")


def _extract_experience_years(text: str) -> list[tuple[int, int | None]]:
    """(low, high) of every 'N years' / 'N-M years' mention that is about experience;
    high is None for a single number or an 'N+' form."""
    found = []
    for rx in (_YEARS_EN_RE, _YEARS_HE_RE):
        for m in rx.finditer(text):
            # "experience" usually follows: "3+ years of non-internship professional
            # software development experience" is 62 chars after "years"
            window = text[max(0, m.start() - 60): m.end() + 110].lower()
            if "experience" in window or "ניסיון" in window:
                found.append((int(m.group(1)), int(m.group(2)) if m.group(2) else None))
    if re.search(r'שנתיים', text) and "ניסיון" in text:
        found.append((2, None))
    return found


def level_from_title(title: str) -> str:
    """'student' | 'junior' | 'senior' | 'mid' | 'unknown', from the title alone."""
    for level, rx in (("student", _STUDENT_TITLE_RE), ("junior", _JUNIOR_TITLE_RE),
                      ("senior", _SENIOR_TITLE_RE), ("mid", _MID_TITLE_RE)):
        if rx.search(title or ""):
            return level
    return "unknown"


def classify_job(title: str, description: str = "") -> dict:
    """
    {"level": ..., "min_years": int | None, "max_years": int | None} for one job.

    level: the title decides; if it says nothing, phrases in the description do
    (entry level / mid-level / principal engineer ...), else 'unknown'.
    min_years / max_years: the experience range the description asks for. The strictest
    mention wins ("3-5 years Python, 1 year SQL" -> 3..5); max_years is None for an
    open-ended "3+" or a single number, and both are None when the description names none
    (or there is no description). Nothing here rejects a job: each user's own
    experience setting is compared with this range (my_jobs() in schema.sql).
    """
    level = level_from_title(title)
    years = _extract_experience_years(f"{title}\n{description or ''}") if description else []
    if level == "unknown" and description:
        for lv, rx in (("junior", _JUNIOR_RE), ("mid", _MID_DESC_RE), ("senior", _SENIOR_DESC_RE)):
            if rx.search(description):
                level = lv
                break
    min_years = max_years = None
    if years:
        # strictest mention = the highest minimum; on a tie the wider (open-ended) one
        low, high = max(years, key=lambda y: (y[0], 10**6 if y[1] is None else y[1]))
        min_years = min(low, 30)
        max_years = None if high is None else min(high, 30)
    return {"level": level, "min_years": min_years, "max_years": max_years}
