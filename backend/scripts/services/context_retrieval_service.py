"""Scope checks and database retrieval for the AI Copilot.

Two things decide whether a copilot answer is any good: whether the live
records the question is about actually reach the model, and whether the
model is told to answer with them. Both used to fail here -- intent
detection was a second LLM call on a 1B model with a 10s ceiling, so it
routinely timed out, returned ["None"], and left the copilot answering
recruitment questions with a navigation hint because it had no data to
work from.

Scope is decided here rather than by the model, and it is decided by
*allowing* recruitment questions through rather than by *blocking* a list of
off-topic ones: a blocklist only ever covers the off-topic questions someone
thought of in advance, so "explain photosynthesis" sailed straight past it
and got answered. A question now has to tie itself to recruitment or to this
application -- through a domain word, a record that actually exists in the
database, or a follow-up to the previous turn -- or it is declined.
"""
import logging
import re
import time
from datetime import date, timedelta

from backend.database.data_store import data_store

logger = logging.getLogger(__name__)


OUT_OF_SCOPE_REPLY = (
    "I'm HirePilot AI, so I can only help with recruitment and this application - "
    "candidates, resumes, jobs, interviews, employees and hiring analytics. "
    "Ask me something like *\"who are the top candidates for the Backend Engineer role?\"* "
    "or *\"which interviews are scheduled this week?\"*"
)

GREETING_REPLY = (
    "Hello! I'm **HirePilot AI**. I read your live hiring data, so I can answer questions "
    "about candidates, jobs, interviews, employees and pipeline analytics - and walk you "
    "through anything in the app. Try *\"which interviews are scheduled this week?\"* or "
    "*\"who are the top candidates for the Backend Engineer role?\"*"
)

CAPABILITY_REPLY = (
    "I answer from the live HirePilot database, so I can help with:\n\n"
    "- **Candidates** - who applied to a role, match scores, skills, status, comparisons\n"
    "- **Jobs** - open roles, departments, requirements, number of openings\n"
    "- **Interviews** - what is scheduled and when, panels, past rounds and decisions\n"
    "- **Employees & onboarding** - headcount by department, onboarding progress\n"
    "- **Pipeline & analytics** - stage counts, hiring velocity, where candidates stall\n"
    "- **Using HirePilot** - where a feature lives and the exact steps to use it\n\n"
    "Ask in plain English: *\"how many candidates are shortlisted?\"*, "
    "*\"who is interviewing Aarav Mehta?\"*, *\"compare the top two for the Data Analyst role\"*."
)


def _keyword_pattern(words) -> re.Pattern:
    """Word-boundary matcher for a keyword list, tolerant of common suffixes.

    Substring matching is what made "show me the interview history" look like a
    request for a *story*. Boundaries fix that, and the optional suffix group
    keeps "candidate" matching "candidates" and "interview" matching "interviewer".
    """
    alternatives = "|".join(re.escape(w.strip()) for w in sorted(words, key=len, reverse=True))
    return re.compile(
        r"(?<![a-z0-9])(?:" + alternatives + r")(?:s|es|ed|er|ers|ing|ings)?(?![a-z0-9])",
        re.IGNORECASE,
    )


# Anything recruitment-shaped keeps a question in scope.
IN_SCOPE_KEYWORDS = (
    "candidate", "applicant", "application", "apply", "applied", "resume", "cv", "hire",
    "hiring", "hired", "recruit", "recruitment", "shortlist", "screen", "screening",
    "interview", "job", "role", "position", "opening", "vacancy", "jd", "job description",
    "employee", "onboard", "onboarding", "offer", "offer letter", "salary", "salary band",
    "ctc", "notice period", "skill", "match score", "ats", "pipeline", "talent", "hr",
    "recruiter", "panel", "interviewer", "feedback", "analytics", "report", "dashboard",
    "department", "experience", "shortlisted", "rejected", "selected", "profile",
    "portal", "this app", "this application", "hirepilot", "headcount", "attrition",
    "time to hire", "sourcing", "requisition", "joining", "probation", "designation",
    "reference check", "background check", "assessment", "round", "slot", "availability",
)

