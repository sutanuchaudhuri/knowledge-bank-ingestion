from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mathbank_rest import project_credentials, runtime_ai


def test_openai_client_uses_shared_loader_and_agent_endpoint(monkeypatch):
    monkeypatch.setenv("OPENAI_API_BASE", "https://example.test/v1")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://unused.test/v1")
    monkeypatch.setattr(project_credentials, "configure_openai", lambda: "synthetic-key")
    factory = MagicMock()
    monkeypatch.setattr(runtime_ai, "OpenAI", factory)
    runtime_ai.speech_client()
    factory.assert_called_once_with(
        api_key="synthetic-key",
        base_url="https://example.test/v1",
        max_retries=0,
        timeout=90,
    )


@pytest.mark.parametrize(
    "configured,expected",
    [
        ("openai/gpt-4o-mini", "gpt-4o-mini"),
        ("gpt-4.1-mini", "gpt-4.1-mini"),
    ],
)
def test_runtime_reuses_agent_model_configuration(monkeypatch, configured, expected):
    monkeypatch.setattr(runtime_ai, "provider_name", lambda: "openai")
    monkeypatch.setattr(
        runtime_ai,
        "dotenv_values",
        lambda path, **kwargs: (
            {"MATHBANK_AGENT_MODEL": configured}
            if Path(path).parent.name == "mathbank-agent"
            else {}
        ),
    )
    assert runtime_ai.model_name() == expected


def test_non_openai_provider_is_rejected(monkeypatch):
    monkeypatch.setattr(runtime_ai, "dotenv_values",
                        lambda path, **kwargs: {"MATHBANK_RUNTIME_AI_PROVIDER": "neon"})
    with pytest.raises(RuntimeError, match="must be openai"):
        runtime_ai.client()


def test_runtime_client_surfaces_openai_failures(monkeypatch):
    monkeypatch.setattr(runtime_ai, "provider_name", lambda: "openai")
    monkeypatch.setattr(
        runtime_ai, "speech_client", lambda: (_ for _ in ()).throw(RuntimeError("quota"))
    )
    with pytest.raises(RuntimeError, match="quota"):
        runtime_ai.client()
