import logging
from collections import OrderedDict
from typing import Optional

from backend.scripts.services.ollama_service import OllamaService, OllamaServiceError, ollama_service

logger = logging.getLogger(__name__)

# Bounded per-session history stored in memory.
# In production, replace with Redis/DB-backed sessions.
_session_histories: "OrderedDict[str, list[dict]]" = OrderedDict()
# Turns answered without the model -- refusals, greetings, the navigation
# walkthroughs. They are deliberately kept OUT of the history above: a 1B
# model shown "I can only help with recruitment" as its own previous turn
# copies it onto the next question, however in-scope that question is. They
# are still tracked so the scope check knows the conversation had a turn
# before this one.
_session_side_channel: "OrderedDict[str, list[dict]]" = OrderedDict()
_MAX_HISTORY_LENGTH = 20
_MAX_SESSIONS = 100


class ChatService:
    """Business logic for the AI Copilot chat endpoint."""

    def __init__(self, ollama: OllamaService = ollama_service) -> None:
        self.ollama = ollama

    def _get_history(self, session_id: str) -> list[dict]:
        if session_id not in _session_histories:
            _session_histories[session_id] = []
            # Evict oldest session if we exceed the cap
            if len(_session_histories) > _MAX_SESSIONS:
                _session_histories.popitem(last=False)
        return _session_histories[session_id]

    def _append(self, session_id: str, role: str, content: str) -> None:
        history = self._get_history(session_id)
        history.append({"role": role, "content": content})
        # Keep history bounded per session
        if len(history) > _MAX_HISTORY_LENGTH:
            _session_histories[session_id] = history[-_MAX_HISTORY_LENGTH:]

    async def chat(self, session_id: str, message: str) -> str:
        """
        Process a user message and return the assistant's reply.

        Handles:
        - Session history retrieval and updates
        - Delegation to Ollama
        - Graceful error handling with user-friendly messages
        """
        if not message.strip():
            return "Please enter a message so I can help you."

        history = self._get_history(session_id)

        try:
            reply = await self.ollama.chat(message, history)
        except OllamaServiceError as exc:
            logger.warning("Chat error for session %s: %s", session_id, exc)
            return str(exc)
        except Exception as exc:
            logger.exception("Unexpected chat error for session %s", session_id)
            return "Sorry, I encountered an unexpected error. Please try again."

        self._append(session_id, "user", message)
        self._append(session_id, "assistant", reply)
        return reply

    async def chat_rag(
        self,
        session_id: str,
        original_message: str,
        rag_prompt: str,
        *,
        use_history: bool = True,
    ) -> str:
        """
        Process a user message using a RAG prompt.

        use_history=False re-asks with the earlier turns dropped. The RAG
        prompt already carries every record needed to answer, so a small model
        that echoed the shape of its previous reply gets a clean second try.
        """
        if not original_message.strip():
            return "Please enter a message so I can help you."

        history = self._get_history(session_id) if use_history else []

        try:
            reply = await self.ollama.chat_rag(rag_prompt, history)
        except OllamaServiceError as exc:
            logger.warning("Chat error for session %s: %s", session_id, exc)
            return str(exc)
        except Exception as exc:
            logger.exception("Unexpected chat error for session %s", session_id)
            return "Sorry, I encountered an unexpected error. Please try again."

        self._append(session_id, "user", original_message)
        self._append(session_id, "assistant", reply)
        return reply

    def drop_last_exchange(self, session_id: str) -> None:
        """Forget the most recent user/assistant pair.

        Called when a reply has to be re-asked: left in place, the discarded
        answer becomes the pattern the model copies on the next question.
        """
        history = _session_histories.get(session_id)
        if history:
            del history[-2:]

    def record_side_channel(self, session_id: str, message: str, reply: str) -> None:
        """Note a turn that was answered without the model, outside its history."""
        turns = _session_side_channel.setdefault(session_id, [])
        turns.append({"role": "user", "content": message})
        turns.append({"role": "assistant", "content": reply})
        if len(turns) > _MAX_HISTORY_LENGTH:
            _session_side_channel[session_id] = turns[-_MAX_HISTORY_LENGTH:]
        if len(_session_side_channel) > _MAX_SESSIONS:
            _session_side_channel.popitem(last=False)

    async def get_history(self, session_id: str) -> list[dict]:
        return list(self._get_history(session_id))

    def get_turns(self, session_id: str) -> list[dict]:
        """Everything said this session, model-answered or not.

        Used only to tell whether there is a previous turn for a short
        follow-up to refer back to -- never sent to the model.
        """
        return self._get_history(session_id) + _session_side_channel.get(session_id, [])

    def clear_history(self, session_id: str) -> None:
        _session_histories.pop(session_id, None)
        _session_side_channel.pop(session_id, None)


# Module-level singleton used by FastAPI routes
chat_service = ChatService()
