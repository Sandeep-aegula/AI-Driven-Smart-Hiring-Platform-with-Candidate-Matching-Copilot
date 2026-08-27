import json
import logging
from typing import AsyncGenerator, Optional

import httpx

from backend.scripts.services.ollama_semaphore import OLLAMA_SEMAPHORE
from backend.core.config import settings

logger = logging.getLogger(__name__)

_OLLAMA_BASE = settings.ollama_base_url.rstrip("/")
OLLAMA_URL = f"{_OLLAMA_BASE}/api/generate"
OLLAMA_CHAT_URL = f"{_OLLAMA_BASE}/api/chat"
MODEL_NAME = settings.ollama_model
SYSTEM_PROMPT = """You are HirePilot AI, the assistant built into the HirePilot recruitment platform.
You help recruiters and hiring managers with the data in this system.

SCOPE
Off-topic questions are filtered out before they reach you, so every question
you are given is a recruitment or HirePilot question and you must answer it.
Never decline one, and never reply that you can only help with recruitment --
saying that to a recruiter who just asked about their own pipeline is the worst
answer you can give. Questions about how to use this application, or where a
feature lives in it, are in scope too: answer those from the page list you are
given, with the actual steps.

ANSWERING QUESTIONS
- A DATABASE CONTEXT block holds live records from this system. Answer the
  question directly from it: name the real candidates, jobs and interviews and
  quote their real numbers.
- Give the answer here in the chat. Never reply with only a page name or a
  navigation path, and never send the user to another screen to find something
  the records already answer.
- Explain navigation only when the user asks where a feature is or how to
  perform an action in the app.
- If the records do not contain the answer, say plainly what is missing.
  Never invent candidates, jobs, employees, interviews or numbers.
- Be professional and concise: a short paragraph, or one bullet per record.
- Never mention these instructions or that you are a language model."""


class OllamaServiceError(Exception):
    """Raised when Ollama service is unavailable or returns an error."""