# Off-topic asks that stay off-topic even when a recruitment word rides along,
# e.g. "write a poem about our top candidate". Everything else that simply
# fails to mention recruitment is declined by the default-deny rule in
# is_out_of_scope() - this list is not trying to enumerate the world.
OFF_TOPIC_KEYWORDS = (
    "joke", "poem", "riddle", "lyrics", "recipe", "horoscope", "astrology",
    "medical advice", "diagnose", "symptom", "legal advice", "lawsuit", "homework",
    "translate", "capital of", "who won", "world cup", "ipl", "stock market",
    "share price", "bitcoin", "crypto", "weather", "movie", "film", "actor", "actress",
    "celebrity", "politics", "election", "prime minister", "president of", "video game",
    "flight", "hotel booking", "essay", "tell me a story", "meaning of life",
    # Coding help: a job titled "Backend Engineer (Python/FastAPI)" makes
    # "python" a real record name, so these have to be named explicitly.
    "write code for", "write a program", "write a function", "write a script",
    "write a class", "write a query", "code snippet", "debug this", "leetcode",
    "algorithm for", "syntax error", "compile error",
)

IN_SCOPE_RE = _keyword_pattern(IN_SCOPE_KEYWORDS)
OFF_TOPIC_RE = _keyword_pattern(OFF_TOPIC_KEYWORDS)

# "write a python function ..." puts a word between the verb and the noun, so
# the phrase list above cannot catch it. Coding help needs a pattern, not a
# phrase, because the language name in the middle is exactly the word that a
# job title like "Backend Engineer (Python/FastAPI)" turns into a real record.
CODE_REQUEST_RE = re.compile(
    r"(?:write|generate|give|show|create|fix)\b[^.?!]{0,30}?\b"
    r"(?:code|program|function|script|snippet|class|method|query|regex)\b",
    re.IGNORECASE,
)

# Small talk is answered, not refused - declining "hi" reads as a broken bot.
GREETING_RE = re.compile(
    r"^\s*(?:hi+|hey+|hello+|yo|hola|namaste|good\s+(?:morning|afternoon|evening)|"
    r"thanks?|thank\s+you|thx|ty|ok|okay|cool|nice|great|awesome|bye|goodbye|"
    r"see\s+you|good\s*night)"
    r"(?:\s+(?:there|hirepilot|copilot|ai|bot|again|so\s+much))?[\s!.,?]*$",
    re.IGNORECASE,
)

CAPABILITY_TRIGGERS = (
    "what can you do", "what can u do", "what do you do", "who are you", "what are you",
    "your capabilities", "what are your features", "how can you help", "what can you help",
    "what questions can i ask", "what should i ask", "what is this chat",
)

# A short follow-up leans on the previous turn for its subject, so it only
# counts as in-scope when there is a previous turn for it to lean on.
FOLLOW_UP_WORDS = (
    "he", "she", "they", "them", "him", "his", "her", "their", "it", "its",
    "that", "this", "those", "these", "same", "again", "more", "elaborate",
    "why", "instead", "rest", "others", "another", "next", "first", "second",
    "third", "last", "one", "both", "each", "detail", "details", "continue",
)
FOLLOW_UP_RE = _keyword_pattern(FOLLOW_UP_WORDS)

MODULE_KEYWORDS = {
    "Candidates": (
        "candidate", "applicant", "application", "resume", "cv", "shortlist", "screen",
        "match score", "ats", "profile", "skill gap", "rank", "top ", "best fit", "applied",
    ),
    "Jobs": (
        "job", "role", "position", "opening", "vacancy", "jd", "job description",
        "requirement", "department", "hiring for", "posting",
    ),
    "Interviews": (
        "interview", "round", "panel", "slot", "scheduled", "schedule", "feedback",
        "interviewer", "meeting", "screening call",
    ),
    "Employees": ("employee", "onboard", "staff", "team member", "designation", "headcount"),
    "Skills": ("skill", "tech stack", "python", "react", "sql", "fastapi", "java", "aws"),
}

# Timeframe cues. A 1B model asked to filter 20 dated rows itself will
# happily list the past ones too, so the filtering happens here instead.
UPCOMING_KEYWORDS = (
    "upcoming", "coming up", "next week", "this week", "today", "tomorrow",
    "scheduled", "planned", "ahead", "soon", "next round", "who is interviewing",
)
PAST_KEYWORDS = ("past", "previous", "last week", "yesterday", "completed", "already", "history")

