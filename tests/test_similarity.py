"""Tests for Email Similarity Engine."""

from decimal import Decimal
from typing import Any

import httpx
import pytest
import structlog

from triage.services import similarity
from triage.services.similarity import (
    _extract_apple_merchant,
    extract_merchant_from_subject,
    group_by_similarity,
    match_body,
    match_subject,
)


@pytest.fixture(autouse=True)
def _no_ambient_llm_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """similarity reads LLM_URL at import, so a developer or CI runner with it
    set made every Apple-receipt test post to that endpoint -- measured at 106s
    against 0.79s, and it would have sent a real LLM_API_KEY there. Tests that
    want the LLM leg set LLM_URL themselves, after this.
    """
    monkeypatch.setattr(similarity, "LLM_URL", None)
    monkeypatch.setattr(similarity, "LLM_API_KEY", None)
    # A fresh logger per test. configure_logging() sets
    # cache_logger_on_first_use, so once a worker.main() test has run, this
    # module's logger binds to whichever LogCapture was active first and every
    # later capture_logs() block sees nothing. Alphabetical collection hid it:
    # 10 of 10 shuffled orderings failed.
    monkeypatch.setattr(similarity, "logger", structlog.get_logger())


class TestMatchSubject:
    """Tests for subject pattern matching."""

    def test_paypal_receipt_usd(self) -> None:
        """Test PayPal receipt with USD."""
        result = match_subject("Host Havoc Ltd.: $10.00 USD")
        assert result is not None
        assert result.template_name == "paypal_receipt"
        assert result.merchant == "Host Havoc Ltd."
        assert result.amount is not None
        assert result.amount.amount == Decimal("10.00")
        assert result.amount.currency == "USD"

    def test_paypal_receipt_eur(self) -> None:
        """Test PayPal receipt with EUR."""
        result = match_subject("Mango 3D: €9.99 EUR")
        assert result is not None
        assert result.template_name == "paypal_receipt"
        assert result.merchant == "Mango 3D"
        assert result.amount is not None
        assert result.amount.amount == Decimal("9.99")
        assert result.amount.currency == "EUR"

    def test_paypal_receipt_truncated_merchant(self) -> None:
        """Test PayPal receipt with truncated merchant name."""
        result = match_subject("Bright Market LLC db...: $10.50 USD")
        assert result is not None
        assert result.template_name == "paypal_receipt"
        # Should clean up the trailing dots
        assert result.merchant == "Bright Market LLC db"
        assert result.amount is not None
        assert result.amount.amount == Decimal("10.50")

    def test_paypal_receipt_large_amount(self) -> None:
        """Test PayPal receipt with large amount."""
        result = match_subject("The Home Depot: $216.40 USD")
        assert result is not None
        assert result.merchant == "The Home Depot"
        assert result.amount is not None
        assert result.amount.amount == Decimal("216.40")

    def test_paypal_auto_payment(self) -> None:
        """Test PayPal automatic payment notification."""
        result = match_subject(
            "You sent an automatic payment to Wikimedia Foundation, Inc."
        )
        assert result is not None
        assert result.template_name == "paypal_auto_payment"
        # Trailing period is stripped (sentence punctuation)
        assert result.merchant == "Wikimedia Foundation, Inc"
        assert result.amount is None

    def test_paypal_auto_payment_truncated(self) -> None:
        """Test PayPal automatic payment with truncated name."""
        result = match_subject("You sent an automatic payment to Wikimedia ...")
        assert result is not None
        assert result.template_name == "paypal_auto_payment"
        assert result.merchant == "Wikimedia"

    def test_apple_receipt(self) -> None:
        """Test Apple receipt."""
        result = match_subject("Your receipt from Apple.")
        assert result is not None
        assert result.template_name == "apple_receipt"
        # Merchant is always "Apple" for this template (set in match_subject)
        assert result.merchant == "Apple"

    def test_order_shipped(self) -> None:
        """Test order shipped notification."""
        result = match_subject("Your AMERICAN BUTTON M order is on its way")
        assert result is not None
        assert result.template_name == "order_shipped"
        assert result.merchant == "AMERICAN BUTTON M"

    def test_recurring_reactivated(self) -> None:
        """Test recurring payment reactivated status."""
        result = match_subject("Recurring Payment Reactivated")
        assert result is not None
        assert result.template_name == "recurring_reactivated"
        assert result.merchant is None

    def test_amount_changing(self) -> None:
        """Test automatic payment amount changing."""
        result = match_subject("Your automatic payment amount is changing")
        assert result is not None
        assert result.template_name == "amount_changing"

    def test_status_changed(self) -> None:
        """Test automatic payment status changed."""
        result = match_subject("Your automatic payment status has changed")
        assert result is not None
        assert result.template_name == "status_changed"

    def test_payment_authorized(self) -> None:
        """Test payment authorized."""
        result = match_subject("You authorized a payment")
        assert result is not None
        assert result.template_name == "payment_authorized"

    def test_unknown_pattern_returns_none(self) -> None:
        """Test that unknown patterns return None."""
        result = match_subject("Random email subject that doesn't match")
        assert result is None

    def test_paypal_receipt_no_cents(self) -> None:
        """Test PayPal receipt without cents."""
        result = match_subject("Some Merchant: $50 USD")
        assert result is not None
        assert result.amount is not None
        assert result.amount.amount == Decimal("50")


