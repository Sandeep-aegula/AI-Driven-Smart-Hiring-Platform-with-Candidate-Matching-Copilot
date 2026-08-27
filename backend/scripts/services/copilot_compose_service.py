"""Composition requests for the AI Copilot.

Retrieval and composition pull in opposite directions. The RAG path is told to
answer only from the records and never to invent anything, which is right for
"who applied to the Backend role?" and exactly wrong for "write a job
description for a Data Analyst" -- asked to write one, the copilot listed the
jobs already on file instead, because listing records was the only thing it was
allowed to do.

So a compose request is detected before retrieval runs and handled here. Where
the role already exists as a job, the factual half of the description is built
from that record rather than written by the model, so the department, location,
experience band and skills in the output are the real ones.
"""
from __future__ import annotations

import logging
import re

from backend.database.data_store import data_store
from backend.scripts.services.ai_candidate_service import _call_ollama

logger = logging.getLogger(__name__)

_COMPOSE_VERBS = r"(?:write|draft|generate|create|compose|prepare|make|build|give\s+me|need)"
# jo[bd] rather than job: "jod description" is a common enough typo that a
# request spelled that way should still be recognised.
_JD_NOUNS = (r"(?:jo[bd]\s+descriptions?|jo[bd]\s+desc|jd|jo[bd]\s+posting|jo[bd]\s+ad|"
             r"jo[bd]\s+advert|role\s+description|jo[bd]\s+spec)(?![a-z])")

# "write a jd for data analyst" and "write a data analyst job description" are
# the same request; the role sits on either side of the noun.
_JD_REQUEST_RE = re.compile(rf"{_COMPOSE_VERBS}\b[^.?!]{{0,40}}?\b{_JD_NOUNS}\b", re.IGNORECASE)
_ROLE_AFTER_RE = re.compile(
    rf"{_JD_NOUNS}\s*(?:for|of|on)?\s*(?:the\s+)?(?:role|position|job|post)?\s*"
    r"(?:of|for|named|called|titled)?\s*[:\-]?\s*(.+)$",
    re.IGNORECASE,
)
_ROLE_BEFORE_RE = re.compile(
    rf"{_COMPOSE_VERBS}\s+(?:me\s+)?(?:a|an|the)?\s*(.+?)\s+{_JD_NOUNS}",
    re.IGNORECASE,
)
_ROLE_ARTICLE_RE = re.compile(r"^(?:a|an|the|our|new)\s+", re.IGNORECASE)
_ROLE_NOISE_RE = re.compile(r"^(?:role|position|job|post|opening|vacancy)\s+(?:of|for)\s+", re.IGNORECASE)
_ROLE_TAIL_RE = re.compile(r"\s+(?:role|position|job|post|opening|vacancy|profile)$", re.IGNORECASE)


def jd_request(message: str) -> str | None:
    """The role a job-description request is for.

    Returns the role name, an empty string when a description was asked for
    without naming a role, or None when this is not a compose request at all.
    """
    text = (message or "").strip()
    if not text or not _JD_REQUEST_RE.search(text):
        return None

    role = ""
    after = _ROLE_AFTER_RE.search(text)
    if after:
        role = after.group(1)
    if not role.strip():
        before = _ROLE_BEFORE_RE.search(text)
        if before:
            role = before.group(1)

    role = role.strip(" \t.?!,:;\"'")
    role = _ROLE_NOISE_RE.sub("", role)
    role = _ROLE_ARTICLE_RE.sub("", role)
    role = _ROLE_TAIL_RE.sub("", role).strip()
    # "write a job description" on its own leaves an article behind.
    if role.lower() in {"a", "an", "the", "new", "this", "that", ""}:
        return ""
    return role


