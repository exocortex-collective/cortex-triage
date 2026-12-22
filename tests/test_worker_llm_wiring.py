"""The key's path from the environment to the LLM client.

Mutants that survived the suite before these tests existed: dropping
`api_key=` from the client call, forcing the env read to None in `main()`,
dropping `llm_api_key=` from the `Config(...)` call, and replacing
`build_llm_client(config)` with a bare `LLMClient(config.llm_url)`. Each is a
deploy that authenticates to nothing while looking healthy.
"""

from __future__ import annotations

import dataclasses
import sys
from typing import Any

import pytest

from triage.services import worker
from triage.services.llm_credential import InvalidAPIKey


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

    def test_an_unsendable_key_in_config_never_reaches_the_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, Any] = {}

        class FakeLLMClient:
            def __init__(self, base_url: str, api_key: str | None = None) -> None:
                seen["api_key"] = api_key

        monkeypatch.setattr(worker, "LLMClient", FakeLLMClient)

        with pytest.raises(InvalidAPIKey):
            worker.build_llm_client(_config(llm_api_key="SECRET\x00ab"))

        assert seen == {}

    @pytest.mark.parametrize(
        ("configured", "expected"),
        [("  sk-padded  ", "sk-padded"), ("   ", None), ("", None)],
        ids=["padded", "spaces", "empty"],
    )
    def test_the_sink_uses_the_parsed_key_not_the_raw_one(
        self,
        monkeypatch: pytest.MonkeyPatch,
        configured: str,
        expected: str | None,
    ) -> None:
        seen: dict[str, Any] = {}

        class FakeLLMClient:
            def __init__(self, base_url: str, api_key: str | None = None) -> None:
                seen["api_key"] = api_key

        monkeypatch.setattr(worker, "LLMClient", FakeLLMClient)

        worker.build_llm_client(_config(llm_api_key=configured))

        assert seen["api_key"] == expected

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


class TestMainThreadsTheKey:
    """main()'s own wiring, which no test reached before.

    Three mutants survived the whole suite without this: the env read replaced
    by None, `llm_api_key=` dropped from the Config call, and
    `build_llm_client(config)` replaced by a bare `LLMClient(config.llm_url)`.
    Each is a deploy that authenticates to nothing and looks healthy.
    """

    @staticmethod
    def _run_main(monkeypatch: pytest.MonkeyPatch, key: str | None) -> dict[str, Any]:
        """Drive the real main() with --once, stubbing only what leaves the process."""
        env = {
            "POSTGRES_HOST": "db.invalid",
            "POSTGRES_DB": "cortex",
            "POSTGRES_USER": "cortex",
            "POSTGRES_PASSWORD": "pw",
            "DUCKDB_API_URL": "http://duck.invalid:8081",
            "GMAIL_TOKEN_PATH": "/dev/null",
            "LLM_URL": "http://llm.invalid:4000",
        }
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        if key is None:
            monkeypatch.delenv("LLM_API_KEY", raising=False)
        else:
            monkeypatch.setenv("LLM_API_KEY", key)

        monkeypatch.setattr(sys, "argv", ["triage-worker", "--once"])
        monkeypatch.setattr(worker, "start_metrics_server", lambda **kw: None)
        monkeypatch.setattr(worker, "ensure_config_schema", lambda c: None)
        monkeypatch.setattr(worker, "load_initial_config", lambda c: ([], 1))
        monkeypatch.setattr(worker, "validate_rules", lambda r: [])
        monkeypatch.setattr(worker, "GmailClient", lambda path: object())
        monkeypatch.setattr(worker.signal, "signal", lambda *a: None)

        seen: dict[str, Any] = {}

        class FakeLLMClient:
            def __init__(self, base_url: str, api_key: str | None = None) -> None:
                seen["api_key"] = api_key

        class FakeWorker:
            def __init__(self, config: Any, *a: Any, **kw: Any) -> None:
                seen["config"] = config

            def run_once(self) -> tuple[int, int]:
                return (0, 0)

            def close(self) -> None:
                return None

        monkeypatch.setattr(worker, "LLMClient", FakeLLMClient)
        monkeypatch.setattr(worker, "TriageWorker", FakeWorker)
        return seen

    def test_the_env_key_reaches_both_config_and_the_client(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        seen = self._run_main(monkeypatch, "sk-main")

        with pytest.raises(SystemExit) as exit_info:
            worker.main()

        assert exit_info.value.code == 0
        assert seen["config"].llm_api_key == "sk-main"
        assert seen["api_key"] == "sk-main"
        assert "set but blank" not in capsys.readouterr().err

    def test_no_key_stays_none_end_to_end(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A keyless ollama endpoint must still start, and say nothing."""
        seen = self._run_main(monkeypatch, None)

        with pytest.raises(SystemExit) as exit_info:
            worker.main()

        assert exit_info.value.code == 0
        assert seen["config"].llm_api_key is None
        assert seen["api_key"] is None
        # Absent, not just present-when-blank: without this, dropping either
        # conjunct of main()'s blank test survives the whole suite.
        assert "set but blank" not in capsys.readouterr().err

    def test_an_unsendable_key_exits_instead_of_running_unauthenticated(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The worker's LLM leg is required, so a bad key is fatal here even
        though similarity.py only warns.
        """
        seen = self._run_main(monkeypatch, "sk-main\nX-Evil: 1")

        with pytest.raises(SystemExit) as exit_info:
            worker.main()

        assert exit_info.value.code == 1
        assert "config" not in seen
        # Real stderr, not structlog.testing.capture_logs: main() calls
        # configure_logging(), which replaces the processor chain, so
        # capture_logs collects nothing here.
        streams = capsys.readouterr()
        assert "cannot be sent in a header" in streams.err
        # Both streams: a key printed to stdout leaks just as well.
        assert "sk-main" not in streams.err + streams.out
        assert "X-Evil" not in streams.err + streams.out

    @pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
    def test_a_blank_key_starts_unauthenticated_and_says_so_once(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        blank: str,
    ) -> None:
        seen = self._run_main(monkeypatch, blank)

        with pytest.raises(SystemExit) as exit_info:
            worker.main()

        assert exit_info.value.code == 0
        assert seen["config"].llm_api_key is None
        assert seen["api_key"] is None
        written = capsys.readouterr().err
        assert written.count("set but blank") == 1