# The application's own layout, so "where do I ..." questions get a real answer.
NAVIGATION_MAP = """- Dashboard: hiring metrics, KPIs and recent activity
- Jobs: create, publish and manage roles; AI job description generation
- Candidates: candidate table, profiles, comparison, ranking, skill gap, AI email
- Resume Parser: upload PDF/DOCX/TXT resumes and parse them into candidates
- AI Screening: automated evaluation and scoring against a role
- Interviews: schedule rounds, panel details and feedback
- Employees: employee records and onboarding
- Communications: email history and queued messages
- Analytics: hiring metrics, time-to-hire, source effectiveness
- Reports: generate and export recruitment reports
- AI Copilot: this chat"""


# Questions about the whole pipeline need everything, not one module.
BROAD_KEYWORDS = (
    "how many", "pipeline", "overview", "summary", "summarise", "summarize", "status",
    "analytics", "report", "velocity", "progress", "everything", "all data", "stats",
)


# Phrases that make a question a request for *records* rather than for a page.
# These win over the navigation triggers below: "how do I know which candidates
# are shortlisted?" is a data question wearing a "how do I" hat, and answering
# it with a page name is exactly the dodge that made the copilot feel useless.
DATA_QUESTION_MARKERS = (
    "how many", "how much", "how long", "who is", "who's", "who are", "who has",
    "who have", "who did", "which candidate", "which applicant", "which job",
    "which role", "which interview", "which employee", "which one", "whose",
    "status of", "what is the status", "list", "show me", "show all", "show the",
    "give me", "tell me who", "top", "best", "highest", "lowest", "strongest",
    "count", "total", "number of", "summary", "summarise", "summarize", "compare",
    "ranked", "ranking", "rank", "scheduled", "upcoming", "today", "tomorrow",
    "this week", "next week", "match score", "score of", "any candidate", "anyone",
    "shortlisted", "rejected", "selected", "hired", "average", "breakdown",
)
DATA_QUESTION_RE = _keyword_pattern(DATA_QUESTION_MARKERS)

# Only genuinely "where does this live / what are the steps" questions get the
# scripted walkthrough. The old trigger list swallowed anything containing
# "how do i" or "where is", which is why real questions came back as a path.
NAVIGATION_TRIGGERS = (
    "where do i", "where can i", "where in the app", "where in hirepilot",
    "where is the", "where are the", "which page", "what page", "which tab",
    "which screen", "which section", "navigate to", "take me to", "go to the",
    "how do i", "how can i", "how to", "steps to", "walk me through",
)