# Words that appear in half the titles on any careers page. Matching on one of
# these alone made "DevOps Engineer" resolve to the Backend Engineer posting and
# come back describing FastAPI work.
_GENERIC_TITLE_WORDS = frozenset({
    "senior", "junior", "lead", "principal", "staff", "associate", "assistant",
    "engineer", "engineering", "developer", "development", "analyst", "manager",
    "specialist", "consultant", "executive", "officer", "architect", "designer",
    "intern", "trainee", "head", "director", "coordinator", "administrator",
})


def _title_words(text: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9+#.]+", (text or "").lower()) if len(w) > 2}


async def _matching_job(role: str) -> dict | None:
    """The job on file whose title matches the requested role, or None."""
    wanted = " ".join(role.lower().split())
    if not wanted:
        return None
    try:
        jobs = await data_store.list_jobs()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Compose: jobs unavailable (%s)", exc)
        return None

    wanted_words = _title_words(wanted)
    wanted_distinct = wanted_words - _GENERIC_TITLE_WORDS

    best, best_score = None, 0
    for job in jobs:
        title = " ".join(str(job.get("title") or "").lower().split())
        if not title:
            continue
        if title == wanted:
            return job
        title_words = _title_words(title)
        title_distinct = title_words - _GENERIC_TITLE_WORDS

        # When both titles name something specific ("devops", "backend"), that
        # is what has to agree; the shared job-family word is not enough.
        if wanted_distinct and title_distinct:
            if not (wanted_distinct & title_distinct):
                continue
            score = len(wanted_distinct & title_distinct) * 3
        else:
            overlap = wanted_words & title_words
            if not overlap:
                continue
            score = len(overlap)

        score += 1 if (wanted in title or title in wanted) else 0
        if score > best_score:
            best, best_score = job, score
    return best


def _bullets(value, limit: int = 8) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v or "").strip()][:limit]
    text = str(value or "").strip()
    return [text] if text else []


def _skill_names(skills) -> list[str]:
    out = []
    for skill in skills or []:
        name = skill.get("name") if isinstance(skill, dict) else str(skill)
        if name and str(name).strip():
            out.append(str(name).strip())
    return out


async def _opening_paragraph(role: str, job: dict | None) -> str:
    """The one prose paragraph the model is trusted to write."""
    if job:
        context = (
            f"Role: {job.get('title')}\n"
            f"Department: {job.get('department') or 'not recorded'}\n"
            f"Work mode: {job.get('work_mode') or job.get('location') or 'not recorded'}\n"
            f"Existing summary: {job.get('description') or 'none on file'}\n"
            f"Key skills: {', '.join(_skill_names(job.get('required_skills') or job.get('skills'))[:8]) or 'not recorded'}"
        )
    else:
        context = f"Role: {role}\nThis role is not yet on file, so write from the title alone."

    prompt = (
        "You are an experienced recruiter writing the opening of a job advert.\n\n"
        f"{context}\n\n"
        "Write ONE paragraph of 2 to 3 sentences introducing this role to a candidate: "
        "what the person will work on and why the role matters. Write in English, in "
        "plain professional prose. Do not use bullet points, headings, markdown or "
        "quotation marks. Do not invent a company name, a salary, or a location. "
        "Return only the paragraph."
    )
    try:
        text = await _call_ollama(prompt, json_format=False, num_predict=220)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Compose: opening paragraph failed (%s)", exc)
        text = ""

    if not isinstance(text, str) or not text.strip() or text.startswith("[AI Unavailable"):
        title = (job or {}).get("title") or role
        dept = (job or {}).get("department")
        where = f" in the {dept} team" if dept else ""
        return (f"We are hiring a {title}{where}. You will own the day-to-day delivery of "
                "this role's core responsibilities and work closely with the wider team to "
                "ship work that matters.")
    # The model sometimes wraps the paragraph in quotes or a stray heading.
    cleaned = " ".join(text.strip().strip('"').strip("*").split())
    return cleaned


