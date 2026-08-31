"""Sender identity and placeholder handling shared by every outbound email path.

Two rules are enforced here so that drafts and sent mail always agree:

1. The signed-in HR account is the sender. Whatever email the recruiter logged in
   with is used for the ``From`` header, the ``Reply-To`` header and the signature
   of the draft. The configured SMTP identity is only a fallback.
2. Emails never leave the platform with bracketed placeholders such as
   ``[Company Name]``. Any placeholder produced by the model is resolved against
   the real record, and anything that cannot be resolved is removed.
"""

from __future__ import annotations

import re
from email.utils import formataddr, parseaddr
from typing import Any

from backend.core.config import settings

DEFAULT_SENDER_NAME = "HR Recruitment Team"

_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Only single square brackets are treated as placeholders. The bulk-send flow
# relies on {{candidate_name}} / {{job_title}} templates, so braces are left alone.
_PLACEHOLDER_PATTERN = re.compile(r"\[([^\[\]\n]{1,80})\]")

# Any closing the model might write. A sign-off missing from this list is not
# stripped, so the platform signature lands underneath it and the candidate gets
# two of them -- "Warmly," was exactly that case.
_SIGN_OFF_PATTERN = re.compile(
    r"^\s*(best regards|kind regards|warm regards|warm wishes|warmly|best wishes|"
    r"all the best|regards|sincerely|yours sincerely|yours faithfully|yours truly|"
    r"respectfully|cordially|many thanks|thanks and regards|thank you and regards|"
    r"thanks|thank you|best)\s*,?\s*$",
    re.IGNORECASE | re.MULTILINE,
)

# Placeholder label -> context key. Labels are normalised to letters only.
_PLACEHOLDER_KEYS: dict[str, str] = {
    "companyname": "company",
    "company": "company",
    "yourcompany": "company",
    "yourcompanyname": "company",
    "organization": "company",
    "organisation": "company",
    "organizationname": "company",
    "organisationname": "company",
    "employer": "company",
    "employername": "company",
    "platform": "company",
    "platformname": "company",
    "yourname": "sender_name",
    "sendername": "sender_name",
    "hrname": "sender_name",
    "recruitername": "sender_name",
    "recruiter": "sender_name",
    "hiringmanager": "sender_name",
    "hiringmanagername": "sender_name",
    "yourtitle": "sender_title",
    "title": "sender_title",
    "designation": "sender_title",
    "yourposition": "sender_title",
    "youremail": "sender_email",
    "youremailaddress": "sender_email",
    "hremail": "sender_email",
    "senderemail": "sender_email",
    "contactemail": "sender_email",
    "emailaddress": "sender_email",
    "email": "sender_email",
    "replyto": "sender_email",
    "replytoemail": "sender_email",
    "contactinformation": "sender_email",
    "contactdetails": "sender_email",
    "candidatename": "candidate_name",
    "candidate": "candidate_name",
    "name": "candidate_name",
    "firstname": "candidate_first_name",
    "applicantname": "candidate_name",
    "jobtitle": "job_title",
    "job": "job_title",
    "position": "job_title",
    "positiontitle": "job_title",
    "role": "job_title",
    "roletitle": "job_title",
    "jobposition": "job_title",
    "vacancy": "job_title",
    "department": "department",
    "jobdepartment": "department",
    "team": "department",
    "location": "location",
    "joblocation": "location",
    "interviewround": "round",
    "round": "round",
    "roundname": "round",
    "stage": "round",
    "date": "date",
    "interviewdate": "date",
    "insertdate": "date",
    "time": "time",
    "interviewtime": "time",
    "inserttime": "time",
    "timezone": "timezone",
    "duration": "duration",
    "interviewer": "interviewer",
    "interviewername": "interviewer",
    "meetinglink": "meeting_link",
    "link": "meeting_link",
    "zoomlink": "meeting_link",
    "meetingurl": "meeting_link",
    "mode": "mode",
    "interviewmode": "mode",
    "interviewtype": "mode",
    "salary": "salary",
    "ctc": "salary",
    "startdate": "start_date",
    "joiningdate": "start_date",
}


def _clean(value: Any) -> str:
    return str(value).strip() if value not in (None, "") else ""


def is_valid_email(value: str | None) -> bool:
    address = parseaddr(_clean(value))[1]
    return bool(address) and bool(_EMAIL_PATTERN.match(address))


# Reserved by RFC 2606 / RFC 6761 precisely so they can never resolve. An
# address in one of these is syntactically fine and permanently
# undeliverable -- SMTP accepts the message and it bounces later, which is
# why storing one looked like it worked right up until nobody got the mail.
_UNDELIVERABLE_DOMAINS = (
    "example.com", "example.org", "example.net",
    "example", "invalid", "test", "localhost", "local",
)


def is_deliverable_email(value: str | None) -> bool:
    """Valid syntax AND not a reserved placeholder domain."""
    if not is_valid_email(value):
        return False
    domain = parseaddr(_clean(value))[1].rsplit("@", 1)[-1].lower()
    if domain in _UNDELIVERABLE_DOMAINS:
        return False
    return not any(domain.endswith("." + tld) for tld in _UNDELIVERABLE_DOMAINS)


