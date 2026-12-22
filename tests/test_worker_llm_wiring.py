"""The key's path from the environment to the LLM client.

Four mutants survived the suite before these tests existed: dropping
`api_key=` from the client call, forcing `llm_api_key = None` in `main()`,
dropping `llm_api_key=` from the `Config(...)` call, and removing the field.
Each of those is a deploy that authenticates to nothing while looking healthy.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from triage.services import worker


def _config(**overrides: Any) -> worker.Config:
    base: dict[str, Any] = {
        "postgres_host": "db.invalid",
        "postgres_port": 5432,
        "postgres_db": "cortex",
        "postgres_user": "cortex",
        "postgres_password": "pw",
        "duckdb_api_url": "http://duck.invalid:8081",
        "llm_url": "http://llm.invalid:4000",
        "gmail_token_path": "/dev/null",
    }
    base.update(overrides)
    return worker.Config(**base)


class TestEnvLlmApiKey:
    def test_reads_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LLM_API_KEY", "sk-from-env")
        assert worker.env_llm_api_key() == "sk-from-env"

    def test_none_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        assert worker.env_llm_api_key() is None


class TestBuildLlmClient:
    def test_the_key_reaches_the_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, Any] = {}

        class FakeLLMClient:
            def __init__(self, base_url: str, api_key: str | None = None) -> None:
                seen["base_url"] = base_url
                seen["api_key"] = api_key

        monkeypatch.setattr(worker, "LLMClient", FakeLLMClient)

        worker.build_llm_client(_config(llm_api_key="sk-wired"))

        assert seen == {"base_url": "http://llm.invalid:4000", "api_key": "sk-wired"}

    def test_absent_key_stays_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No key must mean no header, not an empty one: ollama needs none."""
        seen: dict[str, Any] = {}

        class FakeLLMClient:
            def __init__(self, base_url: str, api_key: str | None = None) -> None:
                seen["api_key"] = api_key

        monkeypatch.setattr(worker, "LLMClient", FakeLLMClient)

        worker.build_llm_client(_config())

        assert seen["api_key"] is None


class TestConfigDoesNotReprSecrets:
    """A Config in a log line or a traceback must not carry credentials."""

    def test_secret_fields_are_repr_false(self) -> None:
        by_name = {f.name: f for f in dataclasses.fields(worker.Config)}
        assert by_name["llm_api_key"].repr is False
        assert by_name["postgres_password"].repr is False

    def test_repr_omits_the_values(self) -> None:
        text = repr(_config(llm_api_key="sk-secret", postgres_password="pw-secret"))
        assert "sk-secret" not in text
        assert "pw-secret" not in text
