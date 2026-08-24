"""Single, process-wide gate on Ollama access.

Every backend service that calls Ollama (job descriptions, resumes,
candidates, talent insights, the AI copilot, AI interviews...) used to fire
requests at it independently, with no coordination between them. Local
Ollama runs one CPU-bound generate call at a time regardless of how many
requests arrive concurrently, so two features being used around the same
time (e.g. someone generating a job description while a candidate is mid
AI-interview) would silently queue one request behind the other -- inside
the other request's own HTTP call, invisibly eating into ITS timeout budget.

The AI Interview flow is the most exposed to this: on a detected duplicate
question it retries the whole generation up to several times in a single
request, so if any of those calls gets stuck queued behind unrelated work,
the interview can blow its timeout and freeze on the candidate mid-session.

Import OLLAMA_SEMAPHORE and wrap every Ollama HTTP call with
`async with OLLAMA_SEMAPHORE:` so all such calls across every service are
serialized against each other, not just within one service.
"""
import asyncio

OLLAMA_SEMAPHORE = asyncio.Semaphore(1)