# page -> what the page is for, and the steps to actually do the thing there.
FEATURE_PAGES = (
    (("upload resume", "upload a resume", "upload resumes", "parse resume", "resume parser",
      "add a resume", "upload cv", "bulk resume"),
     "Resume Parser",
     "uploads a PDF, DOCX or TXT and turns it into a candidate profile with skills, "
     "education and experience already filled in",
     ("Open **Resume Parser** in the left sidebar.",
      "Drop the file into the upload box (PDF, DOCX or TXT).",
      "Click **Parse Resume** - skills, education and experience are extracted.",
      "Check the parsed fields, then **Save as Candidate** to add them to the pipeline.")),
    (("job description", "generate jd", "create a job", "post a job", "new job", "add a job",
      "publish a job", "close a job", "edit a job"),
     "Jobs",
     "is where roles are created, described and published",
     ("Open **Jobs** and click **Create Job**.",
      "Fill in the title, department, location and number of openings.",
      "Click **Generate with AI** to draft the job description, then edit it.",
      "Set the status to Active/Published so the role starts accepting applications.")),
    (("compare candidate", "compare two", "shortlist a", "candidate profile", "skill gap",
      "rank candidate", "add a candidate", "reject a candidate", "move a candidate",
      "change status", "candidate status"),
     "Candidates",
     "holds the candidate table and every per-candidate action",
     ("Open **Candidates** and narrow the table with the search box or job filter.",
      "Tick two or more rows and click **Compare** for a side-by-side view.",
      "Click a name to open the profile - AI ranking, skill gap and match score live there.",
      "Use the status dropdown on the profile to shortlist, reject or advance them.")),
    (("screen", "screening", "ats score", "evaluate resume", "auto score"),
     "AI Screening",
     "scores candidates against a role's requirements automatically",
     ("Open **AI Screening** and pick the job to screen against.",
      "Select the candidates, or **Select All** for the whole applicant list.",
      "Click **Run Screening** - each one gets a match score and a strengths/gaps summary.",
      "Shortlist straight from the results table.")),
    (("schedule an interview", "book a round", "interview panel", "reschedule",
      "record feedback", "cancel an interview", "set up an interview", "invite for interview"),
     "Interviews",
     "schedules rounds, records the panel, and captures feedback afterwards",
     ("Open **Interviews** and click **Schedule Interview**.",
      "Pick the candidate and the job, then the round, date, time and duration.",
      "Choose Online (Google Meet / Teams / Zoom) or In-person and add the panel members.",
      "Save - the invitation email goes out, and you record the decision on the same "
      "entry once the round is done.")),
    (("send email", "draft email", "rejection email", "offer letter", "email history",
      "communication", "email a candidate"),
     "Candidates -> open a profile -> Email tab",
     "drafts context-aware emails, and **Communications** keeps the sent history",
     ("Open **Candidates** and click the candidate's name.",
      "Switch to the **Email** tab and choose the type (shortlist, rejection, offer, custom).",
      "Click **Generate** - the draft is written from their real profile and role.",
      "Edit if you want, then **Send**; it then shows up under **Communications**.")),
    (("employee record", "onboard", "convert to employee", "new joiner", "document verification"),
     "Employees",
     "holds employee records, onboarding progress and document verification",
     ("Open **Employees** to see everyone already converted from a candidate.",
      "Use **Onboarding** on a record to track documents, tasks and the joining date.",
      "A hired candidate is moved across from their candidate profile with "
      "**Convert to Employee**.")),
    (("analytics", "metrics", "time to hire", "hiring velocity", "kpi", "funnel"),
     "Analytics",
     "shows hiring metrics, time-to-hire and source effectiveness",
     ("Open **Analytics**.",
      "Pick the date range and, if you want, a single job.",
      "The funnel, time-to-hire and source charts refresh for that selection.")),
    (("report", "export", "download csv", "download pdf", "generate a report"),
     "Reports",
     "generates and exports recruitment reports",
     ("Open **Reports** and choose the report type.",
      "Set the date range and any job or department filter.",
      "Click **Generate**, then export it as CSV or PDF.")),
    (("dashboard", "overview page", "home page", "landing page"),
     "Dashboard",
     "is the landing page: KPIs, a pipeline snapshot and recent activity",
     ("It is the first page after login - **Dashboard** in the sidebar.",
      "The top cards show open jobs, active candidates and interviews this week.",
      "Click any card to jump into the list behind it.")),
)


# Candidate, job and employee names, so "tell me about Meera Pillai" counts as
# an in-scope question even though it contains no recruitment vocabulary.
_ENTITY_CACHE: dict = {"tokens": set(), "loaded_at": 0.0}
_ENTITY_TTL_SECONDS = 60.0
_NAME_STOPWORDS = {
    "the", "and", "for", "with", "new", "senior", "junior", "lead", "associate",
    "intern", "trainee", "team", "department", "dept", "engineer", "engineering",
    "developer", "development", "analyst", "manager", "executive", "officer",
    "specialist", "consultant", "india", "remote", "hybrid", "onsite", "full",
    "time", "part", "contract", "private", "limited", "technologies", "technology",
    # Department names that are also HirePilot page names. Left in, a job in
    # the "Analytics" department would make "which page has the analytics?"
    # look like a question about a specific record instead of about the UI.
    "analytics", "reports", "dashboard", "candidates", "jobs", "interviews",
    "employees", "communications", "onboarding", "screening",
}


def _name_tokens(value) -> set[str]:
    words = re.split(r"[^a-z0-9+#.]+", str(value or "").lower())
    return {w for w in words if len(w) > 2 and w not in _NAME_STOPWORDS}


async def _entity_tokens() -> set[str]:
    """Names of real records, cached briefly so the scope check stays cheap."""
    now = time.monotonic()
    cached: set = _ENTITY_CACHE["tokens"]
    if cached and now - _ENTITY_CACHE["loaded_at"] < _ENTITY_TTL_SECONDS:
        return cached

    tokens: set[str] = set()
    try:
        for cand in await data_store.list_candidates(limit=200):
            tokens |= _name_tokens(cand.get("name"))
        for job in await data_store.list_jobs():
            tokens |= _name_tokens(job.get("title"))
            tokens |= _name_tokens(job.get("department"))
        for emp in await data_store.list_employees():
            tokens |= _name_tokens(emp.get("name"))
            tokens |= _name_tokens(emp.get("department"))
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Copilot scope: entity names unavailable (%s)", exc)
        return cached

    _ENTITY_CACHE["tokens"] = tokens
    _ENTITY_CACHE["loaded_at"] = now
    return tokens


