"""Structured claim text requests using the configured provider.

Called by: apps/api/claim_threads.py:ask_creation_question() (generates line-item text if missing).
Flow: Uses Groq JSON mode first if GROQ_API_KEY is set, otherwise uses Gemini structured output.
"""
import json
from typing import TypeVar

from google.genai import errors, types
from pydantic import BaseModel, ValidationError

from packages.llm.gemini_receipts import VisionUnavailable, open_gemini_client
from packages.llm.groq_receipts import groq_config, request_groq_json

Result = TypeVar("Result", bound=BaseModel)


def read_claim_text(
    instruction: str, context: dict, schema: type[Result], error_message: str
) -> Result:
    data = json.dumps(context)
    api_key, model = groq_config()
    if api_key:
        return request_groq_json(
            api_key=api_key, model=model, schema=schema, instruction=instruction,
            content=[{"type": "text", "text": data}],
        )

    try:
        with open_gemini_client() as (client, model):
            response = client.models.generate_content(
                model=model, contents=[instruction, data],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json", response_schema=schema
                ),
            )
        return schema.model_validate_json(response.text or "")
    except (errors.APIError, ValidationError, OSError) as exc:
        raise VisionUnavailable(error_message) from exc
