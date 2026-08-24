import logging

from backend.scripts.services.ai_candidate_service import _call_ollama
from backend.scripts.services.email_identity import (
    build_context,
    finalize_draft,
    signature_block,
)

logger = logging.getLogger(__name__)

# Every prompt carries this block so the model never has to invent an organisation,
# a recruiter name or a contact address — the three things it used to leave as
# "[Company Name]" style placeholders.
_STYLE_RULES = """WRITING RULES (follow exactly):
- Write the finished email. Never use placeholders, brackets, or fill-in markers such as [Company Name], [Your Name] or [Date].
- Use only the facts given above. If a detail is not provided, leave it out instead of inventing or bracketing it.
- Refer to the organisation by name: {company}.
- Do not write a signature; the platform appends the official signature.
- Keep it professional and concise: a greeting, two or three short paragraphs, and a closing line."""


def _identity_block(context: dict) -> str:
    return f"""ORGANISATION: {context['company']}
SENT BY: {context['sender_name']} ({context['sender_email']})"""


def _fallback(subject: str, body: str, context: dict, hr_email: str, hr_name: str) -> dict:
    subject, body = finalize_draft(subject, body, context, hr_email, hr_name)
    return {"subject": subject, "body": body}


async def _generate(prompt: str, context: dict, hr_email: str, hr_name: str) -> dict | None:
    """Run the model and clean the result. Returns None when the model is unavailable."""
    result = await _call_ollama(prompt, json_format=True)
    if not isinstance(result, dict) or "error" in result or not result.get("body"):
        if isinstance(result, dict) and "error" in result:
            logger.warning("Email draft model call failed: %s", result.get("error"))
        return None

    subject, body = finalize_draft(
        result.get("subject", ""), result.get("body", ""), context, hr_email, hr_name
    )
    return {"subject": subject, "body": body}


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
CANDIDATE: {context['candidate_name']}
ROLE: {context['job_title'] or 'the open role'}
DEPARTMENT: {context['department'] or 'not specified'}
LOCATION: {context['location'] or 'not specified'}

{_STYLE_RULES.format(company=context['company'])}

Respond EXACTLY in this JSON format:
{{
    "subject": "Email subject that names the role",
    "body": "The full body of the email, addressed to the candidate by name."
}}
"""
    draft = await _generate(prompt, context, hr_email, hr_name)
    if draft:
        return draft

    role = context["job_title"] or "the role you applied for"
    return _fallback(
        f"{email_type} — {role}".strip(" —"),
        f"Dear {context['candidate_name']},\n\n"
        f"This message is regarding your application for {role} at {context['company']}.\n\n"
        "Our recruitment team will be in touch with the next steps.",
        context,
        hr_email,
        hr_name,
    )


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

    match_score = candidate.get("match_score", 0)
    current_title = candidate.get("current_title") or candidate.get("summary") or "not specified"

    prompt = f"""You are an expert HR recruiter writing to a candidate.

{_identity_block(context)}
EMAIL TYPE: {email_type}
CANDIDATE: {context['candidate_name']}
ROLE: {context['job_title'] or 'the open role'}
DEPARTMENT: {context['department'] or 'not specified'}
ROUND: {context['round'] or 'not applicable'}
CANDIDATE'S CURRENT TITLE: {current_title}
MATCH SCORE: {match_score}%

{_STYLE_RULES.format(company=context['company'])}

Respond EXACTLY in this JSON format:
{{
    "subject": "Email subject that names the role",
    "body": "Full email body, addressed to the candidate by name."
}}
"""
    draft = await _generate(prompt, context, hr_email, hr_name)
    if draft:
        return draft

    role = context["job_title"] or "the role you applied for"
    company = context["company"]
    if email_type == "Offer Letter":
        message = f"We are pleased to offer you the {role} position at {company}."
    elif email_type == "Rejection":
        message = (
            f"After careful consideration of your application for {role} at {company}, "
            "we are unable to move forward at this time. We appreciate the time you invested "
            "in the process and wish you every success."
        )
    elif email_type == "Hold Notification":
        message = (
            f"Your application for {role} at {company} is still under review. "
            "We will share an update as soon as a decision is made."
        )
    elif email_type == "Next Round Invitation":
        message = (
            f"You have been selected for the next round of the recruitment process for "
            f"{role} at {company}. Our team will share the schedule shortly."
        )
    else:
        message = f"This message is regarding your application for {role} at {company}."

    return _fallback(
        f"{email_type} — {role}".strip(" —"),
        f"Dear {context['candidate_name']},\n\n{message}",
        context,
        hr_email,
        hr_name,
    )