async def _generated_sections(role: str) -> dict:
    """Responsibilities and requirements for a role with no job record."""
    prompt = (
        f"You are an experienced recruiter. For the role \"{role}\", list the "
        "responsibilities and the requirements a real job advert would carry.\n\n"
        "Respond with valid JSON only, no markdown and no commentary:\n"
        '{"responsibilities": ["...", "..."], "requirements": ["...", "..."], '
        '"preferred_skills": ["...", "..."]}\n\n'
        "Give 5 responsibilities, 5 requirements and 3 preferred skills. Each one a "
        "single short sentence in English."
    )
    try:
        data = await _call_ollama(prompt, json_format=True, num_predict=600)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Compose: sections failed (%s)", exc)
        return {}
    return data if isinstance(data, dict) and "error" not in data else {}


def _render(title: str, opening: str, facts: list[tuple[str, str]],
            sections: list[tuple[str, list[str]]], footer: str) -> str:
    parts = [f"## {title}", ""]
    if facts:
        parts.append(" | ".join(f"**{label}:** {value}" for label, value in facts))
        parts.append("")
    parts.append(opening)
    for heading, items in sections:
        if not items:
            continue
        parts.append("")
        parts.append(f"**{heading}**")
        parts.extend(f"- {item}" for item in items)
    if footer:
        parts.append("")
        parts.append(footer)
    return "\n".join(parts)


async def compose_job_description(role: str) -> str:
    """A job description for ``role``, grounded in the job record if there is one."""
    if not role:
        return ("Which role should the job description be for? Tell me the title — "
                "for example *\"write a job description for a Data Analyst\"* — and I'll "
                "draft it here.")

    job = await _matching_job(role)
    opening = await _opening_paragraph(role, job)

    if job:
        facts = []
        if job.get("department"):
            facts.append(("Department", str(job["department"])))
        if job.get("work_mode") or job.get("location"):
            facts.append(("Work mode", str(job.get("work_mode") or job.get("location"))))
        exp_min, exp_max = job.get("experience_min"), job.get("experience_max")
        if exp_min or exp_max:
            facts.append(("Experience", f"{exp_min or 0}-{exp_max or exp_min or 0} years"))
        if job.get("employment_type"):
            facts.append(("Type", str(job["employment_type"])))
        if job.get("openings"):
            facts.append(("Openings", str(job["openings"])))

        required = _bullets(job.get("requirements"))
        # Only add the skills line for skills the requirements do not already
        # name, so a posting that lists "SQL" as a requirement does not get a
        # second bullet saying "Working knowledge of SQL".
        covered = " ".join(required).lower()
        skills = [s for s in _skill_names(job.get("required_skills") or job.get("skills"))
                  if s.lower() not in covered]
        if skills:
            required = required + [f"Working knowledge of {', '.join(skills[:8])}"]

        sections = [
            ("What you will do", _bullets(job.get("responsibilities"))),
            ("What we are looking for", required),
            ("Nice to have", _skill_names(job.get("preferred_skills"))),
            ("What we offer", _bullets(job.get("benefits"), limit=6)),
        ]
        footer = (f"_Drafted from the **{job.get('title')}** posting already on file "
                  f"(job {job.get('id')}). Edit and publish it from the Jobs page._")
        return _render(str(job.get("title") or role), opening, facts, sections, footer)

    # No such role on file — the model supplies the sections.
    generated = await _generated_sections(role)
    sections = [
        ("What you will do", _bullets(generated.get("responsibilities"))),
        ("What we are looking for", _bullets(generated.get("requirements"))),
        ("Nice to have", _bullets(generated.get("preferred_skills"), limit=5)),
    ]
    if not any(items for _, items in sections):
        return (f"I couldn't draft the {role} description — the AI service did not respond. "
                "Try again, or create the role on the **Jobs** page and use **Generate with AI** there.")
    footer = (f"_There is no **{role}** posting on file yet, so this is a fresh draft. "
              "Create it on the Jobs page to save it._")
    return _render(role.title(), opening, [], sections, footer)
