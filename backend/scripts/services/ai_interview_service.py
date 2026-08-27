import json
import logging
import asyncio
import re
from backend.scripts.services.ai_candidate_service import _call_ollama

logger = logging.getLogger(__name__)

def _skill_names(skills: list) -> list[str]:
    return [skill.get("name", "") if isinstance(skill, dict) else str(skill) for skill in skills if skill]


def _extract_json_array(text) -> list | None:
    """Extract a JSON array from text, handling common formatting issues.

    ``text`` may be a raw string (markdown-fenced JSON), an already-parsed
    list, or a dict (e.g. from the Ollama JSON-mode response or an error
    sentinel).  All three cases are handled gracefully.
    """
    # Already a list — nothing to extract.
    if isinstance(text, list):
        return text if text else None

    # Dict returned by _call_ollama (e.g. error sentinel or structured response).
    if isinstance(text, dict):
        # Error sentinel from _call_ollama: {"error": "...", "stale": True}
        if "error" in text:
            logger.warning("_extract_json_array received error dict: %s", text)
            return None

        # Pattern 1: LLM returned {"questions": [...]} wrapper.
        if isinstance(text.get("questions"), list):
            logger.info("_extract_json_array: auto-recovered {questions:[...]} wrapper dict")
            return text["questions"] if text["questions"] else None

        # Pattern 2: LLM returned a single question object instead of an array.
        if all(k in text for k in ("question", "model_answer", "evaluation_guideline")):
            logger.info("_extract_json_array: auto-recovered single question object — wrapped in list")
            return [text]

        # Pattern 3: Wrapper dict with a string/list value in a known key.
        for key in ("response", "content", "text", "message"):
            value = text.get(key)
            if isinstance(value, str) and value.strip():
                return _extract_json_array(value)  # recurse on the string
            if isinstance(value, list):
                return value if value else None

        # None of the recoverable patterns matched.
        logger.warning(
            "_extract_json_array: truly malformed dict (no questions/question/wrapper key): %s",
            text,
        )
        return None

    if not isinstance(text, str) or not text:
        return None

    # --- String path (original logic, unchanged) ---
    text = text.strip()
    
    # Remove markdown code fences
    if text.startswith("```json"):
        text = text[7:]
    if text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    text = text.strip()
    
    # Try direct parsing
    try:
        result = json.loads(text)
        if isinstance(result, list):
            return result
    except json.JSONDecodeError:
        pass
    
    # Try to find array brackets
    start = text.find('[')
    end = text.rfind(']')
    if start >= 0 and end > start:
        try:
            result = json.loads(text[start:end+1])
            if isinstance(result, list):
                return result
        except json.JSONDecodeError:
            pass
    
    # Try to find multiple objects and combine them
    # Look for patterns like {...}{...} or {...}, {...}
    objects = []
    depth = 0
    start_idx = -1
    for i, char in enumerate(text):
        if char == '{':
            if depth == 0:
                start_idx = i
            depth += 1
        elif char == '}':
            if depth > 0:
                depth -= 1
                if depth == 0 and start_idx >= 0:
                    try:
                        obj = json.loads(text[start_idx:i+1])
                        if isinstance(obj, dict):
                            objects.append(obj)
                    except json.JSONDecodeError:
                        pass
                    start_idx = -1
    
    if objects:
        return objects
    
    return None


