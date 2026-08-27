"""Exact answers for the questions the copilot is asked most.

A 1B model handed twenty rows and asked "how many?" will guess, restate the
rows, garble a name, and finish with a total that does not match its own list.
That is not a prompting problem -- counting, filtering by date and reading a
field off a record are things code does correctly every time and a small model
does not.

So the frequent question shapes are answered here, from the database, with the
numbers computed rather than generated. Anything this module does not
recognise returns None and goes to the model as before.
"""
from __future__ import annotations

import logging
import re
from datetime import date

from backend.database.data_store import data_store
from backend.scripts.services.context_retrieval_service import _timeframe_window

logger = logging.getLogger(__name__)

_MAX_ROWS = 25

# Words that appear in half the job titles anywhere, so they cannot identify a
# role on their own.
_GENERIC_TITLE_WORDS = frozenset({
    "senior", "junior", "lead", "principal", "staff", "associate", "assistant",
    "engineer", "engineering", "developer", "development", "analyst", "manager",
    "specialist", "consultant", "executive", "officer", "architect", "designer",
    "intern", "trainee", "head", "director", "coordinator", "administrator",
    "role", "roles", "position", "positions", "job", "jobs", "opening", "openings",
})

_OPEN_JOB_STATUSES = {"active", "published", "open"}