class TestExtractMerchantFromSubject:
    """Tests for the simplified merchant extraction function."""

    def test_paypal_receipt(self) -> None:
        """Test merchant extraction from PayPal receipt."""
        merchant, amount = extract_merchant_from_subject("Host Havoc Ltd.: $10.00 USD")
        assert merchant == "Host Havoc Ltd."
        assert amount is not None
        assert amount.amount == Decimal("10.00")
        assert amount.currency == "USD"

    def test_apple_receipt(self) -> None:
        """Test merchant extraction from Apple receipt."""
        merchant, amount = extract_merchant_from_subject("Your receipt from Apple.")
        assert merchant == "Apple"
        assert amount is None

    def test_auto_payment(self) -> None:
        """Test merchant extraction from auto-payment."""
        merchant, amount = extract_merchant_from_subject(
            "You sent an automatic payment to Netflix Inc."
        )
        # Trailing period is stripped (sentence punctuation)
        assert merchant == "Netflix Inc"
        assert amount is None

    def test_no_match(self) -> None:
        """Test no extraction when pattern doesn't match."""
        merchant, amount = extract_merchant_from_subject("Hello world")
        assert merchant is None
        assert amount is None


class TestGroupBySimilarity:
    """Tests for grouping emails by similarity."""

    def test_group_same_merchant(self) -> None:
        """Test that emails with same merchant are grouped."""
        emails = [
            {
                "gmail_id": "a1",
                "subject": "Host Havoc Ltd.: $10.00 USD",
                "date_header": "2025-12-19",
            },
            {
                "gmail_id": "a2",
                "subject": "Host Havoc Ltd.: $10.00 USD",
                "date_header": "2025-11-19",
            },
            {
                "gmail_id": "a3",
                "subject": "Host Havoc Ltd.: $10.00 USD",
                "date_header": "2025-10-19",
            },
        ]
        groups = group_by_similarity(emails, "service@paypal.com")

        assert len(groups) == 1
        group = groups[0]
        assert group.merchant == "Host Havoc Ltd."
        assert group.template_name == "paypal_receipt"
        assert len(group.gmail_ids) == 3
        assert len(group.amounts) == 3
        assert all(a.amount == Decimal("10.00") for a in group.amounts)

    def test_group_different_merchants(self) -> None:
        """Test that different merchants create different groups."""
        emails = [
            {
                "gmail_id": "a1",
                "subject": "Host Havoc Ltd.: $10.00 USD",
                "date_header": "2025-12-19",
            },
            {
                "gmail_id": "a2",
                "subject": "Bright Market LLC: $10.50 USD",
                "date_header": "2025-12-13",
            },
            {
                "gmail_id": "a3",
                "subject": "Apple Services: $2.99 USD",
                "date_header": "2025-12-14",
            },
        ]
        groups = group_by_similarity(emails, "service@paypal.com")

        assert len(groups) == 3
        merchants = {g.merchant for g in groups}
        assert "Host Havoc Ltd." in merchants
        assert "Bright Market LLC" in merchants
        assert "Apple Services" in merchants

    def test_group_mixed_patterns(self) -> None:
        """Test grouping with different pattern types."""
        emails = [
            {
                "gmail_id": "a1",
                "subject": "Host Havoc Ltd.: $10.00 USD",
                "date_header": "2025-12-19",
            },
            {
                "gmail_id": "a2",
                "subject": "Recurring Payment Reactivated",
                "date_header": "2025-11-20",
            },
            {
                "gmail_id": "a3",
                "subject": "You authorized a payment",
                "date_header": "2025-11-10",
            },
        ]
        groups = group_by_similarity(emails, "service@paypal.com")

        assert len(groups) == 3
        template_names = {g.template_name for g in groups}
        assert "paypal_receipt" in template_names
        assert "recurring_reactivated" in template_names
        assert "payment_authorized" in template_names

    def test_group_varying_amounts(self) -> None:
        """Test that varying amounts are captured in the group."""
        emails = [
            {
                "gmail_id": "a1",
                "subject": "Apple Services: $2.99 USD",
                "date_header": "2025-12-14",
            },
            {
                "gmail_id": "a2",
                "subject": "Apple Services: $7.35 USD",
                "date_header": "2025-12-13",
            },
            {
                "gmail_id": "a3",
                "subject": "Apple Services: $5.99 USD",
                "date_header": "2025-12-08",
            },
        ]
        groups = group_by_similarity(emails, "service@paypal.com")

        assert len(groups) == 1
        group = groups[0]
        assert group.merchant == "Apple Services"
        assert len(group.amounts) == 3
        amounts = [a.amount for a in group.amounts]
        assert Decimal("2.99") in amounts
        assert Decimal("7.35") in amounts
        assert Decimal("5.99") in amounts

    def test_group_unknown_patterns(self) -> None:
        """Test that unknown patterns are grouped separately."""
        emails = [
            {
                "gmail_id": "a1",
                "subject": "Host Havoc Ltd.: $10.00 USD",
                "date_header": "2025-12-19",
            },
            {
                "gmail_id": "a2",
                "subject": "Random unknown subject",
                "date_header": "2025-12-10",
            },
            {
                "gmail_id": "a3",
                "subject": "Another random subject",
                "date_header": "2025-12-05",
            },
        ]
        groups = group_by_similarity(emails, "service@paypal.com")

        # Should have paypal_receipt group and unknown group
        assert len(groups) == 2
        unknown_groups = [g for g in groups if g.template_name == "unknown"]
        assert len(unknown_groups) == 1
        assert len(unknown_groups[0].gmail_ids) == 2


