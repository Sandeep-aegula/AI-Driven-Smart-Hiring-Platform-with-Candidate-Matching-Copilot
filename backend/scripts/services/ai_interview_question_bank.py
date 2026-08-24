"""Fixed AI-interview question sets for the roles used in demos.

The live AI interview normally asks LLM-generated, adaptive questions. For the
Backend and Frontend openings the questions are pinned instead, so a demo run is
identical every time and the interviewer knows in advance what will be asked.

A role is matched on the job title. Any job that does not match keeps the normal
adaptive behaviour, so this changes nothing for the rest of the platform.
"""

from __future__ import annotations

BACKEND_QUESTIONS: list[str] = [
    "Walk me through how you would build a FastAPI endpoint that creates a new job posting, and how you would validate the data coming in.",
    "When would you make a FastAPI endpoint async instead of a normal def, and what goes wrong if you get that choice wrong?",
    "One of your API endpoints backed by MySQL has become slow. How do you find the cause and fix it?",
    "How do you handle errors in a REST API so the client gets a useful response instead of a 500?",
    "Tell me about a time you used Docker to run or ship a Python service, and what it solved for you.",
]

FRONTEND_QUESTIONS: list[str] = [
    "Walk me through how you would build a reusable React component for a candidate card showing a name, a role, and a match score.",
    "What is the difference between server-side and client-side rendering in Next.js, and how do you decide which one a page should use?",
    "Several components in your app need the same piece of data. How do you manage that state?",
    "How would you fetch data from an Express API in a React app, and how do you handle the loading and error states?",
    "Tell me about a time you worked with a designer or a backend developer to get a feature shipped.",
]

# (keywords that must appear in the job title, questions for that role)
_SCRIPTED_ROLES: list[tuple[tuple[str, ...], list[str]]] = [
    (("backend", "back-end", "back end"), BACKEND_QUESTIONS),
    (("frontend", "front-end", "front end"), FRONTEND_QUESTIONS),
]


def _normalize(text: str) -> str:
    return " ".join((text or "").lower().split())


def scripted_questions_for(job: dict | None) -> list[str] | None:
    """The pinned question set for this job, or None to use adaptive questions."""
    title = _normalize((job or {}).get("title", ""))
    if not title:
        return None
    for keywords, questions in _SCRIPTED_ROLES:
        if any(keyword in title for keyword in keywords):
            return questions
    return None


def next_scripted_question(job: dict | None, asked: list[str]) -> str | None:
    """The next pinned question that has not been asked yet, in order."""
    questions = scripted_questions_for(job)
    if not questions:
        return None
    already = {_normalize(question) for question in asked if question}
    for question in questions:
        if _normalize(question) not in already:
            return question
    return None