def _words(text: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9+#.]+", (text or "").lower()) if len(w) > 2}


def _fmt(value, fallback: str = "not recorded") -> str:
    text = str(value).strip() if value is not None else ""
    return text or fallback


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _more(rows: list, shown: int) -> str:
    left = len(rows) - shown
    return f"\n\n_...and {left} more._" if left > 0 else ""


def _scope_phrase(label: str) -> str:
    """"in the rest of this week", but "today" rather than "in today"."""
    if label.lower().startswith(("today", "tomorrow", "the day after")):
        return label
    return f"in {label}"


# --------------------------------------------------------------------------
# entity resolution
# --------------------------------------------------------------------------

def _find_candidate(question: str, candidates: list[dict]) -> dict | None:
    """The candidate named in the question, if exactly one is named."""
    text = " " + (question or "").lower() + " "
    matches = []
    for cand in candidates:
        name = str(cand.get("name") or "").strip().lower()
        if not name:
            continue
        if name in text:
            matches.append((len(name), cand))
            continue
        # A distinctive single name ("Ananya", "Pillai") is enough as long as
        # it is not shared with another candidate.
        parts = [p for p in re.split(r"\s+", name) if len(p) > 2]
        for part in parts:
            if re.search(rf"(?<![a-z]){re.escape(part)}(?![a-z])", text):
                matches.append((len(part), cand))
                break
    if not matches:
        return None
    matches.sort(key=lambda m: m[0], reverse=True)
    best_len = matches[0][0]
    top = [c for length, c in matches if length == best_len]
    return top[0] if len(top) == 1 else matches[0][1]


def _find_job(question: str, jobs: list[dict]) -> dict | None:
    """The job named in the question, matched on its distinctive title words."""
    text = (question or "").lower()
    asked = _words(text)
    asked_distinct = asked - _GENERIC_TITLE_WORDS

    best, best_score = None, 0
    for job in jobs:
        title = str(job.get("title") or "").lower()
        if not title:
            continue
        if title in text:
            return job
        title_words = _words(title)
        title_distinct = title_words - _GENERIC_TITLE_WORDS
        if not title_distinct:
            continue
        shared = asked_distinct & title_distinct
        if not shared:
            continue
        if len(shared) > best_score:
            best, best_score = job, len(shared)
    return best


# --------------------------------------------------------------------------
# shared record helpers
# --------------------------------------------------------------------------

async def _jobs() -> list[dict]:
    try:
        return await data_store.list_jobs()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Copilot answer: jobs unavailable (%s)", exc)
        return []


async def _candidates() -> list[dict]:
    try:
        return await data_store.list_candidates(limit=500)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Copilot answer: candidates unavailable (%s)", exc)
        return []


async def _interviews() -> list[dict]:
    try:
        return await data_store.list_interviews()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Copilot answer: interviews unavailable (%s)", exc)
        return []


async def _employees() -> list[dict]:
    try:
        return await data_store.list_employees(limit=500)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Copilot answer: employees unavailable (%s)", exc)
        return []


async def _applications() -> list[dict]:
    try:
        return await data_store.list_applications()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Copilot answer: applications unavailable (%s)", exc)
        return []


def _interview_line(iv: dict, names: dict, titles: dict, today: str) -> str:
    who = names.get(iv.get("candidate_id"), f"candidate {iv.get('candidate_id')}")
    role = titles.get(iv.get("job_id"), "no linked job")
    when = f"{_fmt(iv.get('date'))} {_fmt(iv.get('time'), '')}".strip()
    tag = "upcoming" if str(iv.get("date") or "") >= today else "past"
    line = (f"- **{who}** — {_fmt(iv.get('round'), 'round not named')} for {role} — "
            f"{when} ({tag}) — {_fmt(iv.get('type'))} via {_fmt(iv.get('meeting_platform'))} — "
            f"interviewer: {_fmt(iv.get('recruiter_name'))} — status: {_fmt(iv.get('status'))}")
    decision = str(iv.get("decision") or "").strip()
    if decision:
        line += f" — decision: {decision}"
    return line


def _candidate_line(cand: dict) -> str:
    return (f"- **{_fmt(cand.get('name'))}** — match {cand.get('match_score', 0)}% — "
            f"status: {_fmt(cand.get('status'))} — "
            f"{_fmt(cand.get('current_title'), 'role not recorded')} at "
            f"{_fmt(cand.get('current_company'), 'no current employer')} — "
            f"{cand.get('years_experience', 0)} yrs — {_fmt(cand.get('location'))}")


# --------------------------------------------------------------------------
# 1. counts
# --------------------------------------------------------------------------

_COUNT_RE = re.compile(r"\b(?:how\s+many|number\s+of|count\s+of|total\s+(?:number\s+of\s+)?)\b",
                       re.IGNORECASE)

_STATUS_FILTERS = (
    (("shortlist",), "Shortlisted"),
    (("reject",), "Rejected"),
    (("hired", "hire "), "Hired"),
    (("selected",), "Selected"),
    (("approved",), "Approved"),
    (("interview scheduled", "in interview"), "Interview Scheduled"),
    (("screening",), "Screening"),
    (("applied", "new "), "Applied"),
)


def _status_filter(question: str) -> str | None:
    text = " " + question.lower() + " "
    for keywords, label in _STATUS_FILTERS:
        if any(k in text for k in keywords):
            return label
    return None


async def _count_answer(question: str) -> str | None:
    if not _COUNT_RE.search(question):
        return None
    text = question.lower()

    if re.search(r"\binterview", text):
        interviews = await _interviews()
        candidates = await _candidates()
        names = {c.get("id"): c.get("name") for c in candidates}
        jobs = await _jobs()
        titles = {j.get("id"): j.get("title") for j in jobs}
        today = date.today().isoformat()

        cand = _find_candidate(question, candidates)
        if cand:
            rows = [i for i in interviews if i.get("candidate_id") == cand.get("id")]
            upcoming = [i for i in rows if str(i.get("date") or "") >= today]
            if not rows:
                return f"**{cand.get('name')}** has no interviews on record."
            body = "\n".join(_interview_line(i, names, titles, today)
                             for i in sorted(rows, key=lambda i: str(i.get("date") or "")))
            return (f"**{cand.get('name')}** has {_plural(len(rows), 'interview')} on record "
                    f"({len(upcoming)} still upcoming):\n\n{body}")

        window = _timeframe_window(text, date.today())
        rows = interviews
        scope = "in total"
        if window:
            start, end, label = window
            rows = [i for i in rows if start.isoformat() <= str(i.get("date") or "") <= end.isoformat()]
            scope = _scope_phrase(label)
        elif "upcoming" in text or "scheduled" in text:
            rows = [i for i in rows if str(i.get("date") or "") >= today]
            scope = "still upcoming"
        elif "past" in text or "completed" in text:
            rows = [i for i in rows if str(i.get("date") or "") < today]
            scope = "already held"
        if not rows:
            return f"There are no interviews {scope}."
        rows.sort(key=lambda i: (str(i.get("date") or ""), str(i.get("time") or "")))
        body = "\n".join(_interview_line(i, names, titles, today) for i in rows[:_MAX_ROWS])
        return f"There are **{_plural(len(rows), 'interview')}** {scope}:\n\n{body}{_more(rows, _MAX_ROWS)}"

    if re.search(r"\b(?:candidate|applicant)", text):
        candidates = await _candidates()
        jobs = await _jobs()
        job = _find_job(question, jobs)
        if job:
            apps = await _applications()
            ids = {a.get("candidate_id") for a in apps if a.get("job_id") == job.get("id")}
            rows = [c for c in candidates if c.get("id") in ids]
            if not rows:
                return f"No candidates have applied to **{job.get('title')}** yet."
            rows.sort(key=lambda c: c.get("match_score") or 0, reverse=True)
            body = "\n".join(_candidate_line(c) for c in rows[:_MAX_ROWS])
            return (f"**{_plural(len(rows), 'candidate')}** applied to "
                    f"**{job.get('title')}**:\n\n{body}{_more(rows, _MAX_ROWS)}")

        wanted = _status_filter(question)
        rows = ([c for c in candidates if str(c.get("status") or "").lower() == wanted.lower()]
                if wanted else candidates)
        if wanted:
            if not rows:
                return f"No candidates are currently **{wanted}**."
            body = "\n".join(_candidate_line(c) for c in rows[:_MAX_ROWS])
            return (f"**{_plural(len(rows), 'candidate')}** {'is' if len(rows) == 1 else 'are'} "
                    f"**{wanted}**:\n\n{body}{_more(rows, _MAX_ROWS)}")
        counts: dict[str, int] = {}
        for c in candidates:
            key = str(c.get("status") or "Unknown")
            counts[key] = counts.get(key, 0) + 1
        breakdown = "\n".join(f"- {status}: **{n}**" for status, n in sorted(counts.items()))
        return f"There are **{_plural(len(candidates), 'candidate')}** in the pipeline:\n\n{breakdown}"

    if re.search(r"\b(?:job|role|position|opening|vacanc)", text):
        jobs = await _jobs()
        open_jobs = [j for j in jobs if str(j.get("status") or "").lower() in _OPEN_JOB_STATUSES]
        rows = open_jobs if re.search(r"\b(?:open|active|live|published)\b", text) else jobs
        label = "open" if rows is open_jobs else "on file"
        if not rows:
            return f"There are no jobs {label}."
        body = "\n".join(
            f"- **{_fmt(j.get('title'))}** — {_fmt(j.get('department'))} — "
            f"status: {_fmt(j.get('status'))} — {_plural(int(j.get('openings') or 0) or 1, 'opening')} — "
            f"{_fmt(j.get('work_mode') or j.get('location'))}"
            for j in rows[:_MAX_ROWS]
        )
        total_seats = sum(int(j.get("openings") or 0) or 1 for j in open_jobs)
        note = (f"\n\nAcross the open roles that is **{_plural(total_seats, 'seat')}** to fill."
                if rows is open_jobs and len(open_jobs) > 1 else "")
        return (f"There {'is' if len(rows) == 1 else 'are'} **{_plural(len(rows), 'job')}** "
                f"{label}:\n\n{body}{_more(rows, _MAX_ROWS)}{note}")

    if re.search(r"\b(?:employee|staff|headcount)", text):
        employees = await _employees()
        if not employees:
            return "There are no employees on record."
        by_dept: dict[str, int] = {}
        for e in employees:
            key = str(e.get("department") or "Unassigned")
            by_dept[key] = by_dept.get(key, 0) + 1
        body = "\n".join(f"- {dept}: **{n}**" for dept, n in sorted(by_dept.items()))
        return f"There are **{_plural(len(employees), 'employee')}** on record:\n\n{body}"

    if re.search(r"\bapplication", text):
        apps = await _applications()
        jobs = await _jobs()
        titles = {j.get("id"): j.get("title") for j in jobs}
        if not apps:
            return "There are no applications on record."
        by_job: dict[str, int] = {}
        for a in apps:
            key = titles.get(a.get("job_id"), "no linked job")
            by_job[key] = by_job.get(key, 0) + 1
        body = "\n".join(f"- {title}: **{n}**" for title, n in sorted(by_job.items(), key=lambda kv: -kv[1]))
        return f"There are **{_plural(len(apps), 'application')}** in total:\n\n{body}"

    return None


# --------------------------------------------------------------------------
# 2. interviews
# --------------------------------------------------------------------------

_INTERVIEW_QUESTION_RE = re.compile(
    r"\b(?:which|what|list|show|any|are\s+there|who\s+is|who's|when\s+is|when\s+are|tell\s+me)\b"
    r"[^.?!]*\binterview", re.IGNORECASE)
_INTERVIEWING_RE = re.compile(r"\bwho\s+is\s+interviewing\b|\binterviewing\s+(?:with\s+)?\b",
                              re.IGNORECASE)


async def _interviews_answer(question: str) -> str | None:
    text = question.lower()
    if not (_INTERVIEW_QUESTION_RE.search(question) or _INTERVIEWING_RE.search(question)):
        return None

    interviews = await _interviews()
    candidates = await _candidates()
    jobs = await _jobs()
    names = {c.get("id"): c.get("name") for c in candidates}
    titles = {j.get("id"): j.get("title") for j in jobs}
    today = date.today().isoformat()

    cand = _find_candidate(question, candidates)
    if cand:
        rows = [i for i in interviews if i.get("candidate_id") == cand.get("id")]
        if not rows:
            return f"**{cand.get('name')}** has no interviews on record."
        rows.sort(key=lambda i: (str(i.get("date") or ""), str(i.get("time") or "")))
        body = "\n".join(_interview_line(i, names, titles, today) for i in rows)
        panels = sorted({str(i.get("recruiter_name") or "").strip()
                         for i in rows if str(i.get("recruiter_name") or "").strip()})
        note = f"\n\nInterviewers involved: {', '.join(panels)}." if panels else ""
        return (f"**{cand.get('name')}** has {_plural(len(rows), 'interview')} on record:\n\n"
                f"{body}{note}")

    job = _find_job(question, jobs)
    rows = interviews
    scope = "on record"
    if job:
        rows = [i for i in rows if i.get("job_id") == job.get("id")]
        scope = f"for **{job.get('title')}**"

    window = _timeframe_window(text, date.today())
    if window:
        start, end, label = window
        rows = [i for i in rows if start.isoformat() <= str(i.get("date") or "") <= end.isoformat()]
        scope = f"{scope} {_scope_phrase(label)}" if job else _scope_phrase(label)
    elif re.search(r"\b(?:upcoming|scheduled|coming up|ahead|soon)\b", text):
        rows = [i for i in rows if str(i.get("date") or "") >= today]
        scope = f"{scope}, still upcoming" if job else "still upcoming"
    elif re.search(r"\b(?:past|previous|completed|already|history)\b", text):
        rows = [i for i in rows if str(i.get("date") or "") < today]
        scope = f"{scope}, already held" if job else "already held"

    if not rows:
        return f"There are no interviews {scope}."
    rows.sort(key=lambda i: (str(i.get("date") or ""), str(i.get("time") or "")))
    body = "\n".join(_interview_line(i, names, titles, today) for i in rows[:_MAX_ROWS])
    return (f"**{_plural(len(rows), 'interview')}** {scope}:\n\n{body}{_more(rows, _MAX_ROWS)}")


# --------------------------------------------------------------------------
# 3. candidates for a role
# --------------------------------------------------------------------------

_ROLE_CANDIDATES_RE = re.compile(
    r"\b(?:who|which|list|show|top|best|strongest|rank|ranked|shortlist)\b[^.?!]*"
    r"\b(?:candidates?|applicants?|applied|apply|applications?|profiles?)\b", re.IGNORECASE)
_TOP_N_RE = re.compile(r"\btop\s+(\d+)\b|\bbest\s+(\d+)\b", re.IGNORECASE)


async def _role_candidates_answer(question: str) -> str | None:
    if not _ROLE_CANDIDATES_RE.search(question):
        return None
    jobs = await _jobs()
    job = _find_job(question, jobs)
    candidates = await _candidates()

    if job:
        apps = await _applications()
        rows_apps = [a for a in apps if a.get("job_id") == job.get("id")]
        by_id = {c.get("id"): c for c in candidates}
        rows = []
        for app in rows_apps:
            cand = by_id.get(app.get("candidate_id"))
            if not cand:
                continue
            merged = dict(cand)
            merged["match_score"] = app.get("match_score") or cand.get("match_score") or 0
            merged["application_status"] = app.get("status")
            rows.append(merged)
        if not rows:
            return f"No candidates have applied to **{job.get('title')}** yet."
        rows.sort(key=lambda c: c.get("match_score") or 0, reverse=True)
        heading = f"**{_plural(len(rows), 'candidate')}** applied to **{job.get('title')}**"
    else:
        wanted = _status_filter(question)
        rows = ([c for c in candidates if str(c.get("status") or "").lower() == wanted.lower()]
                if wanted else list(candidates))
        if not rows:
            return f"No candidates are currently **{wanted}**." if wanted else "There are no candidates on record."
        rows.sort(key=lambda c: c.get("match_score") or 0, reverse=True)
        heading = (f"**{_plural(len(rows), 'candidate')}** {'is' if len(rows) == 1 else 'are'} **{wanted}**"
                   if wanted else f"**{_plural(len(rows), 'candidate')}** on record")

    limit = _MAX_ROWS
    top_n = _TOP_N_RE.search(question)
    if top_n:
        limit = int(top_n.group(1) or top_n.group(2))
    elif re.search(r"\b(?:top|best|strongest)\b", question, re.IGNORECASE):
        limit = 5

    shown = rows[:limit]
    # Only claim to be showing a top N when there is actually more than that;
    # "Top 3" above a single row reads as though two are missing.
    if len(shown) < len(rows):
        heading = f"{heading} — the top {len(shown)} by match score"
    else:
        heading = f"{heading}, ranked by match score"

    body = "\n".join(
        _candidate_line(c) + (f" — application: {c['application_status']}"
                              if c.get("application_status") else "")
        for c in shown
    )
    return f"{heading}:\n\n{body}{_more(rows, len(shown))}"


# --------------------------------------------------------------------------
# 4. a single candidate's profile
# --------------------------------------------------------------------------

_PROFILE_RE = re.compile(
    r"\b(?:tell\s+me\s+about|who\s+is|who's|profile\s+of|details?\s+(?:of|for|on)|"
    r"status\s+of|about|summar(?:y|ise|ize)\s+(?:of\s+)?)\b", re.IGNORECASE)


async def _profile_answer(question: str) -> str | None:
    if not _PROFILE_RE.search(question):
        return None
    candidates = await _candidates()
    cand = _find_candidate(question, candidates)
    if not cand:
        return None

    jobs = await _jobs()
    titles = {j.get("id"): j.get("title") for j in jobs}
    apps = [a for a in await _applications() if a.get("candidate_id") == cand.get("id")]
    interviews = [i for i in await _interviews() if i.get("candidate_id") == cand.get("id")]
    names = {c.get("id"): c.get("name") for c in candidates}
    today = date.today().isoformat()

    skills = cand.get("skills") or []
    if isinstance(skills, list):
        skills = ", ".join((s.get("name") if isinstance(s, dict) else str(s)) for s in skills[:10])

    lines = [
        f"## {_fmt(cand.get('name'))}",
        "",
        f"- **Status:** {_fmt(cand.get('status'))}",
        f"- **Match score:** {cand.get('match_score', 0)}%",
        f"- **Current role:** {_fmt(cand.get('current_title'), 'not recorded')} at "
        f"{_fmt(cand.get('current_company'), 'no current employer')}",
        f"- **Experience:** {cand.get('years_experience', 0)} years",
        f"- **Location:** {_fmt(cand.get('location'))}",
        f"- **Email:** {_fmt(cand.get('email'))}",
        f"- **Skills:** {_fmt(skills, 'none on file')}",
    ]

    if apps:
        lines.append("")
        lines.append(f"**Applications ({len(apps)})**")
        for a in apps:
            lines.append(f"- {titles.get(a.get('job_id'), 'job not linked')} — "
                         f"{_fmt(a.get('status'))} — match {a.get('match_score', 0)}%")
    if interviews:
        interviews.sort(key=lambda i: (str(i.get("date") or ""), str(i.get("time") or "")))
        upcoming = [i for i in interviews if str(i.get("date") or "") >= today]
        lines.append("")
        lines.append(f"**Interviews ({len(interviews)}, {len(upcoming)} upcoming)**")
        lines.extend(_interview_line(i, names, titles, today) for i in interviews)
    if not apps and not interviews:
        lines.append("")
        lines.append("_No applications or interviews are linked to this candidate yet._")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 5. jobs
# --------------------------------------------------------------------------

_JOBS_RE = re.compile(
    r"\b(?:list|show|what|which|any)\b[^.?!]*\b(?:job|jobs|role|roles|position|positions|"
    r"opening|openings|vacanc)", re.IGNORECASE)


async def _jobs_answer(question: str) -> str | None:
    if not _JOBS_RE.search(question):
        return None
    jobs = await _jobs()
    if not jobs:
        return "There are no jobs on file."

    text = question.lower()
    rows = jobs
    label = "on file"
    if re.search(r"\b(?:open|active|live|published|hiring)\b", text):
        rows = [j for j in jobs if str(j.get("status") or "").lower() in _OPEN_JOB_STATUSES]
        label = "open"
    if not rows:
        return "There are no open jobs right now."

    apps = await _applications()
    per_job: dict = {}
    for a in apps:
        per_job[a.get("job_id")] = per_job.get(a.get("job_id"), 0) + 1

    body = "\n".join(
        f"- **{_fmt(j.get('title'))}** — {_fmt(j.get('department'))} — "
        f"status: {_fmt(j.get('status'))} — {_plural(int(j.get('openings') or 0) or 1, 'opening')} — "
        f"{_fmt(j.get('work_mode') or j.get('location'))} — "
        f"{_plural(per_job.get(j.get('id'), 0), 'applicant')}"
        for j in rows[:_MAX_ROWS]
    )
    return (f"**{_plural(len(rows), 'job')}** {label}:\n\n{body}{_more(rows, _MAX_ROWS)}")


# --------------------------------------------------------------------------
# 6. pipeline summary
# --------------------------------------------------------------------------

_PIPELINE_RE = re.compile(
    r"\b(?:pipeline|hiring\s+status|recruitment\s+status|overview|"
    r"summar(?:y|ise|ize)\s+(?:the\s+)?(?:hiring|pipeline|recruitment)|where\s+do\s+we\s+stand)\b",
    re.IGNORECASE)


async def _pipeline_answer(question: str) -> str | None:
    if not _PIPELINE_RE.search(question):
        return None
    candidates = await _candidates()
    jobs = await _jobs()
    interviews = await _interviews()
    employees = await _employees()
    today = date.today()

    open_jobs = [j for j in jobs if str(j.get("status") or "").lower() in _OPEN_JOB_STATUSES]
    upcoming = [i for i in interviews if str(i.get("date") or "") >= today.isoformat()]
    week_end = (today.toordinal() + (6 - today.weekday()))
    this_week = [i for i in upcoming
                 if str(i.get("date") or "") <= date.fromordinal(week_end).isoformat()]

    by_status: dict[str, int] = {}
    for c in candidates:
        key = str(c.get("status") or "Unknown")
        by_status[key] = by_status.get(key, 0) + 1

    lines = [
        f"## Pipeline as of {today.isoformat()}",
        "",
        f"- **Open roles:** {len(open_jobs)} of {len(jobs)} jobs on file",
        f"- **Candidates:** {len(candidates)}",
        f"- **Interviews:** {len(interviews)} total, {len(upcoming)} upcoming, "
        f"{len(this_week)} in the rest of this week",
        f"- **Employees:** {len(employees)}",
        "",
        "**Candidates by stage**",
    ]
    lines.extend(f"- {status}: **{n}**" for status, n in sorted(by_status.items(), key=lambda kv: -kv[1]))

    if open_jobs:
        lines.append("")
        lines.append("**Open roles**")
        lines.extend(f"- {_fmt(j.get('title'))} — {_fmt(j.get('department'))} — "
                     f"{_plural(int(j.get('openings') or 0) or 1, 'opening')}"
                     for j in open_jobs[:10])
    return "\n".join(lines)


# --------------------------------------------------------------------------

_ANSWERERS = (
    _count_answer,
    _profile_answer,
    _interviews_answer,
    _role_candidates_answer,
    _pipeline_answer,
    _jobs_answer,
)


async def direct_answer(question: str) -> str | None:
    """An answer computed from the records, or None to hand the question to the model."""
    if not (question or "").strip():
        return None
    for answerer in _ANSWERERS:
        try:
            reply = await answerer(question)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Copilot answer: %s failed (%s)", answerer.__name__, exc)
            continue
        if reply:
            logger.info("Copilot answered %r from records via %s", question[:60], answerer.__name__)
            return reply
    return None