class TestRealWorldExamples:
    """Tests using real-world PayPal email examples."""

    def test_full_paypal_analysis(self) -> None:
        """Test analyzing a batch of real PayPal subjects."""
        emails = [
            {
                "gmail_id": "1",
                "subject": "Host Havoc Ltd.: $10.00 USD",
                "date_header": "2025-12-19",
            },
            {
                "gmail_id": "2",
                "subject": "Launch Pad Payment S...: $15.00 USD",
                "date_header": "2025-12-16",
            },
            {
                "gmail_id": "3",
                "subject": "Apple Services: $2.99 USD",
                "date_header": "2025-12-14",
            },
            {
                "gmail_id": "4",
                "subject": "Apple Services: $7.35 USD",
                "date_header": "2025-12-13",
            },
            {
                "gmail_id": "5",
                "subject": "Bright Market LLC db...: $10.50 USD",
                "date_header": "2025-12-13",
            },
            {
                "gmail_id": "6",
                "subject": "Disney Plus: $36.01 USD",
                "date_header": "2025-12-02",
            },
            {
                "gmail_id": "7",
                "subject": "Host Havoc Ltd.: $10.00 USD",
                "date_header": "2025-11-19",
            },
            {
                "gmail_id": "8",
                "subject": "Bright Market LLC db...: $10.50 USD",
                "date_header": "2025-11-13",
            },
            {
                "gmail_id": "9",
                "subject": "Host Havoc Ltd.: $10.00 USD",
                "date_header": "2025-10-19",
            },
            {
                "gmail_id": "10",
                "subject": "Bright Market LLC db...: $10.50 USD",
                "date_header": "2025-10-14",
            },
        ]

        groups = group_by_similarity(emails, "service@paypal.com")

        # Should have separate groups for each merchant
        merchants = {g.merchant: g for g in groups}

        # Host Havoc: 3 occurrences
        assert "Host Havoc Ltd." in merchants
        assert len(merchants["Host Havoc Ltd."].gmail_ids) == 3

        # Bright Market: 3 occurrences (truncated in subject)
        bright_market = [
            g for g in groups if g.merchant and "Bright Market" in g.merchant
        ]
        assert len(bright_market) == 1
        assert len(bright_market[0].gmail_ids) == 3

        # Apple Services: 2 occurrences
        assert "Apple Services" in merchants
        assert len(merchants["Apple Services"].gmail_ids) == 2

        # Disney Plus: 1 occurrence
        assert "Disney Plus" in merchants
        assert len(merchants["Disney Plus"].gmail_ids) == 1

        # Launch Pad: 1 occurrence
        launch_pad = [g for g in groups if g.merchant and "Launch Pad" in g.merchant]
        assert len(launch_pad) == 1


