"""OpenAI is the only runtime AI provider; a misconfigured provider fails instead of falling back."""

import os
from pathlib import Path

from dotenv import dotenv_values
from openai import OpenAI


def provider_name() -> str:
    root = Path(__file__).resolve().parents[3]
    root_values = dotenv_values(root / ".env", interpolate=False)
    service_values = dotenv_values(root / "mathbank-rest/.env", interpolate=False)
    provider = (
        root_values.get("MATHBANK_RUNTIME_AI_PROVIDER")
        or service_values.get("MATHBANK_RUNTIME_AI_PROVIDER")
        or "openai"
    )
    if provider != "openai":
        raise RuntimeError("MATHBANK_RUNTIME_AI_PROVIDER must be openai")
    return provider


def model_name() -> str:
    root = Path(__file__).resolve().parents[3]
    root_values = dotenv_values(root / ".env", interpolate=False)
    rest_values = dotenv_values(root / "mathbank-rest/.env", interpolate=False)
    agent_values = dotenv_values(root / "mathbank-agent/.env", interpolate=False)
    model = (
        root_values.get("MATHBANK_RUNTIME_AI_MODEL")
        or rest_values.get("MATHBANK_RUNTIME_AI_MODEL")
        or agent_values.get("MATHBANK_AGENT_MODEL")
        or "openai/gpt-4o-mini"
    )
    if "/" in model and not model.startswith("openai/"):
        raise RuntimeError("The OpenAI runtime requires an OpenAI model")
    return model.removeprefix("openai/")


def client() -> OpenAI:
    provider_name()
    return speech_client()


def speech_client() -> OpenAI:
    """Use the same file-only OpenAI credentials and endpoint settings as the tutor agent."""
    from mathbank_rest.project_credentials import configure_openai

    key = configure_openai()
    base = os.environ.get("OPENAI_API_BASE") or os.environ.get("OPENAI_BASE_URL")
    return OpenAI(api_key=key, base_url=base, max_retries=0, timeout=90)