# What each kind of round is actually for. Passing the round name alone told
# the model nothing, so an "HR" round came back asking about FastAPI async
# internals. Matched on keywords rather than exact strings, because the round
# on an interview record is free text ("Final HR Round", "Take-home Review")
# and not one of the five values the dropdown offers.
_ROUND_GUIDANCE: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("system design", "architecture", "design review", "hld", "lld"),
     "system_design",
     "A SYSTEM DESIGN round. Every question must ask the candidate to design, scale or "
     "critique a system relevant to this role: components, data flow, storage choices, "
     "failure handling, trade-offs at scale. Do NOT ask trivia, definitions, syntax, or "
     "HR-style questions."),
    (("coding", "pairing", "take-home", "take home", "takehome", "live code", "programming"),
     "coding",
     "A CODING round. Every question must ask the candidate to write, walk through, debug "
     "or improve actual code for a problem drawn from this role's day-to-day work. State "
     "the input, the expected output and any constraints. Do NOT ask about motivation, "
     "notice period, or team culture."),
    (("hiring manager", "managerial", "leadership", "director", "vp ", "head of"),
     "managerial",
     "A HIRING MANAGER round. Every question must probe ownership, prioritisation, "
     "delivery under pressure, stakeholder handling, mentoring, and how the candidate "
     "makes calls when requirements are unclear. Ask for specific past situations. Do NOT "
     "ask coding, syntax or algorithm questions."),
    (("behavioral", "behavioural", "culture", "values", "panel", "peer"),
     "behavioural",
     "A BEHAVIOURAL round. Every question must ask for a specific past situation and use "
     "a STAR shape (situation, task, action, result): conflict, failure, feedback, "
     "collaboration, missed deadlines, changing priorities. Do NOT ask technical or "
     "knowledge-recall questions."),
    (("case", "analytics", "data round", "business"),
     "case",
     "A CASE round. Every question must present a short, concrete business or data "
     "scenario tied to this role and ask the candidate how they would approach it: what "
     "they would measure, how they would break the problem down, what they would "
     "recommend and why."),
    (("technical", "tech ", "engineering round", "backend screen", "frontend screen"),
     "technical",
     "A TECHNICAL round. Every question must test hands-on depth in the skills this job "
     "actually requires: how things work, why one approach beats another, and how the "
     "candidate has applied them. Ground each question in the responsibilities and "
     "requirements listed above. Do NOT ask HR-style or motivational questions."),
    (("hr", "screening", "screen", "exploratory", "phone", "recruiter", "final round"),
     "hr",
     "An HR / SCREENING round. Every question must be non-technical. Take each question "
     "from a DIFFERENT one of these topics, in this order:\n"
     "  (a) why this specific role and this company, and what drew them to the posting\n"
     "  (b) where they want their career to go over the next two to three years\n"
     "  (c) reason for leaving their current job\n"
     "  (d) notice period, availability and the earliest they could start\n"
     "  (e) compensation expectations and what matters to them besides pay\n"
     "  (f) how the work mode and location on this posting fit their situation\n"
     "  (g) a plain-English summary of the experience most relevant to this role\n"
     "  (h) what they would need from a manager and a team to do their best work\n"
     "Do NOT ask about code, architecture, algorithms, frameworks or database internals."),
)

_DEFAULT_ROUND_GUIDANCE = (
    "A general interview round. Mix depth on the skills this job requires with questions "
    "about how the candidate has applied them."
)

_DIFFICULTY_GUIDANCE = {
    "easy": "Fundamentals a competent candidate answers in a couple of minutes. Definitions, "
            "everyday usage, and 'have you done this before' questions.",
    "medium": "Applied scenarios. The candidate has to reason about a real situation from this "
              "role and justify their choice between two reasonable options.",
    "hard": "Ambiguous, high-stakes or edge-case problems: scale, failure modes, competing "
            "constraints, and decisions with no clean answer. Expect senior-level depth.",
}


# Rounds where the questions must not be about technology at all. Handing the
# model this job's requirements and skill list for one of these is what kept
# an "HR" round coming back asking about FastAPI throughput: the technical
# detail in the prompt outweighed the instruction not to use it.
_NON_TECHNICAL_KINDS = frozenset({"hr", "behavioural", "managerial"})


def _round_profile(round_type: str) -> tuple[str, str]:
    """The (kind, guidance) for this round, matched on keywords."""
    text = " " + (round_type or "").lower().strip() + " "
    for keywords, kind, guidance in _ROUND_GUIDANCE:
        if any(keyword in text for keyword in keywords):
            return kind, guidance
    return "general", _DEFAULT_ROUND_GUIDANCE


def _round_guidance(round_type: str) -> str:
    """What the model should ask for this round."""
    return _round_profile(round_type)[1]


def _as_lines(value, limit: int = 8) -> str:
    """Render a job field (list or string) as a short bulleted block."""
    if isinstance(value, (list, tuple)):
        items = [str(v).strip() for v in value if str(v or "").strip()]
        if not items:
            return ""
        return "\n".join(f"  - {item}" for item in items[:limit])
    text = str(value or "").strip()
    return f"  {text}" if text else ""