class TestExtractAppleMerchant:
    """Tests for Apple merchant extraction from email bodies."""

    def test_icloud_200gb(self) -> None:
        """Test iCloud+ 200GB extraction."""
        body = "| iCloudiCloud+ with 200 GB (Monthly) | $2.99"
        result = _extract_apple_merchant(body)
        assert result == "iCloud+ 200GB"

    def test_icloud_50gb(self) -> None:
        """Test iCloud+ 50GB extraction."""
        body = "Your subscription to iCloud+ with 50 GB has been renewed."
        result = _extract_apple_merchant(body)
        assert result == "iCloud+ 50GB"

    def test_plex_pass(self) -> None:
        """Test Plex Pass extraction."""
        body = "| Plex: Stream Live TV ChannelsMonthly Plex Pass | $6.99"
        result = _extract_apple_merchant(body)
        assert result == "Plex Pass"

    def test_applecare_ipad_mini(self) -> None:
        """Test AppleCare+ iPad Mini extraction."""
        body = "AppleCare+ for IPAD MINI 5,WIFI,64GB | $3.49"
        result = _extract_apple_merchant(body)
        assert result == "AppleCare+ Ipad Mini"

    def test_applecare_ipad_pro(self) -> None:
        """Test AppleCare+ iPad Pro extraction."""
        body = "AppleCare+ coverage for IPAD PRO,11,CELL | $5.99"
        result = _extract_apple_merchant(body)
        assert result == "AppleCare+ Ipad Pro"

    def test_applecare_without_device(self) -> None:
        """Test AppleCare+ without device info falls back to generic."""
        body = "Your AppleCare+ coverage has been renewed."
        result = _extract_apple_merchant(body)
        assert result == "AppleCare+"

    def test_fallback_extraction(self) -> None:
        """Test fallback extraction from table marker."""
        body = "| SomeApp Premium | $4.99"
        result = _extract_apple_merchant(body)
        assert result == "SomeApp Premium"

    def test_no_match_returns_none(self) -> None:
        """Test that non-matching body returns None."""
        body = "Thank you for your purchase."
        result = _extract_apple_merchant(body)
        assert result is None


class TestMatchBody:
    """Tests for body pattern matching."""

    def test_apple_receipt_match(self) -> None:
        """Test matching Apple receipt email."""
        body = "| iCloudiCloud+ with 200 GB (Monthly) | $2.99"
        result = match_body(
            sender="no_reply@email.apple.com",
            subject="Your receipt from Apple.",
            body_text=body,
        )
        assert result is not None
        assert result.template_name == "apple_receipt"
        assert result.merchant == "iCloud+ 200GB"
        assert result.amount is not None
        assert result.amount.amount == Decimal("2.99")

    def test_apple_receipt_with_applecare(self) -> None:
        """Test Apple receipt with AppleCare+ product."""
        body = "AppleCare+ for IPAD MINI 5 | $3.49"
        result = match_body(
            sender="no_reply@email.apple.com",
            subject="Your receipt from Apple.",
            body_text=body,
        )
        assert result is not None
        assert result.merchant == "AppleCare+ Ipad Mini"
        assert result.amount is not None
        assert result.amount.amount == Decimal("3.49")

    def test_wrong_sender_no_match(self) -> None:
        """Test that wrong sender doesn't match Apple pattern."""
        body = "| iCloud+ with 200 GB | $2.99"
        result = match_body(
            sender="other@example.com",
            subject="Your receipt from Apple.",
            body_text=body,
        )
        assert result is None

    def test_wrong_subject_no_match(self) -> None:
        """Test that wrong subject doesn't match Apple pattern."""
        body = "| iCloud+ with 200 GB | $2.99"
        result = match_body(
            sender="no_reply@email.apple.com",
            subject="Different subject line",
            body_text=body,
        )
        assert result is None


