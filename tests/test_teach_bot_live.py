"""Live-Postgres tests for the teach bot's apply loop (cortex-mn7u).

They drive _drain_apply_jobs against the real queue and proposal tables, faking
only the Gateway. Skipped unless CORTEX_TEST_DSN points at a throwaway Postgres.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import httpx
import psycopg2
import pytest
from cortex_utils.learning import enqueue_proposal_apply

import triage.services.teach_bot as tb
from triage.services.teach_bot import TeachBot, TeachConfig

DSN = os.environ.get("CORTEX_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not DSN, reason="set CORTEX_TEST_DSN to a throwaway Postgres to run these"
)

SCHEMA = f"t_teach_{uuid.uuid4().hex[:8]}"  # reviewers share one Postgres


def make_bot() -> TeachBot:
    bot = TeachBot(
        TeachConfig(
            token="t",
            channel_id=1,
            db_params={"dsn": DSN or "", "options": f"-c search_path={SCHEMA}"},
            poll_interval_seconds=60,
            gateway_url="http://gw",
            apply_interval_seconds=30,
            apply_batch_limit=20,
        )
    )
    bot._http.close()
    bot._http = MagicMock()
    bot._http.post.return_value = MagicMock(status_code=201)
    return bot


@pytest.fixture
def db() -> Iterator[Any]:
    c = psycopg2.connect(DSN, options=f"-c search_path={SCHEMA}")
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute(f"CREATE SCHEMA {SCHEMA}")
    try:
        make_bot()._ensure_schema()
        with c.cursor() as cur:
            # active_label_prefix() reads the active config row.
            cur.execute(
                "CREATE TABLE triage_config_versions"
                " (version INT, label_prefix TEXT, is_active BOOLEAN)"
            )
            cur.execute("INSERT INTO triage_config_versions VALUES (1, 'Cortex', TRUE)")
        yield c
    finally:
        with c.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        c.close()


def add_job(db: Any, direction: str = "add", status: str = "approved") -> int:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO rule_proposals (sender, label, direction, status)"
            " VALUES ('bob@x.com', 'Cortex/Foo', %s, %s) RETURNING id",
            (direction, status),
        )
        proposal_id: int = cur.fetchone()[0]
    enqueue_proposal_apply(db, proposal_id)
    return proposal_id


def one(db: Any, sql: str) -> tuple:
    with db.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    assert len(rows) == 1
    return rows[0]


def job(db: Any) -> tuple:
    return one(db, "SELECT status, attempts, claimed_by FROM queue")


def proposal_status(db: Any) -> str:
    return one(db, "SELECT status FROM rule_proposals")[0]


@pytest.mark.parametrize(
    ("direction", "status", "outcome", "final"),
    [
        ("add", "approved", "applied", "applied"),
        ("remove", "approved", "deferred", "deferred"),
        ("add", "rejected", "no-op (not approved)", "rejected"),
        ("add", "applied", "no-op (not approved)", "applied"),
    ],
)
def test_drain_finishes_the_job_and_the_proposal(
    db: Any, direction: str, status: str, outcome: str, final: str
) -> None:
    pid = add_job(db, direction, status)
    bot = make_bot()
    assert bot._drain_apply_jobs() == [(pid, outcome)]
    assert job(db)[0] == "completed"
    assert proposal_status(db) == final
    assert bot._http.post.called is (outcome == "applied")


def test_a_job_whose_proposal_is_gone_is_completed(db: Any) -> None:
    pid = add_job(db)
    with db.cursor() as cur:
        cur.execute("DELETE FROM rule_proposals")
    assert make_bot()._drain_apply_jobs() == [(pid, "no-op (not approved)")]
    assert job(db)[0] == "completed"


def test_a_failing_apply_is_retried_and_then_marked_failed(db: Any) -> None:
    pid = add_job(db)
    with db.cursor() as cur:
        cur.execute("UPDATE queue SET max_attempts = 2")
    bot = make_bot()
    bot._http.post.return_value = MagicMock(status_code=500, text="gateway down")

    assert bot._drain_apply_jobs() == [(pid, "pending")]
    assert job(db) == ("pending", 1, None)
    assert proposal_status(db) == "approved"
    assert bot._drain_apply_jobs() == []  # backing off

    with db.cursor() as cur:
        cur.execute("UPDATE queue SET next_attempt_at = NULL")
    assert bot._drain_apply_jobs() == [(pid, "failed")]
    assert job(db)[:2] == ("failed", 2)
    assert proposal_status(db) == "failed"


def test_a_batch_is_drained_past_a_failing_job(db: Any) -> None:
    pids = [add_job(db), add_job(db)]
    bot = make_bot()
    bot._http.post.side_effect = [
        httpx.ConnectError("gateway down"),
        MagicMock(status_code=201),
    ]
    assert bot._drain_apply_jobs() == [(pids[0], "pending"), (pids[1], "applied")]


def test_an_unrecorded_outcome_leaves_the_job_for_retry(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = add_job(db)
    monkeypatch.setattr(
        tb, "mark_proposal_applied", MagicMock(side_effect=RuntimeError("boom"))
    )
    assert make_bot()._drain_apply_jobs() == [(pid, "pending")]
    assert job(db) == ("pending", 1, None)
    assert proposal_status(db) == "approved"


@pytest.mark.parametrize(
    ("direction", "status", "status_code"),
    [
        ("add", "approved", 201),
        ("add", "approved", 500),
        ("remove", "approved", 201),
        ("add", "rejected", 201),
    ],
)
def test_a_lost_claim_records_nothing(
    db: Any,
    monkeypatch: pytest.MonkeyPatch,
    direction: str,
    status: str,
    status_code: int,
) -> None:
    """Another worker takes the job while this one is working on it."""
    pid = add_job(db, direction, status)
    lookup = tb.get_proposal_by_id

    def stolen_after_lookup(conn: Any, proposal_id: int) -> Any:
        with db.cursor() as cur:
            cur.execute("UPDATE queue SET claimed_by = 'bot-b'")
        return lookup(conn, proposal_id)

    monkeypatch.setattr(tb, "get_proposal_by_id", stolen_after_lookup)
    bot = make_bot()
    bot._http.post.return_value = MagicMock(status_code=status_code, text="")
    assert bot._drain_apply_jobs() == [(pid, "stale")]
    assert job(db) == ("processing", 0, "bot-b")
    assert proposal_status(db) == status


def test_a_dead_bots_claim_is_recovered_and_counted(db: Any) -> None:
    pid = add_job(db)
    with db.cursor() as cur:
        cur.execute(
            "UPDATE queue SET status = 'processing', claimed_by = 'dead',"
            " claimed_at = NOW() - INTERVAL '9 minutes'"
        )
    bot = make_bot()
    assert bot._drain_apply_jobs() == []
    assert job(db) == ("processing", 0, "dead")

    with db.cursor() as cur:
        cur.execute("UPDATE queue SET claimed_at = NOW() - INTERVAL '11 minutes'")
    # The drain that recovers a row cannot also claim it.
    assert bot._drain_apply_jobs() == []
    assert bot._drain_apply_jobs() == [(pid, "applied")]
    assert one(db, "SELECT recoveries, attempts FROM queue") == (1, 0)