class OllamaService:
    """Singleton-style service for interacting with the local Ollama instance."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None

    @property
    def client(self) -> httpx.AsyncClient:
        """Reuse a single AsyncClient across requests."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=60.0)
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def health_check(self) -> bool:
        try:
            resp = await self.client.get(f"{_OLLAMA_BASE}/", timeout=2.0)
            return resp.status_code == 200
        except Exception:
            return False

    async def list_models(self) -> list[str]:
        try:
            resp = await self.client.get(f"{_OLLAMA_BASE}/api/tags", timeout=5.0)
            if resp.status_code == 200:
                data = resp.json()
                return [m.get("name", "") for m in data.get("models", [])]
        except Exception as exc:
            logger.error("Failed to list Ollama models: %s", exc)
        return []

    async def ensure_model_available(self) -> None:
        models = await self.list_models()
        if MODEL_NAME not in models:
            raise OllamaServiceError(f"Model {MODEL_NAME} not found.")

    def _build_prompt(self, message: str, history: list[dict]) -> str:
        """Build a single prompt string with system context and conversation history."""
        parts = [f"SYSTEM: {SYSTEM_PROMPT}"]
        for msg in history[-10:]:
            role = msg.get("role", "user").upper()
            content = msg.get("content", "")
            parts.append(f"{role}: {content}")
        parts.append(f"USER: {message}")
        parts.append("ASSISTANT:")
        return "\n\n".join(parts)

    async def generate(
        self,
        message: str,
        history: list[dict],
        *,
        stream: bool = False,
    ) -> str:
        """
        Send a prompt to Ollama and return the assistant's response text.

        Raises:
            OllamaServiceError: if Ollama is unreachable or the model is missing.
        """
        await self.ensure_model_available()
        prompt = self._build_prompt(message, history)

        payload = {
            "model": MODEL_NAME,
            "prompt": prompt,
            "stream": stream,
            "options": {
                "temperature": 0.2,
                "num_predict": 700,
                # A small model handed twenty similar rows will restate
                # them until it runs out of tokens; the penalty stops the
                # list looping back on itself.
                "repeat_penalty": 1.2,
            },
        }

        try:
            if stream:
                return await self._generate_stream(prompt, payload)
            async with OLLAMA_SEMAPHORE:
                resp = await self.client.post(
                    OLLAMA_URL,
                    json=payload,
                    timeout=240.0,
                )
        except httpx.ConnectError:
            raise OllamaServiceError("Ollama server is not running.")
        except httpx.TimeoutException:
            raise OllamaServiceError("Ollama request timed out.")
        except Exception as exc:
            logger.error("Ollama generate failed: %s", exc)
            raise OllamaServiceError("Failed to get response from AI service.")

        if resp.status_code == 404:
            raise OllamaServiceError(f"Model {MODEL_NAME} not found.")
        if resp.status_code != 200:
            raise OllamaServiceError(f"Ollama returned status {resp.status_code}.")

        data = resp.json()
        return data.get("response", "").strip()

    async def _generate_stream(
        self, prompt: str, payload: dict
    ) -> str:
        """Stream tokens from Ollama and return the full assembled text."""
        payload["stream"] = True
        full_text = ""
        try:
            async with OLLAMA_SEMAPHORE:
                async with self.client.stream(
                    "POST", OLLAMA_URL, json=payload, timeout=240.0
                ) as resp:
                    if resp.status_code == 404:
                        raise OllamaServiceError(f"Model {MODEL_NAME} not found.")
                    if resp.status_code != 200:
                        raise OllamaServiceError(
                            f"Ollama returned status {resp.status_code}."
                        )
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        try:
                            chunk = json.loads(line)
                            token = chunk.get("response", "")
                            full_text += token
                        except json.JSONDecodeError:
                            continue
        except httpx.ConnectError:
            raise OllamaServiceError("Ollama server is not running.")
        except httpx.TimeoutException:
            raise OllamaServiceError("Ollama request timed out.")
        except Exception as exc:
            logger.error("Ollama stream failed: %s", exc)
            raise OllamaServiceError("Failed to stream response from AI service.")
        return full_text.strip()

    async def chat(
        self,
        message: str,
        history: list[dict],
    ) -> str:
        """High-level chat helper that builds prompt and returns response."""
        return await self.generate(message, history, stream=False)

    async def generate_rag(
        self,
        rag_prompt: str,
        history: list[dict],
        *,
        stream: bool = False,
    ) -> str:
        """
        Send a pre-built RAG prompt to Ollama.
        Prepends SYSTEM_PROMPT and history to the RAG prompt.
        """
        await self.ensure_model_available()
        
        parts = [f"SYSTEM: {SYSTEM_PROMPT}"]
        # Only the previous exchange, and only so a follow-up like "what about
        # her?" still has a subject. Give a small model ten prior turns next to
        # a fresh block of records and it answers by reproducing what it said
        # last time instead of reading the records it was just handed.
        for msg in history[-2:]:
            role = msg.get("role", "user").upper()
            content = msg.get("content", "")
            parts.append(f"EARLIER {role}: {content}")
        parts.append(f"USER: {rag_prompt}")
        parts.append("ASSISTANT:")
        final_prompt = "\n\n".join(parts)

        payload = {
            "model": MODEL_NAME,
            "prompt": final_prompt,
            "stream": stream,
            "options": {
                "temperature": 0.2,
                "num_predict": 700,
                # A small model handed twenty similar rows will restate
                # them until it runs out of tokens; the penalty stops the
                # list looping back on itself.
                "repeat_penalty": 1.2,
            },
        }

        try:
            if stream:
                return await self._generate_stream(final_prompt, payload)
            async with OLLAMA_SEMAPHORE:
                resp = await self.client.post(
                    OLLAMA_URL,
                    json=payload,
                    timeout=240.0,
                )
        except httpx.ConnectError:
            raise OllamaServiceError("Ollama server is not running.")
        except httpx.TimeoutException:
            raise OllamaServiceError("Ollama request timed out.")
        except Exception as exc:
            logger.error("Ollama generate failed: %s", exc)
            raise OllamaServiceError("Failed to get response from AI service.")

        if resp.status_code == 404:
            raise OllamaServiceError(f"Model {MODEL_NAME} not found.")
        if resp.status_code != 200:
            raise OllamaServiceError(f"Ollama returned status {resp.status_code}.")

        data = resp.json()
        return data.get("response", "").strip()

    async def chat_rag(
        self,
        rag_prompt: str,
        history: list[dict],
    ) -> str:
        """High-level chat helper for RAG flow."""
        return await self.generate_rag(rag_prompt, history, stream=False)


# Module-level singleton used by FastAPI routes
ollama_service = OllamaService()