def usable_email_or_blank(value: str | None) -> str:
    """The address if mail could actually reach it, otherwise "".

    Blank is deliberately preferred over a synthesised placeholder: an
    empty field shows up as a candidate who needs an address, whereas a
    fabricated one silently swallows every email sent to them.
    """
    address = parseaddr(_clean(value))[1]
    return address.lower() if is_deliverable_email(address) else ""


def resolve_sender_email(hr_email: str | None = None) -> str:
    """Return the address the candidate should see, preferring the signed-in HR user."""
    address = parseaddr(_clean(hr_email))[1]
    if is_valid_email(address):
        return address
    return _clean(settings.smtp_from_email)


def resolve_sender_name(hr_name: str | None = None) -> str:
    return _clean(hr_name) or DEFAULT_SENDER_NAME


def format_from_header(hr_email: str | None = None, hr_name: str | None = None) -> str:
    """Build a ``From`` header of the form ``HR Recruitment Team <hr@gmail.com>``."""
    return formataddr((resolve_sender_name(hr_name), resolve_sender_email(hr_email)))


def signature_lines(hr_email: str | None = None, hr_name: str | None = None) -> list[str]:
    """Signature used at the bottom of every draft and every sent email."""
    sender_email = resolve_sender_email(hr_email)
    lines = ["Best regards,", resolve_sender_name(hr_name), settings.company_name]
    if sender_email:
        lines.append(sender_email)
    return lines


def signature_block(hr_email: str | None = None, hr_name: str | None = None) -> str:
    return "\n".join(signature_lines(hr_email, hr_name))


def has_sign_off(body: str) -> bool:
    return bool(_SIGN_OFF_PATTERN.search(body or ""))


def build_context(
    candidate: dict[str, Any] | None = None,
    job: dict[str, Any] | None = None,
    interview: dict[str, Any] | None = None,
    hr_email: str | None = None,
    hr_name: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Collect the real values used to resolve placeholders and to prompt the model."""
    candidate = candidate or {}
    job = job or {}
    interview = interview or {}

    candidate_name = _clean(candidate.get("name")) or "Candidate"
    context: dict[str, str] = {
        "company": settings.company_name,
        "sender_name": resolve_sender_name(hr_name),
        "sender_email": resolve_sender_email(hr_email),
        "sender_title": resolve_sender_name(hr_name),
        "candidate_name": candidate_name,
        "candidate_first_name": candidate_name.split()[0] if candidate_name else "Candidate",
        "job_title": _clean(job.get("title")),
        "department": _clean(job.get("department")),
        "location": _clean(job.get("location")),
        "round": _clean(interview.get("round")),
        "date": _clean(interview.get("date")),
        "time": _clean(interview.get("time")),
        "timezone": _clean(interview.get("timezone")),
        "duration": _clean(interview.get("duration")),
        "interviewer": _clean(interview.get("recruiter_name")) or _clean(interview.get("interviewer_name")),
        "meeting_link": _clean(interview.get("meeting_link")),
        "mode": _clean(interview.get("type")) or _clean(interview.get("meeting_platform")),
    }
    if extra:
        context.update({key: _clean(value) for key, value in extra.items()})
    return context


def _tidy(text: str) -> str:
    """Remove the debris left behind when an unresolved placeholder is dropped."""
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+([,.;:!?])", r"\1", text)
    text = re.sub(r"(^|\n)[ \t]*[,.;:][ \t]*", r"\1", text)
    text = re.sub(r"\n[ \t]+\n", "\n\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def resolve_placeholders(text: str, context: dict[str, str]) -> str:
    """Swap ``[Company Name]``-style placeholders for real values, dropping the rest."""
    if not text:
        return ""

    def substitute(match: re.Match[str]) -> str:
        label = match.group(1)
        key = _PLACEHOLDER_KEYS.get(re.sub(r"[^a-z]", "", label.lower()))
        if key:
            value = _clean(context.get(key))
            if value:
                return value
            return ""
        # Unknown placeholder: keep genuine bracketed prose, drop template debris.
        if re.search(r"insert|your|company|name|title|date|time|link|here|tbd|xx", label, re.IGNORECASE):
            return ""
        return match.group(0)

    return _tidy(_PLACEHOLDER_PATTERN.sub(substitute, text))


def finalize_draft(
    subject: str,
    body: str,
    context: dict[str, str],
    hr_email: str | None = None,
    hr_name: str | None = None,
) -> tuple[str, str]:
    """Resolve placeholders and guarantee exactly one correct signature."""
    subject = resolve_placeholders(_clean(subject), context)
    body = resolve_placeholders(_clean(body), context)

    if has_sign_off(body):
        # Replace whatever the model signed off with so the real HR details are used.
        match = list(_SIGN_OFF_PATTERN.finditer(body))[-1]
        body = body[: match.start()].rstrip()

    body = f"{body}\n\n{signature_block(hr_email, hr_name)}"
    return subject, _tidy(body)


def ensure_signature(body: str, hr_email: str | None = None, hr_name: str | None = None) -> str:
    """Append the HR signature only when the body does not already sign off.

    Draft bodies come out of `finalize_draft` already signed, so this keeps the
    send paths from stacking a second "Best regards" block onto an edited draft.
    """
    body = _clean(body)
    if has_sign_off(body):
        return body
    return f"{body}\n\n{signature_block(hr_email, hr_name)}" if body else signature_block(hr_email, hr_name)
