from __future__ import annotations

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Type

from pydantic import BaseModel, ValidationError

from ..config import Settings

logger = logging.getLogger(__name__)


class LlmError(RuntimeError):
    pass


_executor = ThreadPoolExecutor(max_workers=3)


class GeminiJsonClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _client(self):
        try:
            from google import genai
        except ImportError as exc:
            raise LlmError("google-genai ist nicht installiert.") from exc
        return genai.Client(api_key=self.settings.google_api_key)

    def _generate_sync(self, prompt: str) -> str:
        """Synchronous Gemini call -- runs in thread pool to avoid blocking event loop."""
        client = self._client()
        response = client.models.generate_content(
            model=self.settings.gemini_model,
            contents=prompt,
        )
        return getattr(response, "text", "") or ""

    async def generate_json(self, prompt: str, schema: Type[BaseModel], *, max_retries: int = 2) -> BaseModel:
        """Call Gemini with retries. Gives Gemini up to 90 seconds total before giving up."""
        last_error = None
        for attempt in range(max_retries + 1):
            try:
                loop = asyncio.get_event_loop()
                text = await asyncio.wait_for(
                    loop.run_in_executor(_executor, self._generate_sync, prompt),
                    timeout=60,  # 60s per attempt
                )
                if not text:
                    raise LlmError("Gemini hat keinen Text zurückgegeben.")
                cleaned = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
                payload = json.loads(cleaned)
                return schema.model_validate(payload)
            except asyncio.TimeoutError:
                last_error = LlmError(f"Gemini Timeout (Versuch {attempt + 1}/{max_retries + 1})")
                logger.warning(f"Gemini Timeout bei Versuch {attempt + 1}, {'retry' if attempt < max_retries else 'aufgegeben'}")
            except json.JSONDecodeError as exc:
                last_error = LlmError(f"Gemini JSON parse error: {str(exc)[:100]}")
                logger.warning(f"Gemini JSON Error bei Versuch {attempt + 1}")
            except ValidationError as exc:
                last_error = LlmError(f"Gemini Schema error: {str(exc)[:100]}")
                logger.warning(f"Gemini Schema Error bei Versuch {attempt + 1}")
            except Exception as exc:
                last_error = exc
                logger.warning(f"Gemini Error bei Versuch {attempt + 1}: {exc}")
            if attempt < max_retries:
                await asyncio.sleep(2)  # Short pause before retry
        raise last_error or LlmError("Gemini hat nach allen Versuchen keinen brauchbaren Output geliefert.")
