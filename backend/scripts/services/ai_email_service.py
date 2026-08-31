import logging
import re

from backend.scripts.services.ai_candidate_service import _call_ollama
from backend.scripts.services.email_identity import (
    build_context,
    finalize_draft,
    signature_block,
)

logger = logging.getLogger(__name__)

# The AI round is identified by the interview's round name -- the same string
# the AI Interviews screen filters on (see frontend/components/ai_interviews).
AI_INTERVIEW_ROUND = "AI Interview"

# Matches AIInterviewSession.target_question_count so the invitation promises
# the candidate the number of questions they will actually be asked.
AI_INTERVIEW_QUESTION_COUNT = 5

# Every prompt carries this block so the model never has to invent an organisation,
# a recruiter name or a contact address — the three things it used to leave as
# "[Company Name]" style placeholders.
_STYLE_RULES = """WRITING RULES (follow exactly):
- Write the finished email. Never use placeholders, brackets, or fill-in markers such as [Company Name], [Your Name] or [Date].
- Use only the facts given above. If a detail is not provided, leave it out instead of inventing or bracketing it.
- Address the candidate exactly as their name is written above. Never translate, shorten or re-spell it.
- Write the role name exactly as it appears above, character for character, including any text in brackets.
- Never begin a sentence stating a salary, start date or other term unless its value is given above. Leave the sentence out entirely.
- Do not describe the candidate's background, scores, qualifications or performance. You have not been told them, so any such claim would be false.
- Do not state a date, time, salary or meeting link unless one is given above.
- Refer to the organisation by name: {company}.
- Do not write a signature; the platform appends the official signature.
- Keep it professional and concise: a greeting, two or three short paragraphs, and a closing line."""


# What each candidate-facing email is for, and the phrasings that prove the
# model wrote a different email than the one that was asked for.
#
# gemma3:1b is small enough that "EMAIL TYPE: Hold Notification" alone does not
# hold across a paragraph -- it drifted into offering the role outright. Stating
# the intent positively AND negatively steers it, and the banned phrases catch
# the drafts where the steer did not take.
_EMAIL_INTENT: dict[str, dict] = {
    "Rejection": {
        "says": (
            "Tell the candidate their application was not successful and that the "
            "process ends here. Thank them for their time and wish them well."
        ),
        "forbids": (
            "Never offer the role, never promise or mention an interview, and never "
            "refer to a next step, next round or schedule in this process."
        ),
        "banned": (
            "pleased to offer", "we are pleased", "delighted to offer", "congratulations",
            "welcome to the", "offer you the", "would like to invite you",
            "schedule an interview", "formal interview", "next round", "next stage",
            "look forward to meeting", "look forward to speaking",
        ),
    },
    "Hold Notification": {
        "says": (
            "Tell the candidate their application is still under review and that no "
            "decision has been made yet. Say the team will share an update once it has."
        ),
        "forbids": (
            "Never offer the role, never reject the candidate, never promise an "
            "interview, and never announce any decision."
        ),
        "banned": (
            "pleased to offer", "we are pleased", "delighted to offer", "congratulations",
            "welcome to the", "offer you the", "would like to invite you",
            "schedule an interview", "formal interview",
            "unable to move forward", "not been successful", "regret to inform", "unfortunately",
        ),
    },
    "Next Round Invitation": {
        "says": (
            "Tell the candidate they have progressed to the next round of the process, "
            "and that the recruitment team will share the schedule shortly."
        ),
        "forbids": (
            "Never offer the role itself, never reject the candidate, and never state a "
            "specific date, time or meeting link."
        ),
        "banned": (
            "pleased to offer you the", "offer you the position", "welcome to the team",
            "unable to move forward", "not been successful", "regret to inform", "unfortunately",
        ),
    },
    "Offer Letter": {
        "says": (
            "Tell the candidate they are being offered the role and that the formal "
            "offer documents follow from the recruitment team."
        ),
        "forbids": (
            "Never reject the candidate, and never invent a salary, start date, "
            "location or any other term of employment."
        ),
        "banned": (
            "unable to move forward", "not been successful", "regret to inform",
            "we are sorry", "unfortunately", "still under review",
            # It has no salary or start date, so any sentence promising one is
            # either invented or, as observed, left dangling: "Your employment
            # starts on, and your salary will be, in."
            "your salary", "salary will be", "employment starts on", "start date is",
            "compensation will be", "annual package", "your ctc",
        ),
    },
}
_EMAIL_INTENT["Selection"] = _EMAIL_INTENT["Offer Letter"]