def is_greeting(message: str) -> bool:
    """True for bare small talk - "hi", "thanks", "ok"."""
    return bool(GREETING_RE.match(message or ""))


def is_capability_question(message: str) -> bool:
    """True for "what can you do?" and its variants."""
    text = (message or "").lower()
    return any(trigger in text for trigger in CAPABILITY_TRIGGERS)


def _is_follow_up(text: str, history: list[dict] | None) -> bool:
    """A short, pronoun-heavy question right after an answer continues it."""
    if not history:
        return False
    words = [w for w in re.split(r"[^a-z0-9']+", text) if w]
    if not words or len(words) > 12:
        return False
    return bool(FOLLOW_UP_RE.search(text))


async def is_out_of_scope(message: str, history: list[dict] | None = None) -> bool:
    """True when nothing ties the question to recruitment or to this app.

    Default deny. A question gets through when it uses recruitment vocabulary,
    names a record that exists in the database, asks where something lives in
    HirePilot, or follows on from the previous turn. Everything else - general
    knowledge, chit-chat with a question mark, coding help - gets the
    out-of-scope reply, because a 1B model handed a recruitment system prompt
    will otherwise cheerfully answer it anyway.
    """
    text = (message or "").lower().strip()
    if not text:
        return False

    if is_greeting(message) or is_capability_question(message):
        return False

    # Wins even when a recruitment word rides along.
    if OFF_TOPIC_RE.search(text) or CODE_REQUEST_RE.search(text):
        return True

    if IN_SCOPE_RE.search(text):
        return False

    if any(trigger in text for trigger in NAVIGATION_TRIGGERS):
        return False

    if _is_follow_up(text, history):
        return False

    if _name_tokens(text) & await _entity_tokens():
        return False

    return True


# Replies that dodge instead of answering. Scope is settled in Python before
# the model is ever called, so a refusal coming back from the model is always
# wrong, and a reply that is nothing but a page name is the other half of the
# same complaint: the user asked here and wants the answer here.
_EVASION_MARKERS = (
    "i can only help with recruitment",
    "i'm hirepilot ai, so i can only",
    "i am hirepilot ai, so i can only",
    "i can only assist with recruitment",
    "outside my scope",
    "i cannot help with that",
    "i can't help with that",
    "i am unable to answer",
)

_NAV_ONLY_RE = re.compile(
    r"^\W*(?:you\s+can\s+|please\s+|just\s+|simply\s+)?"
    r"(?:go\s+to|navigate\s+to|head\s+to|open|visit|check|see|use)\s+"
    r"(?:the\s+)?\**[A-Za-z][A-Za-z &/>-]{2,40}\**"
    r"(?:\s+(?:page|tab|section|screen|module))?\W*$",
    re.IGNORECASE,
)


def looks_evasive(reply: str) -> bool:
    """True when the model refused, or answered with nothing but a page name."""
    text = (reply or "").strip()
    if not text:
        return True
    lowered = text.lower()
    if any(marker in lowered for marker in _EVASION_MARKERS):
        return True
    # One short line that only points at a page is a navigation path, not an answer.
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return len(lines) == 1 and len(text) < 120 and bool(_NAV_ONLY_RE.match(text))


async def navigation_answer(message: str) -> str | None:
    """A full walkthrough for "where do I / how do I" questions about the UI.

    Returns None for anything that is really a question about records, so the
    model answers those from the data instead of naming a page. What it does
    return is an answer in its own right - the page, what it is for and the
    steps - rather than a bare navigation path.
    """
    text = (message or "").lower()
    if not any(trigger in text for trigger in NAVIGATION_TRIGGERS):
        return None

    # "how do i see who is shortlisted" is a data question; let the model answer.
    if DATA_QUESTION_RE.search(text):
        return None
    if _name_tokens(text) & await _entity_tokens():
        return None

    for keywords, page, description, steps in FEATURE_PAGES:
        if any(keyword in text for keyword in keywords):
            numbered = "\n".join(f"{n}. {step}" for n, step in enumerate(steps, start=1))
            return (
                f"**{page}** {description}.\n\n{numbered}\n\n"
                "If you would rather I just tell you what is already in there, ask me "
                "directly - I can read the records for you."
            )
    return None


