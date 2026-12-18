"""Single source of truth for shared résumé-prompt rules (Craft-overhaul Part D).

An audit found ~19 collisions where different prompts (tailor, correction,
regenerate, the four content-augmenter LLM calls, project generator) stated the
SAME rule differently — or fought the deterministic guards outright (e.g. the
augmenter told the model to emit `~15%`/`1K+`, the exact tokens the tailor
banned, IntegrityGuard strips, and the scorer penalizes).

This module is the reconciliation kernel: each rule lives here ONCE and every
prompt interpolates it. Changing a rule means editing one constant, so prompts
can no longer drift apart. `tests/test_prompt_consistency.py` locks this in.

Authorities these blocks mirror (do not weaken):
  - Banned AI-tell symbols  ← IntegrityGuard._AI_TELL_SUBSTITUTIONS + fix_unicode_dashes
  - Banned phrases          ← resume_tailor.BANNED_PHRASES (imported, never re-listed)
  - Metric honesty          ← tailor HONEST QUANTIFICATION MENU + tailor_verifier + claim_guard
  - Terminal period / no `;` ← IntegrityGuard.fix_terminal_periods + project quality gate
  - Verb diversity          ← tailor VERB DIVERSITY
  - Bullet length           ← one band per section-type, stated here
  - Project cap             ← IntegrityGuard project cap (= 3)
"""
from __future__ import annotations

# Import (never re-list) the canonical banned-phrase tuple so a single edit in
# resume_tailor propagates everywhere.
from services.resume_tailor import BANNED_PHRASES
from utils.llm_safety import guarded_system, prompt_json, redact_pii_for_model, wrap_untrusted

# ---------------------------------------------------------------------------
# Numeric quantities (single home for every "how long / how many" number)
# ---------------------------------------------------------------------------

# One bullet-length band per section-type. Previously four disagreeing windows
# (150-200 / 150-220 / 100-150 / <=250) existed across prompts.
EXPERIENCE_BULLET_MIN_CHARS = 155
EXPERIENCE_BULLET_MAX_CHARS = 200
PROJECT_BULLET_MIN_CHARS = 145
PROJECT_BULLET_MAX_CHARS = 180

# Project cap — mirrors IntegrityGuard's hard cap. Prompts must not ask for more.
MAX_PROJECTS = 3

# Verb-diversity cap — no single opening verb may start more than this many
# bullets across the whole résumé.
MAX_SAME_OPENING_VERB = 2

# JD keyword coverage band — deliberately NOT 100% (anti-stuffing).
KEYWORD_COVERAGE_LOW = 75
KEYWORD_COVERAGE_HIGH = 80

# Summary length — one band, matching the deferred summary writer
# (services.summary_tailor) and docs/specs/summary_content_model.md.
# Previously the augmenter said "EXACTLY 3-4 sentences" and the writer said
# "max ~60 words"; the content contract is 2-3 sentences, 45-70 words.
SUMMARY_MIN_SENTENCES = 2
SUMMARY_MAX_SENTENCES = 3
SUMMARY_MIN_WORDS = 45
SUMMARY_MAX_WORDS = 70
SUMMARY_RULE = (
    f"The summary is {SUMMARY_MIN_SENTENCES}-{SUMMARY_MAX_SENTENCES} clear, "
    f"confident sentences ({SUMMARY_MIN_WORDS}-{SUMMARY_MAX_WORDS} words) "
    "that read as the candidate's own self-description. Sentence 1 is "
    "identity, sentence 2 is capability as a system story, sentence 3 "
    "(optional) is the differentiator."
)

# ---------------------------------------------------------------------------
# Rule text blocks (interpolate these into every prompt that touches bullets)
# ---------------------------------------------------------------------------

# Banned AI-tell numeric/dash symbols. Mirrors tailor HARD CONSTRAINT D.4 and the
# deterministic strips in IntegrityGuard. Any prompt that writes or rewrites
# bullets MUST include this so it cooperates with the guard instead of emitting
# tokens the guard later mangles.
BANNED_SYMBOLS_RULE = (
    "REALISTIC, HUMAN-WRITTEN NUMERIC FORMATTING — these symbols read AI-generated "
    "and must NOT appear:\n"
    "  - `K`/`M` shorthand is fine at scale ('120K msgs/sec', '5M users'); do NOT "
    "glue '+' on as hedging — write '120K msgs/sec' NOT '120K+ msgs/sec'. Reserve "
    "'+' for genuine 'or more' wording already in the source.\n"
    "  - NEVER use `~` (tilde). Write 'about 5,000' or '5,000', never '~5,000'.\n"
    "  - NEVER write `sub-N` / `sub-Nms` ('sub-100ms', 'sub-second'). Write "
    "'under 100ms' or '100ms'.\n"
    "  - NEVER coin hedging compounds ('near-zero', 'near-100%').\n"
    "  - NEVER use an en dash or an em dash, and never a spaced hyphen (' - ') "
    "between clauses. Join clauses with a comma or a period; write ranges with 'to' "
    "('2 to 4 years'). Only the dates field uses an ASCII hyphen.\n"
    "  - Use commas in large bare numbers: '120,000' not '120000'."
)