_GREETING_PATTERN = re.compile(
    r"^[ \t]*(?:dear|hi|hey|hello|greetings|good\s+(?:morning|afternoon|evening|day))\b",
    re.IGNORECASE,
)
_WORD_PATTERN = re.compile(r"[a-z0-9]+")
_SUBJECT_LINE_PATTERN = re.compile(r"^[ \t]*subject[ \t]*:", re.IGNORECASE)

# The model sometimes wraps the role in LaTeX or markdown -- an actual observed
# body opened with "$\text{Backend Engineer (Python/FastAPI)}$".
_LATEX_MATH_PATTERN = re.compile(r"\$+\s*\\(?:text|mathrm|textbf)\s*\{([^{}]*)\}\s*\$+")
_LATEX_WRAP_PATTERN = re.compile(r"\\(?:text|mathrm|textbf|emph)\s*\{([^{}]*)\}")
_MARKDOWN_BOLD_PATTERN = re.compile(r"\*{1,2}([^*\n]+)\*{1,2}")


def _identity_block(context: dict) -> str:
    return f"""ORGANISATION: {context['company']}
SENT BY: {context['sender_name']} ({context['sender_email']})"""


def _intent_block(email_type: str) -> str:
    """The positive/negative steer for this email type, if we have one."""
    intent = _EMAIL_INTENT.get(email_type)
    if not intent:
        return ""
    return (
        f"WHAT THIS EMAIL MUST SAY: {intent['says']}\n"
        f"WHAT THIS EMAIL MUST NEVER SAY: {intent['forbids']}\n"
    )


def _intent_violations(email_type: str, subject: str, body: str) -> list[str]:
    """Phrases showing the draft is a different email than the one requested."""
    intent = _EMAIL_INTENT.get(email_type)
    if not intent:
        return []
    haystack = f"{subject}\n{body}".lower()
    return [phrase for phrase in intent["banned"] if phrase in haystack]


def _fact_violations(context: dict, body: str) -> list[str]:
    """Facts the model rewrote instead of quoting.

    The job title is on the record. A draft that turns "Backend Engineer
    (Python/FastAPI)" into "Backend Engineer (Python/Flask)" has told the
    candidate they applied for a job that does not exist.

    Compared as a set of words rather than as a string: substituting "Flask"
    for "FastAPI" is a lie about the role, whereas writing an en dash instead
    of brackets is just prose. Demanding the exact string rejected every draft
    the model produced, which turned the safeguard into a permanent fallback.
    """
    job_title = context.get("job_title") or ""
    if not job_title:
        return []
    body_words = set(_WORD_PATTERN.findall(body.lower()))
    missing = [word for word in _WORD_PATTERN.findall(job_title.lower()) if word not in body_words]
    if missing:
        return [f'role "{job_title}" is missing: {", ".join(missing)}']
    return []


def _clean_model_body(body: str, candidate_name: str) -> str:
    """Strip the scaffolding the model wraps around the actual message.

    Asked for a body, the model returns a whole email: its own "Subject:" line,
    its own greeting, and sometimes LaTeX or markdown around the role. Left in,
    the candidate reads two subject lines and two greetings stacked up.

    The greeting is rebuilt rather than corrected because the model paraphrases
    names -- "Sandeep" came back as "Sanderé", and "SANDEEP AEGULA" as
    "Sandeep AEGula". The name is already on the candidate record, so it was
    never the model's to write.
    """
    if not body:
        return body

    body = _LATEX_MATH_PATTERN.sub(r"\1", body)
    body = _LATEX_WRAP_PATTERN.sub(r"\1", body)
    body = _MARKDOWN_BOLD_PATTERN.sub(r"\1", body)

    kept = [
        line for line in body.split("\n")
        if not _SUBJECT_LINE_PATTERN.match(line) and not _GREETING_PATTERN.match(line)
    ]
    cleaned = "\n".join(kept).strip()
    if not candidate_name:
        return cleaned
    return f"Dear {candidate_name},\n\n{cleaned}"


def _fallback(subject: str, body: str, context: dict, hr_email: str, hr_name: str) -> dict:
    subject, body = finalize_draft(subject, body, context, hr_email, hr_name)
    return {"subject": subject, "body": body}


