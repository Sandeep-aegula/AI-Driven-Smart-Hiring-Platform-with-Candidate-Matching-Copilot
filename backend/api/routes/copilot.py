import logging
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.scripts.services.chat_service import chat_service
from backend.scripts.services.copilot_answer_service import direct_answer
from backend.scripts.services.copilot_compose_service import (
    compose_job_description,
    jd_request,
)
from backend.scripts.services.context_retrieval_service import (
    CAPABILITY_REPLY,
    GREETING_REPLY,
    OUT_OF_SCOPE_REPLY,
    build_rag_prompt,
    detect_intent,
    is_capability_question,
    is_greeting,
    is_out_of_scope,
    looks_evasive,
    navigation_answer,
    retrieve_context,
)

logger = logging.getLogger(__name__)
router = APIRouter()


class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None
    current_page: Optional[str] = None


class ChatResponse(BaseModel):
    response: str


def _short_circuit(session_id: str, message: str, reply: str) -> ChatResponse:
    """Return a canned reply, noted outside the history the model sees.

    The turn is recorded so a later follow-up knows the conversation had a
    previous turn, but it is kept away from the model: shown its own refusal
    as the last thing it said, a 1B model repeats it on the next question no
    matter how squarely that question is about the pipeline.
    """
    chat_service.record_side_channel(session_id, message, reply)
    return ChatResponse(response=reply)


@router.post("/chat", response_model=ChatResponse)
async def chat_with_copilot(req: ChatRequest):
    """
    Simple chat endpoint for the AI Copilot.

    Frontend sends:
        { "message": "...", "session_id": "optional-session-id" }

    Backend:
        - Maintains per-session conversation history
        - Calls Ollama with system prompt + history + latest message
        - Returns plain text response
    """
    session_id = req.session_id or "default"
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    turns = chat_service.get_turns(session_id)

    # Small talk and "what can you do?" are answered rather than refused;
    # declining them reads as a broken bot.
    if is_greeting(req.message):
        return _short_circuit(session_id, req.message, GREETING_REPLY)
    if is_capability_question(req.message):
        return _short_circuit(session_id, req.message, CAPABILITY_REPLY)

    # A small local model will happily answer "who won the world cup" no
    # matter what the system prompt says, so anything that does not tie itself
    # to recruitment or to this app is refused here rather than being handed
    # to the model and hoping it declines. History is passed in so a short
    # follow-up ("why not him?") is still recognised as part of the thread.
    if await is_out_of_scope(req.message, turns):
        return _short_circuit(session_id, req.message, OUT_OF_SCOPE_REPLY)

    # "Write a job description for a Data Analyst" is a request to compose, not
    # to look something up. It has to be caught before both the navigation
    # answer and the RAG path: the RAG prompt forbids inventing anything, so
    # sent there the copilot answered by listing the jobs already on file.
    role = jd_request(req.message)
    if role is not None:
        try:
            drafted = await compose_job_description(role)
        except Exception as exc:
            logger.exception("Job-description composition failed: %s", exc)
            drafted = ("I couldn't draft that job description just now. Try again, or use "
                       "**Generate with AI** on the Jobs page.")
        return _short_circuit(session_id, req.message, drafted)

    # Counting rows, filtering them by date and reading a field off a record
    # are things code gets right every time and a 1B model does not, so the
    # common question shapes are answered from the database directly. Anything
    # not recognised returns None and carries on to the model below.
    try:
        exact = await direct_answer(req.message)
    except Exception as exc:
        logger.exception("Direct answer failed, falling back to the model: %s", exc)
        exact = None
    if exact:
        return _short_circuit(session_id, req.message, exact)

    # "Where do I upload a resume?" has one correct answer -- serve the steps
    # rather than letting a 1B model decide whether it is allowed to reply.
    # Anything that is really a question about records returns None here and
    # falls through to the RAG path below.
    direct = await navigation_answer(req.message)
    if direct:
        return _short_circuit(session_id, req.message, direct)

    try:
        # RAG context retrieval flow
        intents = await detect_intent(req.message)
        db_context = await retrieve_context(intents, req.message)
        rag_prompt = build_rag_prompt(req.message, db_context, req.current_page)
        
        reply = await chat_service.chat_rag(session_id, req.message, rag_prompt)

        # The question already passed the scope check, so a refusal -- or a
        # reply that is nothing but a page name -- is the model dodging, not a
        # verdict on the question. Ask once more with the earlier turns
        # dropped; the RAG prompt alone carries everything needed to answer.
        if looks_evasive(reply):
            logger.info("Copilot: evasive reply, retrying without history (%r)", reply[:120])
            chat_service.drop_last_exchange(session_id)
            reply = await chat_service.chat_rag(
                session_id, req.message, rag_prompt, use_history=False
            )
    except Exception as exc:
        logger.exception("Chat endpoint error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to process chat message.")

    return ChatResponse(response=reply)


@router.get("/session/{session_id}/history")
async def get_history(session_id: str):
    history = await chat_service.get_history(session_id)
    return {"history": history}


@router.get("/suggestions")
async def get_suggestions():
    return {
        "suggestions": [
            "Show top candidates for the Data Scientist role",
            "Write a rejection email for candidate ID 1",
            "Summarize the hiring pipeline status",
            "What is our current hiring velocity?",
            "Extract key skills from the latest uploaded resume",
            "Schedule interview feedback for tomorrow",
        ]
    }