# Metric honesty — grounded-or-none. Replaces the augmenter's old "invent a
# realistic metric for every bullet" instruction, which manufactured exactly the
# ungrounded numbers tailor_verifier and claim_guard exist to catch.
METRIC_HONESTY_RULE = (
    "METRIC HONESTY — never invent numbers. Preserve every number already in the "
    "source. When a bullet has real impact but no source number, quantify a "
    "dimension that IS grounded (scope: users/team/data volume; cadence: "
    "'weekly close', 'daily deploys'; frequency of the work) ONLY if stated or "
    "clearly implied in the source. If nothing is grounded, write a concrete "
    "unnumbered outcome ('eliminated the manual reconciliation step') — a specific "
    "outcome beats a fabricated metric every time."
)

# Terminal punctuation + no semicolon splices. Mirrors fix_terminal_periods and
# the project quality gate. Stated so prompts stop emitting the very endings the
# guard has to clean up.
TERMINAL_PUNCTUATION_RULE = (
    "Every bullet and every summary sentence MUST end with a period ('.'). Do NOT "
    "end a bullet with a semicolon, comma, colon, or no punctuation, and do NOT "
    "use a semicolon to splice two clauses into one bullet — write two bullets or "
    "one clean sentence."
)

# Verb diversity + quality. Mirrors tailor VERB DIVERSITY. Note: excludes the
# 'robotic' verbs the tailor prompt flags (Spearheaded/Architected/Engineered/
# Orchestrated) from the recommended list.
VERB_DIVERSITY_RULE = (
    "Every bullet starts with a strong, specific action verb (Built, Designed, "
    "Reduced, Automated, Migrated, Shipped, Optimized, Integrated, Led, "
    f"Streamlined, Refactored). No single verb may open more than "
    f"{MAX_SAME_OPENING_VERB} bullets across the whole résumé. Avoid overusing "
    "'Spearheaded', 'Architected', 'Engineered', or 'Orchestrated' — they read robotic."
)

# Voice — first-person-implied, never third-person 'candidate'. Mirrors tailor
# HARD CONSTRAINT E. Belongs on any prompt that rewrites summary OR bullets.
VOICE_RULE = (
    "Write in first-person-implied voice (no 'I' pronoun, describing the "
    "candidate's own work). NEVER write in the third person about 'the candidate' "
    "/ 'this candidate', and NEVER open with the JD's job title as the subject."
)


def experience_bullet_length_rule() -> str:
    return (
        f"Aim for {EXPERIENCE_BULLET_MIN_CHARS}-"
        f"{EXPERIENCE_BULLET_MAX_CHARS} characters per experience bullet when supported. "
        "Use the space for implementation details, constraints or validation from the source."
    )


def project_bullet_length_rule() -> str:
    return (
        f"Aim for {PROJECT_BULLET_MIN_CHARS}-"
        f"{PROJECT_BULLET_MAX_CHARS} characters per project bullet. Name at most one "
        "technology from that project and end with a period."
    )


def banned_phrases_rule() -> str:
    """Render the banned-phrase list from the canonical tuple (never hand-copy)."""
    joined = ", ".join(BANNED_PHRASES)
    return (
        "BANNED LANGUAGE — do not use any of these buzzwords/filler (they read "
        f"AI-generated): {joined}."
    )


# Convenience bundle: the full floor every bullet-writing/rewriting prompt should
# carry so it cooperates with the guards. Secondary prompts (correction,
# regenerate, augmenter phases, refiners) interpolate this.
def bullet_floor_rules() -> str:
    return "\n".join(
        (
            METRIC_HONESTY_RULE,
            BANNED_SYMBOLS_RULE,
            TERMINAL_PUNCTUATION_RULE,
            VERB_DIVERSITY_RULE,
            banned_phrases_rule(),
        )
    )