def _template_email(email_type: str, context: dict) -> tuple[str, str]:
    """The email sent when the model is unavailable or wrote the wrong one.

    These are full, sendable emails rather than one-line stubs: they are what a
    recruiter actually gets whenever the model misfires, so they have to read as
    finished correspondence on their own.
    """
    name = context["candidate_name"]
    role = context["job_title"] or "the role you applied for"
    company = context["company"]

    if email_type in {"Offer Letter", "Selection"}:
        subject = f"Offer of Employment — {role} — {company}"
        paragraphs = [
            f"We are delighted to offer you the {role} position at {company}.",
            "Your performance throughout the recruitment process stood out, and the team is looking forward to working with you.",
            "Our recruitment team will follow up shortly with the formal offer documents and your start date. If you have any questions in the meantime, simply reply to this email.",
        ]
    elif email_type == "Rejection":
        subject = f"Update on your application — {role}"
        paragraphs = [
            f"Thank you for your interest in the {role} position at {company}, and for the time you invested in our recruitment process.",
            "After careful consideration, we have decided not to move forward with your application on this occasion. It was a difficult decision, and it does not take away from the strengths you showed.",
            "We would be glad to hear from you again for future openings that match your experience. We wish you every success.",
        ]
    elif email_type == "Hold Notification":
        subject = f"Your application is still under review — {role}"
        paragraphs = [
            f"Thank you for your patience regarding your application for the {role} position at {company}.",
            "Your application is still under review and no decision has been made yet. We are working through the remaining steps and did not want to leave you without an update.",
            "We will be in touch as soon as there is news. If you have any questions in the meantime, simply reply to this email.",
        ]
    elif email_type == "Next Round Invitation":
        subject = f"You have progressed to the next round — {role}"
        paragraphs = [
            f"Congratulations — you have progressed to the next round of the recruitment process for the {role} position at {company}.",
            "Our recruitment team will be in touch shortly with the schedule and everything you need in order to prepare.",
            "If you have any questions in the meantime, simply reply to this email.",
        ]
    else:
        subject = f"{email_type} — {role}".strip(" —")
        paragraphs = [
            f"This message is regarding your application for the {role} position at {company}.",
            "Our recruitment team will be in touch with the next steps.",
        ]

    return subject, f"Dear {name},\n\n" + "\n\n".join(paragraphs)


async def _generate(
    prompt: str,
    context: dict,
    hr_email: str,
    hr_name: str,
    email_type: str = "",
    subject: str = "",
    attempts: int = 2,
) -> dict | None:
    """Run the model, repair what is ours to repair, and reject wrong-intent drafts.

    `subject`, when given, is the subject line the platform has already composed;
    the model then writes only the body. Subject lines are formulaic, so letting
    the model near them bought nothing and cost a corrupted candidate name in
    the one place the candidate reads first.

    Returns None when the model is unavailable, or when it kept producing an
    email that contradicts its own type -- the caller then falls back to the
    deterministic template, which is always the right kind of email.
    """
    for attempt in range(1, attempts + 1):
        result = await _call_ollama(prompt, json_format=True)
        if not isinstance(result, dict) or "error" in result or not result.get("body"):
            if isinstance(result, dict) and "error" in result:
                logger.warning("Email draft model call failed: %s", result.get("error"))
            return None

        draft_subject = subject or result.get("subject", "")
        body = _clean_model_body(result.get("body", ""), context.get("candidate_name", ""))

        violations = _intent_violations(email_type, draft_subject, body) + _fact_violations(context, body)
        if not violations:
            draft_subject, body = finalize_draft(draft_subject, body, context, hr_email, hr_name)
            return {"subject": draft_subject, "body": body}

        logger.warning(
            "Discarded %s draft on attempt %s of %s; it read as a different kind of "
            "email (matched: %s).",
            email_type or "candidate", attempt, attempts, ", ".join(violations),
        )

    logger.warning(
        "Using the deterministic %s template: the model did not produce a draft of "
        "the right kind in %s attempts.", email_type or "candidate", attempts,
    )
    return None