class TestAppleMerchantLLMAuth:
    """The LLM leg's credential and its failure reporting."""

    # Reaches the LLM leg (a "| product |" line) AND has a regex fallback, so a
    # failed LLM call is visible as "fell back", not as "returned nothing".
    BODY = "| iCloudiCloud+ with 200 GB (Monthly) | $2.99"

    @staticmethod
    def _capture(
        monkeypatch: pytest.MonkeyPatch, status: int, key: str | None
    ) -> list[dict[str, Any]]:
        """Drive the real function with a stubbed network boundary."""
        sent: list[dict[str, Any]] = []

        def fake_post(url: str, **kwargs: Any) -> httpx.Response:
            sent.append(kwargs)
            return httpx.Response(status, json={}, request=httpx.Request("POST", url))

        monkeypatch.setattr(similarity.httpx, "post", fake_post)
        monkeypatch.setattr(similarity, "LLM_URL", "http://llm.invalid:4000")
        monkeypatch.setattr(similarity, "LLM_API_KEY", key)
        return sent

    def test_401_is_logged_with_its_status(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A 401 names the status in a warning instead of failing silently."""
        self._capture(monkeypatch, 401, "sk-test")

        with structlog.testing.capture_logs() as logs:
            result = _extract_apple_merchant(self.BODY)

        assert result == "iCloud+ 200GB"
        warnings = [entry["event"] for entry in logs if entry["log_level"] == "warning"]
        assert len(warnings) == 1, warnings
        assert "401" in warnings[0]

    def test_a_configured_key_is_sent_as_bearer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The key reaches the request."""
        sent = self._capture(monkeypatch, 200, "sk-test")

        _extract_apple_merchant(self.BODY)

        assert len(sent) == 1
        assert sent[0]["headers"] == {"Authorization": "Bearer sk-test"}

    def test_no_key_sends_no_authorization_header(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ollama direct needs none; an empty header must not be invented."""
        sent = self._capture(monkeypatch, 200, None)

        _extract_apple_merchant(self.BODY)

        assert sent[0]["headers"] == {}

    @pytest.mark.parametrize(
        "secret",
        [
            "sk-secret\nonly-newline",
            "sk-secret\ronly-cr",
            "sk-secret\tonly-tab",
            "sk-secret only-space",
            "sk-secret\x00only-nul",
        ],
        ids=["newline", "cr", "tab", "space", "nul"],
    )
    def test_an_unsendable_key_is_refused_and_never_logged(
        self, monkeypatch: pytest.MonkeyPatch, secret: str
    ) -> None:
        """One character class per case: a single key carrying several cannot
        say which one the guard is actually pinning.
        """
        sent = self._capture(monkeypatch, 200, secret)

        with structlog.testing.capture_logs() as logs:
            _extract_apple_merchant(self.BODY)

        assert sent[0]["headers"] == {}
        assert all("sk-secret" not in str(entry) for entry in logs), logs
        assert any(entry["log_level"] == "warning" for entry in logs)

    def test_a_key_with_surrounding_whitespace_is_sent_stripped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._capture(monkeypatch, 200, "  sk-padded\n")

        _extract_apple_merchant(self.BODY)

        assert sent[0]["headers"] == {"Authorization": "Bearer sk-padded"}

    def test_a_blank_key_sends_no_authorization_header(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._capture(monkeypatch, 200, "   ")

        _extract_apple_merchant(self.BODY)

        assert sent[0]["headers"] == {}
