"""The shared parse of LLM_API_KEY.

Each unusable shape here is one httpx would reject with the whole header value
quoted in the exception message, which is how a key reaches a log.
"""

from __future__ import annotations

import pytest

from triage.services.llm_credential import InvalidAPIKey, normalized_api_key


class TestNormalizedApiKey:
    def test_unset_is_none(self) -> None:
        """An endpoint that needs no key must stay usable."""
        assert normalized_api_key(None) is None

    def test_surrounding_whitespace_is_stripped(self) -> None:
        assert normalized_api_key("  sk-good\n") == "sk-good"

    def test_a_plain_key_passes_through(self) -> None:
        assert normalized_api_key("sk-good") == "sk-good"

    @pytest.mark.parametrize(
        "raw",
        ["", "   ", "\n", "\t"],
        ids=["empty", "spaces", "newline-only", "tab-only"],
    )
    def test_blank_is_rejected(self, raw: str) -> None:
        with pytest.raises(InvalidAPIKey, match="blank"):
            normalized_api_key(raw)

    @pytest.mark.parametrize(
        "raw",
        [
            "sk-a\nb",
            "sk-a\rb",
            "sk-a\tb",
            "sk-a b",
            "sk-a\x00b",
            "sk-a\x01b",
            "sk-a\x7fb",
            "sk-a b",
            "sk-aé",
        ],
        ids=[
            "newline",
            "carriage-return",
            "tab",
            "space",
            "nul",
            "control-x01",
            "del-x7f",
            "non-breaking-space",
            "non-ascii",
        ],
    )
    def test_unsendable_characters_are_rejected(self, raw: str) -> None:
        """Each of these either breaks h11 or encodes unpredictably.

        NUL is the one that matters most: it survives .strip() and is not
        whitespace, so the first version of this check let it through.
        """
        with pytest.raises(InvalidAPIKey) as exc:
            normalized_api_key(raw)
        assert "sk-a" not in str(exc.value)

    def test_the_error_never_carries_the_key(self) -> None:
        """The exception is logged; the key must not be in it."""
        with pytest.raises(InvalidAPIKey) as exc:
            normalized_api_key("sk-SUPERSECRET\nX-Evil: 1")
        assert "SUPERSECRET" not in str(exc.value)