async def draft_candidate_email(
    candidate: dict,
    job_context: dict,
    email_type: str,
    hr_email: str = "",
    hr_name: str = "",
) -> dict:
    context = build_context(candidate, job_context, None, hr_email, hr_name)
    prompt = f"""You are an expert HR recruiter writing to a candidate.

{_identity_block(context)}
EMAIL TYPE: {email_type}
{_intent_block(email_type)}CANDIDATE: {context['candidate_name']}
ROLE: {context['job_title'] or 'the open role'}
DEPARTMENT: {context['department'] or 'not specified'}
LOCATION: {context['location'] or 'not specified'}

{_STYLE_RULES.format(company=context['company'])}

Respond EXACTLY in this JSON format:
{{
    "body": "The full body of the email, addressed to the candidate by name."
}}
"""
    # The platform owns the subject line; the model writes only the body.
    subject, template_body = _template_email(email_type, context)
    draft = await _generate(prompt, context, hr_email, hr_name, email_type, subject)
    if draft:
        return draft

    return _fallback(subject, template_body, context, hr_email, hr_name)


async def draft_interview_email(
    candidate: dict,
    job_context: dict,
    interview_context: dict,
    email_mode: str,
    hr_email: str = "",
    hr_name: str = "",
) -> dict:
    context = build_context(candidate, job_context, interview_context, hr_email, hr_name)
    decision = interview_context.get("decision") or "not specified"
    prompt = f"""You are an expert HR recruiter writing to a candidate about their interview.

{_identity_block(context)}
MODE: {email_mode}
CANDIDATE: {context['candidate_name']}
ROLE: {context['job_title'] or 'the open role'}
INTERVIEW DETAILS:
- Date: {context['date'] or 'not specified'}
- Time: {context['time'] or 'not specified'} {context['timezone']}
- Duration: {context['duration'] or 'not specified'} minutes
- Round: {context['round'] or 'not specified'}
- Mode: {context['mode'] or 'not specified'}
- Meeting link: {context['meeting_link'] or 'not specified'}
- Interviewer: {context['interviewer'] or 'not specified'}
- Instructions: {interview_context.get('instructions') or 'none'}
- Decision: {decision}

If MODE is 'Invitation', write an interview invitation that states the schedule details listed above.
If MODE is 'Result', write the outcome email based on the Decision.

{_STYLE_RULES.format(company=context['company'])}

Respond EXACTLY in this JSON format:
{{
    "subject": "Email subject",
    "body": "The full body of the email."
}}
"""
    draft = await _generate(prompt, context, hr_email, hr_name)
    if draft:
        return draft

    role = context["job_title"] or "the open role"
    return _fallback(
        f"Interview {email_mode} — {role}",
        f"Dear {context['candidate_name']},\n\n"
        f"This message concerns your interview for {role} at {context['company']}.\n\n"
        "Please check your candidate portal for the full details.",
        context,
        hr_email,
        hr_name,
    )


def build_interview_invitation(context: dict, hr_email: str = "", hr_name: str = "") -> dict:
    """Deterministic invitation used when the schedule is already confirmed."""
    subject = f"Interview Invitation — {context['job_title']} — {context['round'] or 'Interview'}"
    lines = [
        f"Dear {context['candidate_name']},",
        "",
        f"Thank you for progressing to the next stage of the recruitment process for the "
        f"{context['job_title']} position at {context['company']}.",
        "",
        "Your interview has been scheduled with the following details:",
        "",
        f"Interview Round: {context['round'] or 'Interview'}",
        f"Date: {context['date']}",
        f"Time: {context['time']} {context['timezone']}".rstrip(),
        f"Mode: {context['mode']}",
    ]
    if context["interviewer"]:
        lines.append(f"Interviewer: {context['interviewer']}")
    if context["meeting_link"]:
        lines.extend(["", "Meeting Link:", context["meeting_link"]])
    elif context.get("location"):
        lines.extend(["", "Location:", context["location"]])
    lines.extend([
        "",
        "Please join the interview on time. If you are unable to attend, reply to this email and we will reschedule.",
        "",
        signature_block(hr_email, hr_name),
    ])
    return {"subject": subject, "body": "\n".join(lines)}