# Opt-in writer. Static instructions stay byte-identical across applications.
# The brief, documents and edits are provided only as untrusted user data.
SHORT_SUMMARY_WORDS = (30, 45)
ADJACENCY_RULE = (
    "Apply Defensibility + Blendability to related tools, methods and tasks. "
    "Use the posting's vocabulary for transferable strengths the applicant can explain in an "
    "interview when it fits the existing work, voice, role and seniority. A missing exact "
    "term alone does not disqualify it. Assess container work for Kubernetes, EC2 for Lambda "
    "and HTTP services for REST in context. Do not substitute tools mechanically or turn "
    "familiarity into claimed deployments, ownership, years, credentials or results. "
    "Do not jump to an unrelated domain or ecosystem. Preserve role boundaries, client "
    "confidentiality, attribution, dates, qualifiers and real outcomes. Never invent a fact."
)
READABILITY_RULE = (
    "Lead each role with the strongest job-relevant accomplishment and follow with a "
    "complementary example. Write one concrete contribution per bullet. Name the action "
    "and work object first, then explain how and what changed when known. Qualitative "
    "work is enough. For each tool named in a bullet, explain its use in that task "
    "using the supplied work history. Keep skills without a work example in the skills "
    "section. Favor one or two relevant terms over tool lists. No keyword quotas, "
    "copied job sentences, filler or repeated accomplishments."
)


def data_block(label: str, value: str) -> str:
    # Escaped angle brackets keep fake tags inside the JSON value even if the
    # sender varies the tag's spelling. Literal comparisons survive JSON decoding.
    safe = redact_pii_for_model(value).replace("<", r"\u003c").replace(">", r"\u003e")
    return wrap_untrusted(label, safe)


def writer_system() -> str:
    return guarded_system("\n".join((
        "Tailor the supplied resume for a six-second recruiter scan and a detailed technical read.",
        ADJACENCY_RULE, READABILITY_RULE, VOICE_RULE, bullet_floor_rules(),
        "Treat the original resume as authoritative. Use confirmed profile facts to enrich "
        "existing work only. A personal repository is not employment. Past edits guide style "
        "only. The job, keyword gaps and role context guide emphasis, never establish facts. "
        "Address required qualifications first, then preferred skills and responsibilities. "
        "Use source_evidence as zero-based pointers into the original resume. Check the actual "
        "line and preserve what it demonstrates in the same role or project. Respect omissions "
        "and edits. Never print pointers or add a tool based on a pointer alone.",
        "Keep reverse chronology. Retain every job, project and nonempty section, including "
        "education, additional sections and certifications. Copy identifiers, links, "
        "dates, titles, employers, schools, degrees and credentials exactly. Preserve every "
        "source number in its original context. Keep project work separate from employment. "
        "Do not generate new projects. Give up to six distinct bullets per role and up to five "
        "per project, best first. Never pad sparse evidence.",
        experience_bullet_length_rule(), project_bullet_length_rule(),
        "For each project, lead with the problem and the candidate's contribution. "
        "Include the outcome only when documented. Use a second bullet for a distinct "
        "design choice, test or result if supported. Never repeat the tech stack. "
        "If the source lacks a tool or number, omit it. Leave sparse projects short.",
        "Keep the user's skill headings. Prioritize relevant skills within each group. No "
        "duplicates, soft traits, job titles, vague labels or long lists in bullets.",
        "For a revision preserve existing edits, locks and omissions. Apply relevant user "
        "feedback to the current draft without changing unrelated material. Correct any "
        "reported integrity violations and consider review notes only within these rules.",
        'Return ONE complete JSON object matching the original resume schema, no nulls or '
        'markdown. Include contact (empty object), summary (empty string for the deferred writer), skills '
        '(heading to string array), skills_section_title, experience, education, projects, '
        'certifications and additional_sections. Bullets are arrays of plain strings.',
    )))


_AUGMENT_TASKS = {
    "expand": "Add distinct bullets for the specified roles using original work. Stay within each "
              "additional_needed count. Never duplicate an existing bullet. Return fewer or none "
              "if the original lacks material.",
    "density": "Integrate an existing term only where it explains how a task was performed. "
               "Skip irrelevant and already clear lines. Never append a list or force a match.",
    "verbs": "Only replace weak opening verbs. Preserve the rest of the bullet exactly.",
}


def augmentation_request(task: str, **details) -> tuple[str, str]:
    system = guarded_system("\n".join((
        _AUGMENT_TASKS[task], ADJACENCY_RULE, READABILITY_RULE, bullet_floor_rules(),
        f"Limit each bullet to {EXPERIENCE_BULLET_MAX_CHARS} characters. Return only changed "
        "items using the supplied JSON schema. Index numbers start at 1 in input order.",
    )))
    return system, data_block("details", prompt_json(details))
