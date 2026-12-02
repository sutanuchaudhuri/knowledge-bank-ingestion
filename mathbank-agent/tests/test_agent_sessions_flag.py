import pytest

import session_config


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch):
    monkeypatch.setattr(session_config, "dotenv_values", lambda path: {})
    monkeypatch.delenv("AGENT_SESSIONS_STORE", raising=False)


def test_postgres_stays_the_default():
    assert session_config.agent_sessions_store() == "postgres"


def test_dynamodb_is_selected_by_the_flag(monkeypatch):
    monkeypatch.setenv("AGENT_SESSIONS_STORE", " DynamoDB ")
    assert session_config.agent_sessions_store() == "dynamodb"


def test_the_flag_comes_from_the_dotenv_files_too(monkeypatch):
    monkeypatch.setattr(session_config, "dotenv_values", lambda path: {"AGENT_SESSIONS_STORE": "dynamodb"})
    assert session_config.agent_sessions_store() == "dynamodb"
    monkeypatch.setenv("AGENT_SESSIONS_STORE", "postgres")           # the shell wins, like the Postgres settings
    assert session_config.agent_sessions_store() == "postgres"


def test_an_unknown_backend_is_refused(monkeypatch):
    monkeypatch.setenv("AGENT_SESSIONS_STORE", "sqlite")
    with pytest.raises(RuntimeError, match="postgres or dynamodb"):
        session_config.agent_sessions_store()