def build_ai_interview_invitation(context: dict, hr_email: str = "", hr_name: str = "") -> dict:
    """Deterministic invitation to the AI-conducted round.

    Written by hand rather than by the model for the same reason
    build_interview_invitation() is: an invitation is a factual instruction
    sheet, and a paraphrased device requirement or question count is a
    candidate who cannot sit the interview.

    Carries no join link. The only URL available was a deep link into the HR
    portal, which has no candidate authentication -- anyone holding it could
    open any interview by changing the id. The recruitment team starts the
    round from the portal instead, so the email states the schedule and what
    to prepare.
    """
    subject = f"AI Interview Invitation — {context['job_title']} — {context['company']}"
    lines = [
        f"Dear {context['candidate_name']},",
        "",
        f"Congratulations on progressing in the recruitment process for the "
        f"{context['job_title']} position at {context['company']}.",
        "",
        "Your next stage is an AI interview. You will be asked approximately "
        f"{AI_INTERVIEW_QUESTION_COUNT} questions about your experience and the skills "
        "required for this role, and you will answer them out loud. There is no "
        "human panel on the call, so you can take the interview on your own.",
        "",
        f"Round: {context['round'] or AI_INTERVIEW_ROUND}",
    ]
    if context["date"]:
        scheduled = f"Scheduled for: {context['date']}"
        if context["time"]:
            scheduled = f"{scheduled} at {context['time']} {context['timezone']}".rstrip()
        lines.append(scheduled)
    if context["duration"]:
        lines.append(f"Expected duration: {context['duration']} minutes")
    lines.extend([
        "",
        "Please be available at the scheduled time. Our recruitment team will "
        "start the interview and guide you through it.",
        "",
        "Before you begin, please make sure you have:",
        "- A quiet room where you will not be interrupted",
        "- A working microphone, and permission granted for the browser to use it",
        "- Google Chrome or Microsoft Edge on a laptop or desktop",
        "- A stable internet connection",
        "",
        "Your answers are transcribed and assessed automatically, and the outcome is "
        "shared with our recruitment team. If you run into any technical difficulty, "
        "reply to this email and we will help you reschedule.",
        "",
        signature_block(hr_email, hr_name),
    ])
    return {"subject": subject, "body": "\n".join(lines)}


async def draft_communication_email(
    candidate: dict,
    job_context: dict,
    interview_context: dict | None,
    email_type: str,
    sender_name: str = "",
    reply_to_email: str = "",
    hr_email: str = "",
    hr_name: str = "",
) -> dict:
    # The signed-in HR account is the sender; sender_name/reply_to_email remain
    # supported for callers that pass them explicitly.
    hr_email = hr_email or reply_to_email
    hr_name = hr_name or sender_name

    context = build_context(candidate, job_context, interview_context, hr_email, hr_name)

    if email_type == "AI Interview Invitation":
        if not interview_context:
            raise ValueError(
                'No AI Interview round is scheduled for this candidate. Schedule one '
                'under Interviews with Round = "AI Interview" first.'
            )
        if not context["job_title"]:
            raise ValueError("Linked job title is required for an AI interview invitation.")
        return build_ai_interview_invitation(context, hr_email, hr_name)

    if email_type == "Interview Invitation":
        if not interview_context:
            raise ValueError("No interview scheduled for this invitation.")

        context["location"] = str(interview_context.get("location") or "")
        mode = context["mode"]
        if not context["date"] or not context["time"] or not mode:
            raise ValueError("Required interview details (date, time, mode) are missing.")
        if mode.lower() == "online" and not context["meeting_link"]:
            raise ValueError("Meeting link is required for Online interviews.")
        if mode.lower() in {"in-person", "offline", "onsite"} and not context["location"]:
            raise ValueError("Location is required for In-Person interviews.")
        if not context["job_title"]:
            raise ValueError("Linked job title is required for an interview invitation.")

        return build_interview_invitation(context, hr_email, hr_name)

    # The candidate's match score and current title used to be in this prompt.
    # They are internal assessment data, and the model treated them as material
    # to praise the candidate with -- inventing a "rigorous assessment" of
    # qualifications it had never seen. Nothing here is the email's subject
    # matter, so none of it is given to the model.
    prompt = f"""You are an expert HR recruiter writing to a candidate.

{_identity_block(context)}
EMAIL TYPE: {email_type}
{_intent_block(email_type)}CANDIDATE: {context['candidate_name']}
ROLE: {context['job_title'] or 'the open role'}
DEPARTMENT: {context['department'] or 'not specified'}
ROUND: {context['round'] or 'not applicable'}

{_STYLE_RULES.format(company=context['company'])}

Respond EXACTLY in this JSON format:
{{
    "body": "Full email body, addressed to the candidate by name."
}}
"""
    # The platform owns the subject line; the model writes only the body.
    subject, template_body = _template_email(email_type, context)
    draft = await _generate(prompt, context, hr_email, hr_name, email_type, subject)
    if draft:
        return draft

    return _fallback(subject, template_body, context, hr_email, hr_name)