def _job_brief(job: dict, technical: bool = True) -> str:
    """The parts of the job posting a question should be grounded in.

    Only the title and department used to reach the model, so the questions
    could not reflect what the role actually involves. The description,
    responsibilities, requirements and skills are all on the record already.
    """
    lines = [
        f"TITLE: {job.get('title') or 'not recorded'}",
        f"DEPARTMENT: {job.get('department') or 'not recorded'}",
    ]
    exp_min, exp_max = job.get("experience_min"), job.get("experience_max")
    if exp_min or exp_max:
        lines.append(f"EXPERIENCE EXPECTED: {exp_min or 0}-{exp_max or exp_min or 0} years")
    if job.get("work_mode") or job.get("location"):
        lines.append(f"WORK MODE: {job.get('work_mode') or job.get('location')}")

    # Responsibilities are named tech work on most postings ("Design REST APIs
    # using FastAPI"), so they stay out of a non-technical round's prompt too.
    fields = [("ROLE DESCRIPTION", "description")]
    if technical:
        fields += [
            ("RESPONSIBILITIES", "responsibilities"),
            ("REQUIREMENTS", "requirements"),
            ("REQUIRED SKILLS", "required_skills"),
            ("PREFERRED SKILLS", "preferred_skills"),
            ("QUALIFICATIONS", "qualifications"),
        ]

    for label, key in fields:
        block = _as_lines(job.get(key))
        if block:
            lines.append(f"{label}:\n{block}")

    if technical and not job.get("required_skills"):
        skills = _skill_names(job.get("skills", []))
        if skills:
            lines.append("REQUIRED SKILLS:\n" + "\n".join(f"  - {s}" for s in skills[:10]))

    return "\n".join(lines)


def _candidate_brief(candidate: dict, technical: bool = True) -> str:
    resumes = candidate.get("resumes", [])
    latest = resumes[-1] if resumes else {}
    summary = latest.get("summary") or candidate.get("summary", "")
    lines = [
        f"NAME: {candidate.get('name') or 'not recorded'}",
        f"CURRENT ROLE: {candidate.get('current_title') or 'not recorded'}"
        f" at {candidate.get('current_company') or 'no current employer'}",
        f"YEARS OF EXPERIENCE: {candidate.get('years_experience', 0)}",
    ]
    if technical:
        skills = _skill_names(candidate.get("skills", []))
        lines.append(f"SKILLS: {', '.join(skills) if skills else 'none on file'}")
    if summary:
        lines.append(f"RESUME SUMMARY: {summary}")
    if technical:
        experience = latest.get("experience") or candidate.get("experience", [])
        if experience:
            lines.append(f"EXPERIENCE: {json.dumps(experience, default=str)[:1200]}")
    return "\n".join(lines)