async def detect_intent(user_message: str) -> list[str]:
    """Which data modules this question needs.

    Keyword routing, not a model call: classification here has to be fast and
    certain, and a 1B model asked to emit JSON was neither. When nothing
    matches we still load the core modules -- an answer built from real
    records beats a confident guess built from none.
    """
    text = (user_message or "").lower()
    intents = [module for module, words in MODULE_KEYWORDS.items()
               if any(word in text for word in words)]

    if any(word in text for word in BROAD_KEYWORDS):
        intents = list(MODULE_KEYWORDS.keys())

    return intents or ["Candidates", "Jobs", "Interviews"]


def _jobs_mentioned(question: str, jobs: list[dict]) -> list[dict]:
    """Jobs named in the question, matched on the leading words of the title.

    "the Backend Engineer role" has to match "Backend Engineer (Python/FastAPI)",
    so compare against the title's first words rather than the whole string.
    """
    matched = []
    for job in jobs:
        title = str(job.get("title") or "").lower()
        if not title:
            continue
        words = [w for w in re.split(r"[^a-z0-9+#.]+", title) if w]
        if not words:
            continue
        if title in question:
            matched.append(job)
            continue
        prefix = " ".join(words[:2]) if len(words) > 1 else words[0]
        if len(prefix) > 3 and prefix in question:
            matched.append(job)
    return matched


def _fmt(value, fallback: str = "not recorded") -> str:
    text = str(value).strip() if value is not None else ""
    return text or fallback