def _normalize_question(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", (text or "").lower()).strip()


# A small model occasionally slips into Spanish or Portuguese partway through a
# batch. Inverted punctuation and a run of accented letters are the reliable
# tells; a question that trips them is dropped so the retry writes another one.
_NON_ENGLISH_MARKS = "¿¡"
_ACCENTED = set("áéíóúñãõçâêî"
                "ôûäëïöü")


def _looks_non_english(text: str) -> bool:
    lowered = (text or "").lower()
    if any(mark in lowered for mark in _NON_ENGLISH_MARKS):
        return True
    return sum(1 for ch in lowered if ch in _ACCENTED) >= 2


def _clean_question(item) -> dict | None:
    """A question object with all three fields present, or None."""
    if not isinstance(item, dict):
        return None
    cleaned = {}
    for key in ("question", "model_answer", "evaluation_guideline"):
        value = item.get(key)
        if not isinstance(value, str) or not value.strip():
            return None
        # The model sometimes wraps the whole line in markdown emphasis or
        # leaves a trailing comma from the JSON it was imitating.
        cleaned[key] = value.strip().strip("*").strip().rstrip(",").strip()
    if not cleaned["question"]:
        return None
    if _looks_non_english(cleaned["question"]):
        logger.warning("Dropping non-English question: %r", cleaned["question"][:80])
        return None
    return cleaned


def _add_unique(target: list[dict], items, limit: int) -> None:
    """Append the items that are not already in target, up to limit."""
    seen = {_normalize_question(q["question"]) for q in target}
    for item in items or []:
        if len(target) >= limit:
            return
        cleaned = _clean_question(item)
        if not cleaned:
            continue
        key = _normalize_question(cleaned["question"])
        if key in seen:
            continue
        seen.add(key)
        target.append(cleaned)


# Used only when the model is unavailable or keeps returning too few. Each one
# is a different question, so asking for eight no longer produces the same
# sentence eight times.
_FALLBACK_TEMPLATES: tuple[tuple[str, str, str], ...] = (
    ("Tell me about the experience that best prepares you for the {role} role.",
     "The candidate should connect a relevant project or responsibility to the role, explain their contribution, and describe the outcome.",
     "Look for concrete examples, ownership, role relevance, and clear communication."),
    ("Which part of the {role} job description matches your current work most closely, and which part would be new to you?",
     "The candidate should map their experience honestly against the posting and be candid about the gaps.",
     "Look for self-awareness and an accurate reading of the role, not an inflated claim."),
    ("Walk me through a problem you solved recently that a {role} would face day to day.",
     "The candidate should set out the problem, the options considered, what they chose, and the result.",
     "Look for structured reasoning and a decision they can justify."),
    ("What would you want to understand about our systems and team in your first month as a {role}?",
     "The candidate should name the people, the systems and the constraints they would need to learn, and how they would go about it.",
     "Look for a deliberate ramp-up plan rather than a vague answer."),
    ("Describe a time your work as part of a team did not go to plan. What did you change afterwards?",
     "The candidate should describe the situation plainly, own their part in it, and name a concrete change they made.",
     "Look for accountability and evidence they actually adjusted."),
    ("Which skill listed in this role's requirements are you strongest in, and how have you used it?",
     "The candidate should pick a specific requirement and back it with a real example, including scale and outcome.",
     "Look for depth on a named requirement rather than a list of technologies."),
    ("How do you decide what to work on first when everything is marked urgent?",
     "The candidate should describe how they weigh impact, dependencies and deadlines, and how they communicate the trade-off.",
     "Look for a repeatable method and evidence of talking to stakeholders."),
    ("What questions do you have about this role or the team?",
     "The candidate should ask something specific that shows they have read the role and thought about how they would work in it.",
     "Look for genuine curiosity and preparation."),
)


def fallback_question(job_title: str, reason: str | None = None, count: int = 1) -> list[dict]:
    """``count`` usable placeholder questions for when generation fails.

    This used to return a single question whatever was asked for, so any
    timeout or Ollama error silently turned a request for ten questions into
    one.
    """
    role = job_title or "target role"
    suffix = f" ({reason})" if reason else ""
    questions = []
    for index in range(max(1, count)):
        template, model_answer, guideline = _FALLBACK_TEMPLATES[index % len(_FALLBACK_TEMPLATES)]
        text = template.format(role=role)
        if index >= len(_FALLBACK_TEMPLATES):
            text = f"{text} (variation {index // len(_FALLBACK_TEMPLATES) + 1})"
        questions.append({
            "question": f"[Fallback] {text}{suffix if index == 0 else ''}",
            "model_answer": model_answer,
            "evaluation_guideline": guideline,
        })
    return questions


def _build_prompt(job_context: dict, candidate_context: dict, round_type: str,
                  difficulty: str, count: int) -> str:
    kind, guidance = _round_profile(round_type)
    technical = kind not in _NON_TECHNICAL_KINDS
    difficulty_note = _DIFFICULTY_GUIDANCE.get(
        (difficulty or "").strip().lower(), _DIFFICULTY_GUIDANCE["medium"]
    )
    # Repeated top and bottom, and spelled out as a ban rather than a
    # preference, because the shortest path for a small model is to write the
    # technical question it has seen a thousand times.
    ban = "" if technical else (
        f"\n\nABSOLUTE RULE FOR THIS ROUND: the {round_type} round is NOT a technical "
        "round. Do NOT mention or ask about any programming language, framework, "
        "library, database, API, algorithm, architecture or tool in any question. A "
        "question containing any of those is a wrong answer and must be rewritten."
    )
    grounding = (
        "2. Every question must be grounded in the job's description, responsibilities, "
        "requirements or skills listed above. Name the actual technology, system or duty "
        "from the posting. A question that would fit any job at any company is a wrong answer."
        if technical else
        "2. Every question must be grounded in this specific role and company -- the title, "
        "the description and the work mode above. A question that would fit any job at any "
        "company is a wrong answer. Keep it entirely non-technical."
    )
    return f"""You are an expert interviewer. Write exactly {count} interview question(s) for ONE specific candidate applying to ONE specific job.

=== THE ROUND: {round_type} ===
{guidance}{ban}

=== THE JOB ===
{_job_brief(job_context, technical=technical)}

=== THE CANDIDATE ===
{_candidate_brief(candidate_context, technical=technical)}

=== DIFFICULTY: {difficulty} ===
{difficulty_note}

HOW TO WRITE THE QUESTIONS:
1. Every question must fit THIS round. The round instruction above overrides everything else -- a question that would suit a different round is a wrong answer.
{grounding}
3. Use the candidate's own background where it is relevant, so the question is worth asking this person.
4. Match the difficulty described above.
5. All {count} questions must be different from each other and cover different ground.

OUTPUT RULES -- READ CAREFULLY:
1. Your response MUST be a JSON ARRAY [ ... ] -- even if only 1 question is requested.
2. NEVER return a bare object {{ ... }} at the top level. ALWAYS wrap in [ ].
3. Each element must be an object with EXACTLY these three string keys:
   - "question": the interview question text
   - "model_answer": a strong answer the candidate should give
   - "evaluation_guideline": what the interviewer should look for
4. Write every question, model answer and guideline in ENGLISH. Any other language is a wrong answer.
5. Plain sentences only -- no markdown, no asterisks, no numbering inside the strings.
6. Do NOT add any text, explanation or markdown before or after the JSON array. Do NOT use ```json fences.

EXACT OUTPUT FORMAT (copy this structure, fill in your own content):
[
  {{
    "question": "Describe a challenging bug you fixed recently.",
    "model_answer": "The candidate should describe the bug, their debugging process, and the solution.",
    "evaluation_guideline": "Look for systematic debugging, root cause analysis, and prevention measures."
  }}
]

Now write exactly {count} question(s) for the {round_type} round of the {job_context.get('title') or 'role'} position.
Reminder of what this round is: {guidance}{ban}"""


def _question_schema(count: int) -> dict:
    return {
        "type": "array",
        "minItems": count,
        "maxItems": count,
        "items": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "model_answer": {"type": "string"},
                "evaluation_guideline": {"type": "string"},
            },
            "required": ["question", "model_answer", "evaluation_guideline"],
        },
    }