# "This week" has to become an actual pair of dates before the records are
# handed over. Told to filter twenty dated rows itself, a 1B model lists all
# twenty and calls them this week.
def _timeframe_window(question: str, today: date) -> tuple[date, date, str] | None:
    """The (start, end, label) a timeframe phrase in the question refers to."""
    text = (question or "").lower()

    if "day after tomorrow" in text:
        target = today + timedelta(days=2)
        return target, target, f"the day after tomorrow, {target.isoformat()}"
    if "tomorrow" in text:
        target = today + timedelta(days=1)
        return target, target, f"tomorrow, {target.isoformat()}"
    if "today" in text or "this afternoon" in text:
        return today, today, f"today, {today.isoformat()}"

    # Weeks run Monday to Sunday.
    week_start = today - timedelta(days=today.weekday())
    if "next week" in text:
        start = week_start + timedelta(days=7)
        return start, start + timedelta(days=6), "next week"
    if "this week" in text or "rest of the week" in text:
        end = week_start + timedelta(days=6)
        return today, end, f"the rest of this week (up to {end.isoformat()})"

    for phrase, days in (("next 7 days", 7), ("next seven days", 7),
                         ("next 14 days", 14), ("next fortnight", 14),
                         ("next 30 days", 30)):
        if phrase in text:
            return today, today + timedelta(days=days), f"the {phrase}"

    if "next month" in text:
        start = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        return start, end, f"next month ({start.strftime('%B %Y')})"
    if "this month" in text:
        end = (today.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        return today, end, f"the rest of {today.strftime('%B')}"

    return None


async def retrieve_context(intents: list[str], user_message: str = "") -> str:
    """Live records for the detected modules, formatted for the prompt."""
    intents = set(intents)
    question = (user_message or "").lower()
    parts: list[str] = []

    jobs: list[dict] = []
    try:
        jobs = await data_store.list_jobs()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Copilot context: jobs unavailable (%s)", exc)
    job_titles = {j.get("id"): j.get("title") for j in jobs}

    if "Jobs" in intents and jobs:
        lines = []
        for job in jobs[:20]:
            requirements = job.get("requirements") or []
            if isinstance(requirements, list):
                requirements = ", ".join(str(r) for r in requirements[:4])
            lines.append(
                f"- [{job.get('id')}] {job.get('title')} | dept: {_fmt(job.get('department'))} "
                f"| status: {_fmt(job.get('status'))} | openings: {_fmt(job.get('openings'), '1')} "
                f"| key requirements: {_fmt(requirements, 'none listed')}"
            )
        parts.append("### Jobs\n" + "\n".join(lines))

    candidates: list[dict] = []
    if {"Candidates", "Skills", "Interviews"} & intents:
        try:
            candidates = await data_store.list_candidates(limit=100)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Copilot context: candidates unavailable (%s)", exc)
    candidate_names = {c.get("id"): c.get("name") for c in candidates}

    focus_jobs = _jobs_mentioned(question, jobs) if question else []
    focus_candidate_ids: set = set()
    if focus_jobs and candidates:
        try:
            candidates_by_id = {c.get("id"): c for c in candidates}
            for job in focus_jobs[:3]:
                job_applications = await data_store.list_applications(job_id=job.get("id"))
                roster = []
                for app in sorted(job_applications,
                                  key=lambda a: a.get("match_score") or 0, reverse=True):
                    cand = candidates_by_id.get(app.get("candidate_id")) or {}
                    focus_candidate_ids.add(app.get("candidate_id"))
                    score = app.get("match_score") or cand.get("match_score") or 0
                    roster.append(
                        f"- {cand.get('name', 'candidate ' + str(app.get('candidate_id')))} "
                        f"| match: {score}% | application status: {_fmt(app.get('status'))} "
                        f"| {_fmt(cand.get('current_title'), 'role not recorded')} "
                        f"at {_fmt(cand.get('current_company'), 'no current employer')}"
                    )
                heading = (
                    f"### Candidates who applied to {job.get('title')} "
                    f"(job {job.get('id')}) — this is the complete list, ranked by match"
                )
                parts.append(heading + "\n" + ("\n".join(roster) if roster
                                               else "- no applications on file for this role"))
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Copilot context: role roster unavailable (%s)", exc)

    if {"Candidates", "Skills"} & intents and candidates:
        listed = ([c for c in candidates if c.get("id") in focus_candidate_ids]
                  if focus_candidate_ids else candidates)
        lines = []
        for cand in listed[:25]:
            skills = cand.get("skills") or []
            if isinstance(skills, list):
                skills = ", ".join(
                    (s.get("name") if isinstance(s, dict) else str(s)) for s in skills[:6]
                )
            lines.append(
                f"- [{cand.get('id')}] {cand.get('name')} | {_fmt(cand.get('current_title'), 'role not recorded')} "
                f"at {_fmt(cand.get('current_company'), 'no current employer')} "
                f"| match: {cand.get('match_score', 0)}% | status: {_fmt(cand.get('status'))} "
                f"| {cand.get('years_experience', 0)} yrs | {_fmt(cand.get('location'))} "
                f"| skills: {_fmt(skills, 'none on file')}"
            )
        heading = ("Candidate details for the role above"
                   if focus_candidate_ids else "Candidates")
        parts.append(f"### {heading}\n" + "\n".join(lines))

        try:
            if focus_candidate_ids:
                raise StopIteration  # roster already covers it; skip the full dump
            applications = await data_store.list_applications()
            app_lines = [
                f"- candidate {candidate_names.get(a.get('candidate_id'), a.get('candidate_id'))} "
                f"-> {job_titles.get(a.get('job_id'), 'job ' + str(a.get('job_id')))} "
                f"| status: {_fmt(a.get('status'))} | match: {a.get('match_score', 0)}%"
                for a in applications[:30]
            ]
            if app_lines:
                parts.append("### Applications\n" + "\n".join(app_lines))
        except StopIteration:
            pass
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Copilot context: applications unavailable (%s)", exc)

    if "Interviews" in intents:
        try:
            interviews = await data_store.list_interviews()
            today = date.today().isoformat()

            wants_upcoming = any(word in question for word in UPCOMING_KEYWORDS)
            wants_past = any(word in question for word in PAST_KEYWORDS)
            window = _timeframe_window(question, date.today())
            window_label = ""

            if window:
                start, end, window_label = window
                interviews = [
                    i for i in interviews
                    if start.isoformat() <= str(i.get("date") or "") <= end.isoformat()
                ]
                interviews.sort(key=lambda i: (str(i.get("date") or ""), str(i.get("time") or "")))
            elif wants_upcoming and not wants_past:
                interviews = [i for i in interviews if str(i.get("date") or "") >= today]
                interviews.sort(key=lambda i: (str(i.get("date") or ""), str(i.get("time") or "")))
            elif wants_past and not wants_upcoming:
                interviews = [i for i in interviews if str(i.get("date") or "") < today]
                interviews.sort(key=lambda i: (str(i.get("date") or ""), str(i.get("time") or "")),
                                reverse=True)

            lines = [
                f"- [{i.get('id')}] {candidate_names.get(i.get('candidate_id'), 'candidate ' + str(i.get('candidate_id')))} "
                f"| {job_titles.get(i.get('job_id'), 'job not linked')} | round: {_fmt(i.get('round'), 'not named')} "
                f"| {_fmt(i.get('date'))} {_fmt(i.get('time'), '')} | {_fmt(i.get('type'))} "
                f"via {_fmt(i.get('meeting_platform'))} | interviewer: {_fmt(i.get('recruiter_name'))} "
                f"| status: {_fmt(i.get('status'))} | decision: {_fmt(i.get('decision'), 'pending')} "
                f"| {'UPCOMING' if str(i.get('date') or '') >= today else 'PAST'}"
                for i in interviews[:40]
            ]
            if lines:
                heading = "Interviews"
                if window_label:
                    heading = (f"Interviews falling in {window_label} — already filtered to "
                               "that period; this is the complete list, so list every entry "
                               "and add nothing else")
                elif wants_upcoming and not wants_past:
                    heading = "Interviews (upcoming only — every interview still to happen)"
                elif wants_past and not wants_upcoming:
                    heading = "Interviews (past only)"
                parts.append(f"### {heading}\n" + "\n".join(lines))
            elif window_label:
                parts.append(f"### Interviews falling in {window_label}\n"
                             "There are none. Say so plainly and do not list interviews from "
                             "any other period.")
            elif wants_upcoming and not wants_past:
                parts.append("### Interviews (upcoming only)\nNo interviews are scheduled on or after "
                             f"{today}.")
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Copilot context: interviews unavailable (%s)", exc)

    if "Employees" in intents:
        try:
            employees = await data_store.list_employees()
            lines = [
                f"- [{e.get('id')}] {_fmt(e.get('name'))} | {_fmt(e.get('designation') or e.get('role'))} "
                f"| dept: {_fmt(e.get('department'))} | status: {_fmt(e.get('status'))}"
                for e in employees[:20]
            ]
            if lines:
                parts.append("### Employees\n" + "\n".join(lines))
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Copilot context: employees unavailable (%s)", exc)

    if candidates:
        counts: dict[str, int] = {}
        for cand in candidates:
            counts[cand.get("status") or "Unknown"] = counts.get(cand.get("status") or "Unknown", 0) + 1
        parts.append(
            "### Pipeline totals\n"
            f"- candidates: {len(candidates)} ("
            + ", ".join(f"{status}: {count}" for status, count in sorted(counts.items()))
            + f")\n- jobs on file: {len(jobs)}"
        )

    if not parts:
        return "No records were retrieved for this question."

    return "\n\n".join(parts)


def build_rag_prompt(user_message: str, db_context: str, current_page: str = None) -> str:
    """The instruction block wrapped around the retrieved records."""
    page_info = f"The user is currently on the {current_page} page." if current_page else ""
    today = date.today()

    return (
        f"TODAY'S DATE: {today.isoformat()} ({today.strftime('%A')}). "
        "Interviews are tagged UPCOMING or PAST relative to it.\n\n"
        "HIREPILOT PAGES (use these when the user asks where something is or how "
        "to do it in the app):\n"
        f"{NAVIGATION_MAP}\n\n"
        "DATABASE CONTEXT (live records from this HirePilot instance):\n"
        f"{db_context}\n\n"
        "HOW TO ANSWER:\n"
        "- Answer the question directly, here in the chat, using the records above.\n"
        "- When a section says it is the complete list for a role, use exactly that list: "
        "do not add candidates from other sections or leave any of its entries out.\n"
        "- Name the actual candidates, jobs and interviews and quote their real numbers.\n"
        "- NEVER answer with only a page name or a navigation path such as "
        "\"Go to Candidates\" or \"Navigate to Interviews > Schedule\". The user is "
        "already in the app and is asking you because they want the answer here. "
        "Telling them to go and look it up themselves is a wrong answer.\n"
        "- You may mention a page as extra context, but only AFTER you have answered "
        "the question from the records above.\n"
        "- Questions about how to use HirePilot or where a feature lives ARE in scope: "
        "answer them with the actual steps, using the page list above. Never refuse one "
        "of those and never reply with just the page's name.\n"
        "- If the records genuinely do not contain the answer, say exactly what is missing. "
        "Never invent candidates, jobs, interviews or numbers.\n"
        "- For questions about timing (today, this week, next week, upcoming, overdue), "
        "work from TODAY'S DATE and list only the records whose dates match. Do not list "
        "every record you were given.\n"
        "- Keep it concise: a short paragraph, or a bullet per record.\n\n"
        f"{page_info}\n\n"
        f"USER QUESTION: {user_message}"
    )