async def generate_interview_questions(job_context: dict, candidate_context: dict,
                                       round_type: str, difficulty: str, count: int) -> list[dict]:
    """``count`` questions written for this job, this candidate and this round."""
    count = max(1, int(count or 1))
    job_title = job_context.get("title", "")
    prompt = _build_prompt(job_context, candidate_context, round_type, difficulty, count)

    # Budget and timeout both scale with the number of questions. A flat 150s
    # ceiling meant a request for ten or more timed out and fell back to a
    # single placeholder, which is what made the count look ignored.
    def _budget(n: int) -> int:
        return 260 * n + 200

    def _timeout(n: int) -> float:
        return min(600.0, max(120.0, 45.0 * n))

    normalized: list[dict] = []
    try:
        res = await asyncio.wait_for(
            _call_ollama(prompt, json_format=True, schema=_question_schema(count),
                         num_predict=_budget(count)),
            timeout=_timeout(count),
        )
    except (asyncio.TimeoutError, Exception) as exc:
        logger.warning("Interview-question generation failed: %s", exc)
        return fallback_question(job_title, "AI generation unavailable", count)

    _add_unique(normalized, _extract_json_array(res), count)
    if not normalized:
        logger.warning("Interview-question generation returned malformed JSON: %r", res)

    # Ask again for whatever is still missing, requesting only the shortfall so
    # the token budget matches what is actually being generated. The questions
    # already accepted are listed so the model does not repeat them.
    attempts = 0
    while len(normalized) < count and attempts < 2:
        attempts += 1
        missing = count - len(normalized)
        already = "\n".join(f"- {q['question']}" for q in normalized)
        retry_prompt = _build_prompt(job_context, candidate_context, round_type,
                                     difficulty, missing)
        if already:
            retry_prompt += (
                f"\n\nThese questions have already been written for this interview. "
                f"Do NOT repeat them or ask a reworded version of them:\n{already}"
            )
        try:
            res2 = await asyncio.wait_for(
                _call_ollama(retry_prompt, json_format=True, schema=_question_schema(missing),
                             num_predict=_budget(missing)),
                timeout=_timeout(missing),
            )
        except Exception as exc:
            logger.warning("Retry %d for missing questions failed: %s", attempts, exc)
            break
        before = len(normalized)
        _add_unique(normalized, _extract_json_array(res2), count)
        if len(normalized) == before:
            # The retry added nothing new; another round would not either.
            break

    if len(normalized) < count:
        shortfall = count - len(normalized)
        logger.warning("Only %d of %d questions generated; padding %d",
                       len(normalized), count, shortfall)
        _add_unique(
            normalized,
            fallback_question(job_title, "AI generated insufficient questions", shortfall),
            count,
        )

    logger.info("Generated %d/%d interview questions for %r (%s round)",
                len(normalized), count, job_title, round_type)
    return normalized[:count]
