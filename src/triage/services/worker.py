#!/usr/bin/env python3
"""Triage worker service - processes emails from queue through rules engine."""

import argparse
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import psycopg2
from cortex_utils.llm import LLMClient, LLMError, LLMHTTPError, LLMTruncatedError
from cortex_utils.logging import configure_logging, get_logger
from cortex_utils.metrics import (
    EMAILS_CLASSIFIED,
    ERRORS,
    PROCESSING_DURATION,
    QUEUE_PROCESSED,
    start_metrics_server,
)
from cortex_utils.queue import (
    claim,
    complete,
    ensure_queue_schema,
    fail_or_retry,
    release,
    worker_identity,
)
from cortex_utils.triage_config import (
    ConfigLoadError,
    load_config_from_db,
    validate_rules,
)
from cortex_utils.triage_config.models import (
    Action,
    Email,
    EvaluationResult,
    PatternInfo,
    RulesConfig,
)
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from psycopg2.extras import Json
from psycopg2.pool import SimpleConnectionPool

from triage.db.worker_signals import poll_signals
from triage.db.worker_status import (
    cleanup_stale_workers,
    deregister_worker,
    register_worker,
    update_config_version,
    update_heartbeat,
)
from triage.engine.footprint import build_footprint, chain_hashes, is_affected
from triage.engine.matcher import evaluate_parallel
from triage.models.patterns import EmailPattern
from triage.services import questions, trash_gate
from triage.services.lifecycle import (
    LifecycleConfig,
    check_maintenance_needed,
    run_lifecycle_maintenance,
)
from triage.services.llm_credential import InvalidAPIKey, normalized_api_key
from triage.services.patterns import (
    PATTERN_ACTIVATION_COUNT,
    add_email_to_pattern,
    create_pattern,
    get_pattern_by_sender_merchant,
    get_pattern_for_email,
)
from triage.services.similarity import analyze_sender
from triage.services.temporal import detect_pattern

# SQL queries
_GET_ACTIVE_CONFIG_VERSION_SQL = """
    SELECT version FROM triage_config_versions
    WHERE is_active = TRUE
"""

logger = get_logger(__name__)


def evaluate_or_rules_only(
    rules: RulesConfig, email: Email, llm: LLMClient, path: list[tuple[str, int | None]]
) -> tuple[Action | None, list[EvaluationResult], bool]:
    """evaluate_parallel, or, if a model answer was truncated, again without
    the model, so every LLM condition fails closed (cortex-hox9).

    Retrying a truncation spends the same budget on the same prompt, so it
    never succeeds; dead-lettering it left the mail unlabelled. Rules-only
    still applies mappings and rule chains, and falls through to the default
    label. The caller stores no footprint, so convergence re-triages the mail
    with the model on the next config version.
    """
    try:
        action, results = evaluate_parallel(rules, email, llm, path)
        return action, results, False
    except LLMTruncatedError as e:
        logger.warning(f"LLM truncated for {email.gmail_id}, rules only: {e}")
        ERRORS.labels(service="triage-worker", error_type="llm_truncated").inc()
        path.clear()
        action, results = evaluate_parallel(rules, email, None, path)
        return action, results, True


def is_transient(e: LLMError) -> bool:
    """A failure that says the LLM was busy or down, not that the mail is bad."""
    cause: BaseException | None = e
    while cause is not None:
        if isinstance(cause, LLMHTTPError):
            return cause.retryable
        if isinstance(cause, httpx.RequestError):
            return True
        cause = cause.__cause__
    return False


@dataclass
class Config:
    postgres_host: str
    postgres_port: int
    postgres_db: str
    postgres_user: str
    postgres_password: str = field(repr=False)
    duckdb_api_url: str
    llm_url: str
    gmail_token_path: str
    # Sent as "Authorization: Bearer <key>" by LLMClient on this path;
    # similarity.py reads LLM_API_KEY itself. None for an endpoint that needs
    # none (ollama direct); required behind the LiteLLM proxy.
    #
    # NOT a data boundary. The deployed key reaches every model the proxy
    # serves, cloud ones included (Devon's call, 2026-12-22). Three things pick
    # a model: the triage CONFIG, which names only local models, and
    # similarity.py's LLM_MODEL and OLLAMA_MODEL env vars, which bypass the
    # config. A cloud model named in the config would receive mail; named in
    # those env vars it would receive the first |-delimited line of an Apple
    # receipt body, which is not length-bounded. See triage-1780, triage-99d0.
    llm_api_key: str | None = field(default=None, repr=False)
    batch_size: int = 100
    poll_interval: int = 5  # seconds between queue polls when empty
    signal_poll_interval: int = (
        30  # seconds between signal polls (check for control messages)
    )
    visibility_timeout_minutes: int = (
        5  # How long a job can be in 'processing' before reset
    )
    # Convergence settings (idle-time config updates)
    enable_convergence: bool = True  # Enable/disable idle-time convergence
    convergence_batch_size: int = 500  # rows checked against footprints per idle poll
    # Questions for Devon (cortex-kaij.4)
    question_min_volume: int = 10  # uncategorized emails before a sender is asked about
    question_confidence: float = 0.70  # llm confidence below this opens a question


# Pattern quality filter: confidence threshold for irregular patterns
# Irregular patterns with confidence below this threshold are only created
# if the merchant is known (not "unknown")
PATTERN_QUALITY_CONFIDENCE_THRESHOLD = 0.5

QUESTION_INTERVAL_SECONDS = 900

# A batch hands back what it has not reached after this long, so live mail,
# config reloads and the heartbeat wait at most about one email past it
# instead of a whole LLM-heavy batch (triage-1702: up to 31 minutes).
BATCH_SECONDS = 60

# How long the convergence scan skips an email after a transient LLM failure.
CONVERGENCE_RETRY_AFTER = timedelta(hours=1)


def build_llm_client(config: Config) -> LLMClient:
    """Where Config's key reaches LLMClient. similarity.py reads the env itself.

    Parses here as well as in main() because THIS is the sink: a Config built
    anywhere else would otherwise carry an unsendable key straight to httpx,
    which is the leak the parse exists to stop. normalized_api_key is
    idempotent, so validating twice costs nothing.
    """
    return LLMClient(config.llm_url, api_key=normalized_api_key(config.llm_api_key))


class GmailClient:
    """Client for Gmail API operations."""

    def __init__(self, token_path: str):
        self.token_path = token_path
        self._service: Any = None
        self._label_cache: dict[str, str] = {}  # name -> id
        self._label_cache_lock = threading.Lock()  # Protects cache operations

    def _get_service(self) -> Any:
        """Get authenticated Gmail API service."""
        if self._service is None:
            creds = Credentials.from_authorized_user_file(self.token_path)
            self._service = build("gmail", "v1", credentials=creds)
        return self._service

    def _ensure_label_cache(self) -> None:
        """Populate label cache if empty. Thread-safe."""
        with self._label_cache_lock:
            if self._label_cache:
                return

            service = self._get_service()
            results = service.users().labels().list(userId="me").execute()
            for label in results.get("labels", []):
                self._label_cache[label["name"]] = label["id"]
            logger.debug(f"Cached {len(self._label_cache)} Gmail labels")

    def apply_label(self, gmail_id: str, label_name: str) -> bool:
        """Apply a label to an email.

        Creates the label if it doesn't exist.
        Returns True on success.
        """
        try:
            service = self._get_service()

            # Get or create label
            label_id = self._get_or_create_label(label_name)
            if not label_id:
                return False

            # Apply label
            service.users().messages().modify(
                userId="me",
                id=gmail_id,
                body={"addLabelIds": [label_id]},
            ).execute()

            logger.debug(f"Applied label {label_name} to {gmail_id}")
            return True
        except HttpError as e:
            logger.error(
                f"Gmail API error applying label {label_name} to {gmail_id}: "
                f"HTTP {e.resp.status} - {e.reason}"
            )
            return False
        except Exception as e:
            logger.error(f"Failed to apply label {label_name} to {gmail_id}: {e}")
            return False

    def _modify_message(
        self, gmail_id: str, body: dict[str, Any], action_name: str
    ) -> bool:
        """Helper to modify a message with a given body."""
        try:
            service = self._get_service()
            service.users().messages().modify(
                userId="me",
                id=gmail_id,
                body=body,
            ).execute()
            logger.debug(f"{action_name} {gmail_id}")
            return True
        except HttpError as e:
            logger.error(
                f"Gmail API error {action_name.lower()} {gmail_id}: "
                f"HTTP {e.resp.status} - {e.reason}"
            )
            return False
        except Exception as e:
            logger.error(f"Failed to {action_name.lower()} {gmail_id}: {e}")
            return False

    def archive(self, gmail_id: str) -> bool:
        """Archive an email (remove INBOX label)."""
        return self._modify_message(gmail_id, {"removeLabelIds": ["INBOX"]}, "Archived")

    def mark_read(self, gmail_id: str) -> bool:
        """Mark an email as read (remove UNREAD label)."""
        return self._modify_message(
            gmail_id, {"removeLabelIds": ["UNREAD"]}, "Marked read"
        )

    def star(self, gmail_id: str) -> bool:
        """Star an email."""
        return self._modify_message(gmail_id, {"addLabelIds": ["STARRED"]}, "Starred")

    def remove_label(self, gmail_id: str, label_name: str) -> bool:
        """Remove a label from an email. Returns True on success."""
        try:
            service = self._get_service()
            self._ensure_label_cache()

            # Get label ID from cache
            label_id = self._label_cache.get(label_name)
            if not label_id:
                logger.warning(f"Label not found: {label_name}")
                return False

            service.users().messages().modify(
                userId="me",
                id=gmail_id,
                body={"removeLabelIds": [label_id]},
            ).execute()

            logger.debug(f"Removed label {label_name} from {gmail_id}")
            return True
        except HttpError as e:
            logger.error(
                f"Gmail API error removing label {label_name} from {gmail_id}: "
                f"HTTP {e.resp.status} - {e.reason}"
            )
            return False
        except Exception as e:
            logger.error(f"Failed to remove label {label_name} from {gmail_id}: {e}")
            return False

    def _get_or_create_label(self, label_name: str) -> str | None:
        """Get label ID, creating the label if it doesn't exist.

        For nested labels (e.g., "Cortex/Aurelia/Memes"), creates parent
        labels first if they don't exist.

        Uses cached labels to avoid API calls on every message.
        """
        try:
            # Ensure cache is populated
            self._ensure_label_cache()

            # Normalize label name: remove leading/trailing/consecutive slashes
            label_name = "/".join(filter(None, label_name.split("/")))
            if not label_name:
                return None

            # Check cache with normalized name
            if label_name in self._label_cache:
                return self._label_cache[label_name]

            # For nested labels, ensure parent labels exist first
            # e.g., "Cortex/Family/Memes" needs "Cortex" and "Cortex/Family"
            if "/" in label_name:
                parts = label_name.split("/")
                for i in range(1, len(parts)):
                    parent_name = "/".join(parts[:i])
                    if (
                        parent_name not in self._label_cache
                        and self._create_single_label(parent_name) is None
                    ):
                        return None

            # Create the actual label
            return self._create_single_label(label_name)

        except Exception as e:
            logger.error(f"Failed to get/create label {label_name}: {e}")
            return None

    def _create_single_label(self, label_name: str) -> str | None:
        """Create a single label (no hierarchy handling). Thread-safe.

        Returns the label ID, or None on failure.
        """
        # Check cache first (may have been created as a parent)
        with self._label_cache_lock:
            if label_name in self._label_cache:
                return self._label_cache[label_name]

        try:
            service = self._get_service()
            label_body = {
                "name": label_name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            }
            created = (
                service.users().labels().create(userId="me", body=label_body).execute()
            )
            logger.info(f"Created label: {label_name}")
            created_id: str = created["id"]

            # Add to cache (thread-safe)
            with self._label_cache_lock:
                self._label_cache[label_name] = created_id
            return created_id
        except HttpError as e:
            # Handle race condition: another worker created the label first
            if e.resp.status == 409:
                logger.info(
                    f"Label '{label_name}' already exists (race condition), "
                    "refreshing cache"
                )
                # Thread-safe cache refresh
                with self._label_cache_lock:
                    self._label_cache.clear()
                # _ensure_label_cache acquires its own lock
                self._ensure_label_cache()
                with self._label_cache_lock:
                    return self._label_cache.get(label_name)

            logger.error(
                f"Gmail API error creating label {label_name}: "
                f"HTTP {e.resp.status} - {e.reason}"
            )
            return None
        except Exception as e:
            logger.error(f"Failed to create label {label_name}: {e}")
            return None


class TriageWorker:
    queue_name = "triage"  # Queue name for this worker

    def __init__(
        self,
        config: Config,
        rules: RulesConfig,
        llm: LLMClient,
        gmail: GmailClient,
        worker_id: str | None = None,
        config_version: int | None = None,
    ):
        self.config = config
        self.rules = rules
        self.llm = llm
        self.gmail = gmail
        self.running = True
        self._pool: SimpleConnectionPool | None = None
        self.worker_id = worker_id or f"triage-{os.getpid()}"
        # Deliberately NOT worker_id. That one is caller-supplied and defaults
        # to pid alone, so two hosts running this worker would collide -- and a
        # claim token that two processes share stops discriminating, which is
        # the one thing it has to do. This is host-qualified and built by the
        # library, so every consumer's tokens have the same shape.
        self._claim_token = worker_identity("triage-worker")
        self.last_signal_poll = time.time()
        self.last_cleanup = time.time()  # Track when we last cleaned up stale workers
        self.last_questions = 0.0  # first loop pass asks
        self.config_version = config_version  # Track which DB config version is loaded
        self.jobs_processed = 0  # Track cumulative job count for status updates
        self._hashes: dict[str, list[str]] = {}
        self._hashes_for: RulesConfig | None = None

    def stop(self) -> None:
        """Signal the worker to stop."""
        self.running = False

    def reload_rules(self) -> bool:
        """Reload rules from database.

        Returns True if reload succeeded, False otherwise.
        The old rules remain active if reload fails.
        """
        try:
            # Load from database (active version)
            with self._get_conn() as conn:
                new_rules = load_config_from_db(conn)

                # Get the version number from database
                with conn.cursor() as cursor:
                    cursor.execute(_GET_ACTIVE_CONFIG_VERSION_SQL)
                    row = cursor.fetchone()
                    new_config_version = row[0] if row else None

            if new_config_version is None:
                logger.error(
                    "Config reload failed: No active config version found in database."
                )
                return False

            logger.info(f"Loaded config from database (version {new_config_version})")

            # Validate the loaded config
            errors = validate_rules(new_rules)
            if errors:
                for error in errors:
                    logger.error(f"Rules validation error: {error}")
                logger.error("Rules reload failed - keeping existing rules")
                return False

            # Success - update worker state
            old_version = self.config_version
            self.rules = new_rules
            self.config_version = new_config_version

            # Update worker status in database
            try:
                with self._get_conn() as conn:
                    update_config_version(conn, self.worker_id, new_config_version)
            except Exception as e:
                logger.warning(f"Failed to update config version in worker_status: {e}")

            logger.info(
                f"Rules reloaded successfully: "
                f"version {old_version} → {new_config_version}"
            )
            return True

        except Exception as e:
            logger.error(f"Failed to reload rules: {e}", exc_info=True)
            return False

    def reload_mappings(self) -> bool:
        """Reload email mappings from database (without changing rules).

        This is lighter than reload_rules() - only mappings change, not rules/chains.

        Returns True if reload succeeded, False otherwise.
        """
        try:
            # Load fresh config from database
            with self._get_conn() as conn:
                new_config = load_config_from_db(conn)

            # Create new RulesConfig with updated mappings (atomic update)
            # Prevents race conditions from partial updates
            new_rules = self.rules.model_copy(
                update={
                    "priority_email_mappings": new_config.priority_email_mappings,
                    "fallback_email_mappings": new_config.fallback_email_mappings,
                }
            )
            self.rules = new_rules

            logger.info(
                f"Mappings reloaded successfully: "
                f"priority={len(self.rules.priority_email_mappings)}, "
                f"fallback={len(self.rules.fallback_email_mappings)}"
            )
            return True

        except Exception as e:
            logger.error(f"Failed to reload mappings: {e}", exc_info=True)
            return False

    def _mark_convergence_failed(self, gmail_id: str) -> None:
        """Give up on a convergence email: stamp it with the loaded version.

        This prevents infinite retry loops for emails that fail convergence.
        """
        try:
            with self._get_conn() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        """
                        UPDATE classifications
                        SET config_version_id = %s
                        WHERE gmail_id = %s
                        """,
                        (self.config_version, gmail_id),
                    )
                conn.commit()
        except Exception as e:
            logger.error(
                f"Failed to mark convergence failed for {gmail_id}: {e}",
                exc_info=True,
            )

    def _defer_convergence(self, gmail_id: str) -> None:
        """Leave a convergence email behind after a transient LLM failure.

        Unlike _mark_convergence_failed it does not stamp the version, so the
        mail still counts as behind; the scan skips it for
        CONVERGENCE_RETRY_AFTER and then tries again.
        """
        try:
            with self._get_conn() as conn, conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE classifications SET"
                    " convergence_failures = convergence_failures + 1,"
                    " convergence_failed_at = NOW()"
                    " WHERE gmail_id = %s",
                    (gmail_id,),
                )
                conn.commit()
        except Exception as e:
            logger.error(
                f"Failed to defer convergence for {gmail_id}: {e}", exc_info=True
            )

    def _converge_and_get_next_email(self) -> dict[str, Any] | None:
        """Stamp mail the loaded config cannot change; return the next to re-triage.

        Scans the newest mail behind the worker's loaded version. Rows whose footprint
        says the config change cannot reach them are stamped current without
        re-running (triage-70be); the first row it can reach is returned for
        idle-time re-triage. Returns None when nothing in the batch needs it.
        """
        if not self.config.enable_convergence:
            return None
        rules, version = self.rules, self.config_version

        try:
            with self._get_conn() as conn, conn.cursor() as cursor:
                # Behind the version this worker's rules came from, and stamped
                # with it: a worker that has not yet reloaded stamps only what
                # its own rules can vouch for.
                cursor.execute(
                    """
                    SELECT er.gmail_id, ep.from_addr, c.footprint
                    FROM classifications c
                    JOIN emails_raw er ON er.gmail_id = c.gmail_id
                    LEFT JOIN emails_parsed ep ON ep.gmail_id = c.gmail_id
                    WHERE c.config_version_id < %s
                      AND NOT 'SPAM' = ANY(COALESCE(er.label_ids, '{}'))
                      AND (c.convergence_failed_at IS NULL
                           OR c.convergence_failed_at < NOW() - %s)
                    ORDER BY er.internal_date DESC
                    LIMIT %s
                    """,
                    (
                        version,
                        CONVERGENCE_RETRY_AFTER,
                        self.config.convergence_batch_size,
                    ),
                )
                hashes = self._chain_hashes(rules)
                unaffected: list[str] = []
                next_email = None
                for gmail_id, from_addr, footprint in cursor.fetchall():
                    if is_affected(footprint, rules, hashes, from_addr):
                        next_email = {"gmail_id": gmail_id}
                        break
                    unaffected.append(gmail_id)

                if unaffected:
                    cursor.execute(
                        "UPDATE classifications SET config_version_id = %s"
                        " WHERE gmail_id = ANY(%s)",
                        (version, unaffected),
                    )
                    logger.info(
                        f"Convergence: {cursor.rowcount} emails unaffected by "
                        f"version {version}, stamped without re-triage"
                    )
                conn.commit()
                return next_email

        except Exception as e:
            logger.error(f"Failed to get convergence email: {e}", exc_info=True)
            return None

    def _check_and_process_signals(self) -> None:
        """Poll for and process worker signals (config reload, shutdown, etc.).

        Also updates worker heartbeat and job count in database.
        """
        # Only poll at configured interval
        now = time.time()
        if now - self.last_signal_poll < self.config.signal_poll_interval:
            return

        self.last_signal_poll = now

        try:
            with self._get_conn() as conn:
                # Update heartbeat and job count
                update_heartbeat(conn, self.worker_id, self.jobs_processed)

                # Poll for control signals
                signals = poll_signals(conn, "triage", self.worker_id)

            for signal in signals:
                logger.info(
                    f"Processing signal: {signal.signal_type} (id={signal.signal_id})"
                )

                if signal.signal_type == "config_reload":
                    success = self.reload_rules()
                    if success:
                        logger.info("Config reloaded successfully via signal")
                    else:
                        logger.error("Config reload failed")

                elif signal.signal_type == "mappings_reload":
                    # reload_mappings() already logs success/failure details
                    self.reload_mappings()

                elif signal.signal_type == "shutdown":
                    logger.info("Received shutdown signal")
                    self.stop()

                elif signal.signal_type == "pause":
                    logger.info("Pause signal not yet implemented")

                elif signal.signal_type == "resume":
                    logger.info("Resume signal not yet implemented")

                elif signal.signal_type == "log_level":
                    new_level = signal.payload.get("level", "INFO")
                    logger.info(f"Changing log level to {new_level}")
                    logging.getLogger().setLevel(getattr(logging, new_level))

        except Exception as e:
            logger.error(f"Error processing signals: {e}", exc_info=True)

    def close(self) -> None:
        """Close resources like the database connection pool."""
        if self._pool:
            self._pool.closeall()
            self._pool = None
            logger.info("Database connection pool closed")

    def _should_run_maintenance(self) -> bool:
        """Check if lifecycle maintenance should run (24h since last run)."""
        try:
            with self._get_conn() as conn:
                return check_maintenance_needed(conn, LifecycleConfig())
        except Exception as e:
            logger.error(
                f"Error checking maintenance status, maintenance will be skipped: {e}",
                exc_info=True,
            )
            return False

    def _run_lifecycle_maintenance(self) -> None:
        """Run pattern lifecycle maintenance (decay overdue patterns)."""
        try:
            with self._get_conn() as conn:
                report = run_lifecycle_maintenance(
                    conn, LifecycleConfig(), datetime.now(UTC).date()
                )
                logger.info(
                    f"Lifecycle maintenance complete: "
                    f"checked={report.patterns_checked}, "
                    f"decayed={report.patterns_decayed}, "
                    f"dormant={report.patterns_dormant}, "
                    f"ended={report.patterns_ended}"
                )
                if report.errors:
                    for error in report.errors:
                        logger.error(f"Maintenance error: {error}")
        except Exception as e:
            logger.error(f"Lifecycle maintenance failed: {e}", exc_info=True)

    def _ask_questions(self) -> None:
        """Refresh the per-sender question queue, at most every interval."""
        now = time.time()
        if now - self.last_questions < QUESTION_INTERVAL_SECONDS:
            return
        self.last_questions = now
        with self._get_conn() as conn:
            try:
                opened = questions.generate(
                    conn,
                    self.rules,
                    self.config.question_min_volume,
                    self.config.question_confidence,
                )
                logger.info(f"Questions open: {opened}")
            except Exception as e:
                conn.rollback()  # the pool must not get an aborted transaction back
                logger.error(f"Question generation failed: {e}", exc_info=True)

    def _cleanup_stale_workers(self) -> None:
        """Clean up stale worker entries (>5 minutes without heartbeat).

        Runs every 5 minutes to prevent accumulation of dead worker entries.
        """
        # Only run cleanup every 5 minutes
        now = time.time()
        if now - self.last_cleanup < 300:  # 300 seconds = 5 minutes
            return

        self.last_cleanup = now

        try:
            with self._get_conn() as conn:
                removed = cleanup_stale_workers(conn, stale_threshold_minutes=5)
                if removed > 0:
                    logger.info(f"Cleaned up {removed} stale worker(s)")
        except Exception as e:
            logger.error(f"Stale worker cleanup failed: {e}", exc_info=True)

    def _get_pool(self) -> SimpleConnectionPool:
        """Get or create connection pool."""
        if self._pool is None:
            self._pool = SimpleConnectionPool(
                minconn=1,
                maxconn=5,
                host=self.config.postgres_host,
                port=self.config.postgres_port,
                dbname=self.config.postgres_db,
                user=self.config.postgres_user,
                password=self.config.postgres_password,
            )
        return self._pool

    @contextmanager
    def _get_conn(self) -> Iterator[psycopg2.extensions.connection]:
        """Get a connection from the pool, automatically returned when done."""
        conn = self._get_pool().getconn()
        try:
            yield conn
        finally:
            self._get_pool().putconn(conn)

    def _ensure_schema(self) -> None:
        """Ensure the shared queue schema and this service's own tables."""
        # The queue's own schema, from the package that owns it. Not optional
        # and not a manual step: the exponential-backoff feature shipped months
        # before it first RAN in production, its migration existed as a CLI
        # command the deploy flow never invoked, and this worker and the
        # labeling worker crash-looped on "column next_attempt_at does not
        # exist" (cortex-rgmk). Idempotent, serialised across services, cheap on
        # the steady-state path.
        with self._get_conn() as conn:
            ensure_queue_schema(conn)
        with self._get_conn() as conn:
            trash_gate.ensure_trash_schema(conn)  # owns triage_questions

        with self._get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    CREATE TABLE IF NOT EXISTS classifications (
                        id BIGSERIAL PRIMARY KEY,
                        email_id BIGINT NOT NULL,
                        gmail_id TEXT NOT NULL,

                        -- Rule matching
                        matched_chain TEXT,
                        matched_rule_index INT,
                        config_version_id INTEGER,

                        -- LLM (if used)
                        llm_category TEXT,
                        llm_confidence REAL,
                        llm_reasoning TEXT,

                        -- Action taken
                        action_taken JSONB,
                        action_executed BOOLEAN DEFAULT FALSE,

                        classified_at TIMESTAMPTZ DEFAULT NOW(),

                        -- Unique constraint: one classification per email
                        CONSTRAINT unique_gmail_id UNIQUE (gmail_id)
                    );

                    -- Which part of the config decided it (triage-70be)
                    ALTER TABLE classifications
                        ADD COLUMN IF NOT EXISTS footprint JSONB;

                    -- Convergence LLM calls that failed transiently (triage-6c9f)
                    ALTER TABLE classifications
                        ADD COLUMN IF NOT EXISTS convergence_failures INT
                            NOT NULL DEFAULT 0,
                        ADD COLUMN IF NOT EXISTS convergence_failed_at TIMESTAMPTZ;

                    CREATE INDEX IF NOT EXISTS idx_classifications_email
                    ON classifications(email_id);

                    CREATE INDEX IF NOT EXISTS idx_classifications_gmail
                    ON classifications(gmail_id);

                    CREATE INDEX IF NOT EXISTS idx_classifications_chain
                    ON classifications(matched_chain);

                    CREATE INDEX IF NOT EXISTS idx_classifications_date
                    ON classifications(classified_at DESC);

                    CREATE INDEX IF NOT EXISTS idx_classifications_config_version
                    ON classifications(config_version_id, classified_at DESC);

                    -- ==============================================
                    -- Pattern Detection Tables (subscriptions, etc.)
                    -- ==============================================

                    -- Detected recurring email patterns
                    -- Identity: (sender, merchant) - amounts tracked per-occurrence
                    CREATE TABLE IF NOT EXISTS email_patterns (
                        id BIGSERIAL PRIMARY KEY,

                        -- Pattern identity
                        sender TEXT NOT NULL,
                        merchant TEXT NOT NULL,
                        subject_template TEXT,
                        body_signature TEXT,

                        -- Temporal pattern
                        interval_type TEXT NOT NULL DEFAULT 'irregular',
                        interval_params JSONB,
                        next_expected DATE,

                        -- Confidence and lifecycle
                        confidence REAL NOT NULL DEFAULT 0.0,
                        occurrence_count INT NOT NULL DEFAULT 0,
                        first_seen TIMESTAMPTZ NOT NULL,
                        last_seen TIMESTAMPTZ NOT NULL,
                        status TEXT NOT NULL DEFAULT 'emerging',
                        consecutive_misses INT NOT NULL DEFAULT 0,

                        -- Cached amount stats (computed from pattern_emails)
                        typical_amount NUMERIC(10,2),
                        typical_currency TEXT,
                        amount_varies BOOLEAN DEFAULT FALSE,

                        -- For labeling
                        pattern_label TEXT,

                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        updated_at TIMESTAMPTZ DEFAULT NOW(),

                        CONSTRAINT unique_pattern UNIQUE (sender, merchant),
                        CONSTRAINT valid_pattern_status CHECK (
                            status IN ('emerging', 'active', 'dormant', 'ended')
                        ),
                        CONSTRAINT valid_interval_type CHECK (
                            interval_type IN (
                                'monthly', 'weekly', 'biweekly', 'quarterly',
                                'yearly', 'day_of_week', 'irregular'
                            )
                        )
                    );

                    CREATE INDEX IF NOT EXISTS idx_patterns_sender
                        ON email_patterns(sender);
                    CREATE INDEX IF NOT EXISTS idx_patterns_status
                        ON email_patterns(status)
                        WHERE status IN ('emerging', 'active', 'dormant');
                    CREATE INDEX IF NOT EXISTS idx_patterns_next_expected
                        ON email_patterns(next_expected)
                        WHERE next_expected IS NOT NULL
                        AND status IN ('emerging', 'active', 'dormant');

                    -- Junction table: which emails belong to which pattern
                    CREATE TABLE IF NOT EXISTS pattern_emails (
                        id BIGSERIAL PRIMARY KEY,
                        pattern_id BIGINT NOT NULL
                            REFERENCES email_patterns(id) ON DELETE CASCADE,
                        gmail_id TEXT NOT NULL,

                        -- Per-occurrence data (may vary)
                        amount NUMERIC(10,2),
                        currency TEXT,

                        matched_at TIMESTAMPTZ DEFAULT NOW(),

                        CONSTRAINT unique_pattern_email UNIQUE (pattern_id, gmail_id)
                    );

                    CREATE INDEX IF NOT EXISTS idx_pattern_emails_gmail
                        ON pattern_emails(gmail_id);
                    CREATE INDEX IF NOT EXISTS idx_pattern_emails_pattern
                        ON pattern_emails(pattern_id);

                    -- ==============================================
                    -- System State (key-value for lifecycle, etc.)
                    -- ==============================================
                    CREATE TABLE IF NOT EXISTS system_state (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TIMESTAMPTZ DEFAULT NOW()
                    );
                """
            )
            conn.commit()
        logger.info("triage schema ensured (classifications + patterns + system_state)")

    def _claim_jobs(self, batch_size: int) -> list[dict[str, Any]]:
        """Claim a batch of pending triage jobs, through the library that owns
        the queue's SQL.

        This was a five-CTE hand-written statement. Everything it did, claim()
        does -- the stale reset, retiring stale rows that had exhausted their
        attempts, refusing to hand out a pending row with none left, and the
        ready predicate. The one branch claim() was missing,
        expire_pending_exhausted, was added to it rather than dropped here: a
        pending row with no attempts left is refused by claimable and was then
        never retired, so it sat pending forever, pinning its partition against
        retention.

        What the hand-written version did NOT do is set claimed_by. So this
        worker never wrote a claim token, and everything built on it was inert.

        One semantic change worth naming: claim() judges a row against its own
        max_attempts column rather than this module's MAX_ATTEMPTS constant, so
        a job enqueued with its own budget now gets that budget honoured.
        """
        with self._get_conn() as conn:
            # Annotated because cortex_utils ships no py.typed marker, so mypy
            # sees everything it returns as Any.
            jobs: list[dict[str, Any]] = claim(
                conn,
                self.queue_name,
                worker=self._claim_token,
                limit=batch_size,
                visibility_timeout_min=self.config.visibility_timeout_minutes,
            )
            return jobs

    def _detect_or_create_pattern(
        self,
        conn: psycopg2.extensions.connection,
        gmail_id: str,
        from_addr: str,
    ) -> EmailPattern | None:
        """Detect patterns from sender's emails and create if threshold met.

        Analyzes the sender's email history to find similarity groups.
        If the current email belongs to a group with enough occurrences,
        detects temporal patterns and creates/updates the pattern.

        Args:
            conn: Database connection
            gmail_id: Gmail ID of current email
            from_addr: Sender email address

        Returns:
            Created or updated EmailPattern, or None if no pattern detected
        """
        try:
            # Analyze sender's emails for similarity groups
            groups = analyze_sender(conn, from_addr, limit=100)

            if not groups:
                return None

            # Find which group contains this email
            target_group = next(
                (group for group in groups if gmail_id in group.gmail_ids), None
            )

            if not target_group:
                # Email not in any group (shouldn't happen, but handle gracefully)
                return None

            # Need at least PATTERN_ACTIVATION_COUNT emails to create/activate pattern
            if len(target_group.gmail_ids) < PATTERN_ACTIVATION_COUNT:
                return None

            # Determine merchant name (use template_name as fallback)
            merchant = target_group.merchant or target_group.template_name

            # Check if pattern already exists for this sender+merchant
            existing = get_pattern_by_sender_merchant(conn, from_addr, merchant)
            if existing and existing.id is not None:
                # Pattern exists - link all emails in the group to it
                # (add_email_to_pattern is idempotent, safe for already-linked emails)
                for i, gid in enumerate(target_group.gmail_ids):
                    # Get amount if available (lists are parallel with gmail_ids)
                    amount = None
                    currency = None
                    amt = target_group.amounts[i]
                    if amt is not None:
                        amount = amt.amount
                        currency = amt.currency

                    # Get email date if available
                    email_date = None
                    date_str = target_group.dates[i]
                    if date_str is not None:
                        try:
                            parsed_date = date.fromisoformat(date_str)
                            email_date = datetime.combine(
                                parsed_date, datetime.min.time()
                            ).replace(tzinfo=UTC)
                        except (ValueError, TypeError):
                            pass

                    add_email_to_pattern(
                        conn, existing.id, gid, amount, currency, email_date
                    )

                # Re-fetch to get updated stats (occurrence_count, last_seen, etc.)
                return get_pattern_by_sender_merchant(conn, from_addr, merchant)

            # No existing pattern - detect temporal pattern and create
            # Parse dates once and index by position for reuse (skip None values)
            parsed_dates: dict[int, date] = {}
            for i, date_str in enumerate(target_group.dates):
                if date_str is None:
                    continue
                try:
                    parsed_dates[i] = date.fromisoformat(date_str)
                except (ValueError, TypeError):
                    continue

            if len(parsed_dates) < 2:
                return None

            # Detect temporal pattern
            dates_list = list(parsed_dates.values())
            temporal = detect_pattern(dates_list)
            if not temporal:
                return None

            # Pattern Quality Filter
            # Only create patterns that provide value for prediction.
            # Irregular patterns with unknown merchants are noise:
            # - Can't predict when next email will arrive (irregular timing)
            # - Can't identify the sender's purpose (unknown merchant)
            # - Can't detect anomalies (no baseline to compare against)
            merchant_known = merchant and merchant != "unknown"
            has_high_confidence = (
                temporal.confidence >= PATTERN_QUALITY_CONFIDENCE_THRESHOLD
            )

            if not merchant_known and not has_high_confidence:
                logger.debug(
                    f"Skipping pattern creation for {from_addr}: "
                    f"merchant='{merchant}', interval={temporal.interval_type.value}, "
                    f"confidence={temporal.confidence:.2f} "
                    f"(pattern would provide no value)"
                )
                return None

            # Create the pattern
            first_seen = datetime.combine(min(dates_list), datetime.min.time()).replace(
                tzinfo=UTC
            )

            pattern = create_pattern(
                conn,
                sender=from_addr,
                merchant=merchant,
                first_seen=first_seen,
                subject_template=target_group.template_pattern,
                interval_type=temporal.interval_type,
                interval_params=temporal.interval_params,
            )

            if not pattern.id:
                return None

            # Link all emails in the group to this pattern
            for i, gid in enumerate(target_group.gmail_ids):
                amount = None
                currency = None
                amt = target_group.amounts[i]
                if amt is not None:
                    amount = amt.amount
                    currency = amt.currency

                # Reuse already-parsed date
                email_date = None
                if i in parsed_dates:
                    email_date = datetime.combine(
                        parsed_dates[i], datetime.min.time()
                    ).replace(tzinfo=UTC)

                add_email_to_pattern(
                    conn, pattern.id, gid, amount, currency, email_date
                )

            logger.info(
                f"Created pattern for {from_addr}/{merchant}: "
                f"{temporal.interval_type.value}, {len(target_group.gmail_ids)} emails"
            )

            # Refresh pattern to get updated stats
            return get_pattern_by_sender_merchant(conn, from_addr, merchant)

        except Exception:
            logger.error(f"Pattern detection failed for {gmail_id}", exc_info=True)
            return None

    def _get_email_data(self, gmail_id: str) -> Email | None:
        """Fetch email data from emails_parsed and headers from emails_raw."""
        with self._get_conn() as conn, conn.cursor() as cur:
            # Get parsed email, headers, labels, size, date, and attachments
            cur.execute(
                """
                    SELECT
                        ep.id, ep.gmail_id, ep.from_addr, ep.to_addrs,
                        ep.cc_addrs, ep.bcc_addrs,
                        ep.subject, ep.body_text,
                        EXISTS(
                            SELECT 1 FROM attachments a WHERE a.gmail_id = ep.gmail_id
                        ),
                        er.headers,
                        er.label_ids,
                        er.size_estimate,
                        er.internal_date,
                        (SELECT array_agg(filename) FROM attachments a
                         WHERE a.gmail_id = ep.gmail_id),
                        (SELECT array_agg(mime_type) FROM attachments a
                         WHERE a.gmail_id = ep.gmail_id)
                    FROM emails_parsed ep
                    LEFT JOIN emails_raw er ON ep.gmail_id = er.gmail_id
                    WHERE ep.gmail_id = %s
                """,
                (gmail_id,),
            )
            row = cur.fetchone()
            if row:
                # Address arrays from the DB
                to_addrs = row[3] if row[3] else []
                cc_addrs = row[4] if row[4] else []
                bcc_addrs = row[5] if row[5] else []
                has_attachment: bool = row[8] if row[8] is not None else False
                label_ids = row[10] if row[10] else []
                size_estimate = row[11]  # May be None
                internal_date = row[12]  # May be None (ms since epoch)
                attachment_filenames = row[13] if row[13] else []
                attachment_mime_types = row[14] if row[14] else []

                # Convert headers from JSONB array to dict (lowercase keys)
                # Format: [{"name": "List-ID", "value": "<foo.bar>"}, ...]
                # Duplicate headers (rare, mainly Received) are concatenated with comma
                headers_dict: dict[str, str] = {}
                raw_headers = row[9]
                if raw_headers:
                    for h in raw_headers:
                        name = h.get("name", "")
                        value = h.get("value", "")
                        if name:
                            lower_name = name.lower()
                            if lower_name in headers_dict:
                                # Concatenate values for duplicate headers
                                headers_dict[lower_name] += f", {value}"
                            else:
                                headers_dict[lower_name] = value

                # Look up pattern info if email is linked to a pattern
                # If not linked, try to detect and create a pattern
                pattern_info: PatternInfo | None = None
                from_addr = row[2] or ""
                pattern = get_pattern_for_email(conn, gmail_id)

                # If no existing pattern, try to detect one from sender's emails
                # Pattern creation is part of the job transaction - if the job
                # fails, the pattern will be rolled back and re-created on retry
                if not pattern and from_addr:
                    pattern = self._detect_or_create_pattern(conn, gmail_id, from_addr)

                if pattern and pattern.id is not None:
                    pattern_info = PatternInfo(
                        pattern_id=pattern.id,
                        sender=pattern.sender,
                        merchant=pattern.merchant,
                        interval_type=pattern.interval_type.value,
                        confidence=pattern.confidence,
                        occurrence_count=pattern.occurrence_count,
                        status=pattern.status.value,
                    )

                return Email(
                    id=row[0],
                    gmail_id=row[1],
                    from_addr=from_addr,
                    to_addrs=to_addrs,
                    cc_addrs=cc_addrs,
                    bcc_addrs=bcc_addrs,
                    subject=row[6] or "",
                    body=row[7],
                    has_attachment=has_attachment,
                    headers=headers_dict,
                    label_ids=label_ids,
                    size_estimate=size_estimate,
                    internal_date=internal_date,
                    attachment_filenames=attachment_filenames,
                    attachment_mime_types=attachment_mime_types,
                    pattern_info=pattern_info,
                )
        return None

    def _get_body_from_api(self, gmail_id: str) -> str | None:
        """Fetch body from DuckDB API if not in parsed table.

        Uses the /mail_text endpoint which returns decoded plain text,
        rendering HTML to text if no plain text part exists.
        """
        try:
            response = httpx.get(
                f"{self.config.duckdb_api_url}/mail_text",
                params={"gmail_id": gmail_id},
                timeout=10.0,
            )
            response.raise_for_status()
            data = response.json()
            text: str | None = data.get("text")
            return text
        except httpx.RequestError as e:
            logger.warning(f"DuckDB API network error for {gmail_id}: {e}")
        except httpx.HTTPStatusError as e:
            logger.warning(
                f"DuckDB API error for {gmail_id}: HTTP {e.response.status_code}"
            )
        except Exception as e:
            logger.warning(f"Failed to fetch body from API for {gmail_id}: {e}")
        return None

    def _enqueue_labeling(self, gmail_id: str, priority: int = 0) -> bool:
        """Enqueue labeling job for batch processing.

        The labeling worker queries the classifications table for the target
        state (labels, archive, etc.) - we only need to pass the gmail_id.
        """
        payload = {"gmail_id": gmail_id}

        try:
            with self._get_conn() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO queue (queue_name, payload, status, priority)
                    VALUES ('labeling', %s, 'pending', %s)
                    """,
                    (Json(payload), priority),
                )
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"Failed to enqueue labeling for {gmail_id}: {e}")
            return False

    def _execute_action(self, gmail_id: str, priority: int = 0) -> bool:
        """Execute an action on an email by enqueueing for batch processing."""
        return self._enqueue_labeling(gmail_id, priority)

    def _chain_hashes(self, rules: RulesConfig) -> dict[str, list[str]]:
        if self._hashes_for is not rules:
            self._hashes = chain_hashes(rules)
            self._hashes_for = rules
        return self._hashes

    def _footprint(
        self, rules: RulesConfig, path: list[tuple[str, int | None]], from_addr: str
    ) -> dict[str, Any] | None:
        """Footprint of one evaluation, or None (always re-triage) if it fails."""
        try:
            return build_footprint(rules, self._chain_hashes(rules), path, from_addr)
        except Exception as e:  # advisory only: never fail a triage job over it
            logger.warning(f"Footprint not recorded: {e}", exc_info=True)
            return None

    def _store_classification(
        self,
        email: Email,
        result: EvaluationResult,
        action_executed: bool,
        footprint: dict[str, Any] | None,
        config_version: int | None,
    ) -> None:
        """Store classification result (idempotent - updates if exists)."""
        with self._get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    INSERT INTO classifications (
                        email_id, gmail_id, matched_chain, matched_rule_index,
                        config_version_id, llm_category, llm_confidence,
                        llm_reasoning, action_taken, action_executed, footprint
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (gmail_id) DO UPDATE SET
                        matched_chain = EXCLUDED.matched_chain,
                        matched_rule_index = EXCLUDED.matched_rule_index,
                        config_version_id = EXCLUDED.config_version_id,
                        llm_category = EXCLUDED.llm_category,
                        llm_confidence = EXCLUDED.llm_confidence,
                        llm_reasoning = EXCLUDED.llm_reasoning,
                        action_taken = EXCLUDED.action_taken,
                        action_executed = EXCLUDED.action_executed,
                        footprint = EXCLUDED.footprint,
                        convergence_failures = 0,
                        convergence_failed_at = NULL,
                        classified_at = NOW()
                """,
                (
                    email.id,
                    email.gmail_id,
                    result.chain,
                    result.rule_index,
                    config_version,
                    result.llm_category,
                    result.llm_confidence,
                    result.llm_reasoning,
                    Json(result.action.model_dump() if result.action else None),
                    action_executed,
                    Json(footprint) if footprint is not None else None,
                ),
            )
            conn.commit()

    def _complete_job(self, job_id: int) -> None:
        """Mark job as completed, against the claim we still hold.

        The raw UPDATE this replaces matched on id alone, so a worker stalled
        past the visibility timeout could retire a row another worker had since
        claimed. complete() requires status='processing' and a matching
        claimed_by, and returns False rather than raising when the claim is
        gone -- the library logs the bounce.
        """
        with self._get_conn() as conn:
            complete(conn, job_id, self._claim_token)

    def _fail_job(self, job_id: int, error: str) -> None:
        """Schedule a retry with backoff, or mark failed if attempts exhausted.

        ops.fail_or_retry rather than retry.fail_or_retry: it matches the claim
        token, and reads max_attempts from the row rather than taking it as an
        argument -- so a job enqueued with its own budget gets that budget.
        """
        with self._get_conn() as conn:
            fail_or_retry(conn, job_id, error, self._claim_token)

    def process_job(self, job: dict[str, Any]) -> bool:
        """Process a single triage job. Returns True on success."""
        gmail_id = job["payload"]["gmail_id"]
        start_time = time.time()

        try:
            # Get email data
            email = self._get_email_data(gmail_id)
            if not email:
                logger.warning(f"Parsed email not found: {gmail_id}")
                self._fail_job(job["id"], "Parsed email not found")
                ERRORS.labels(
                    service="triage-worker", error_type="email_not_found"
                ).inc()
                return False

            if "SPAM" in email.label_ids:
                logger.info(f"Skipping spam: {gmail_id}")
                self._complete_job(job["id"])
                return True

            # Fetch body from API if not in parsed table
            if not email.body:
                email.body = self._get_body_from_api(gmail_id)

            # Evaluate rules across all auto_run chains (may raise LLMError)
            # A SIGHUP reload may swap both mid-job.
            rules, version = self.rules, self.config_version
            path: list[tuple[str, int | None]] = []
            merged_action, chain_results, truncated = evaluate_or_rules_only(
                rules, email, self.llm, path
            )

            # If no chains produced labels, apply default label from config
            matched_chains = [r.chain for r in chain_results if r.matched and r.chain]
            if merged_action is None or not merged_action.add_label:
                default_label = rules.default_label
                if rules.label_prefix:
                    default_label = f"{rules.label_prefix}/{default_label}"
                if merged_action is None:
                    merged_action = Action(add_label=[default_label])
                else:
                    merged_action.add_label = [default_label]
            # Use first matched result's LLM info if any
            llm_result = next(
                (r for r in chain_results if r.matched and r.llm_category),
                None,
            )
            merged_result = EvaluationResult(
                matched=merged_action is not None,
                chain=",".join(matched_chains) if matched_chains else None,
                rule_index=0,
                action=merged_action,
                llm_category=llm_result.llm_category if llm_result else None,
                llm_confidence=llm_result.llm_confidence if llm_result else None,
                llm_reasoning=llm_result.llm_reasoning if llm_result else None,
                trace=[t for r in chain_results for t in r.trace],
            )

            # Execute action if matched
            # Propagate priority so backfill jobs stay deprioritized through pipeline
            action_executed = False
            if merged_result.matched and merged_result.action:
                action_executed = self._execute_action(
                    gmail_id, priority=job.get("priority", 0)
                )
                if action_executed:
                    logger.info(
                        f"Processed {gmail_id}: chains={matched_chains}, "
                        f"action={merged_result.action}"
                    )
                    # Enqueue labeling job
                    QUEUE_PROCESSED.labels(queue="labeling", status="enqueued").inc()
                else:
                    logger.warning(
                        f"Action failed for {gmail_id}: {merged_result.action}"
                    )
            else:
                if not merged_result.matched:
                    logger.info(f"No match for {gmail_id}")
                else:
                    logger.info(f"Matched but no action for {gmail_id}")
                if merged_result.trace:
                    trace_str = "\n".join(merged_result.trace)
                    logger.info(f"Decision trace for {gmail_id}:\n{trace_str}")

            # Store classification
            self._store_classification(
                email,
                merged_result,
                action_executed,
                None if truncated else self._footprint(rules, path, email.from_addr),
                version,
            )

            # Track classification method for metrics
            method = "llm" if merged_result.llm_category else "rule"
            EMAILS_CLASSIFIED.labels(method=method).inc()

            # Mark job complete
            self._complete_job(job["id"])
            return True

        except LLMError as e:
            # LLM failures should fail the job and retry (not silently skip)
            logger.error(f"LLM error processing {gmail_id}: {e}")
            self._fail_job(job["id"], f"LLM error: {e}")
            ERRORS.labels(service="triage-worker", error_type="llm_error").inc()
            return False
        except Exception as e:
            logger.error(f"Failed to process {gmail_id}: {e}")
            self._fail_job(job["id"], str(e))
            ERRORS.labels(service="triage-worker", error_type="job_failed").inc()
            return False
        finally:
            PROCESSING_DURATION.labels(queue="triage", operation="process").observe(
                time.time() - start_time
            )

    def _process_batch(self) -> tuple[int, int]:
        """Process a single batch of jobs. Returns (processed, failed)."""
        # Check if lifecycle maintenance is needed (lazy check - runs daily)
        if self._should_run_maintenance():
            self._run_lifecycle_maintenance()

        jobs = self._claim_jobs(self.config.batch_size)

        if not jobs:
            return 0, 0

        logger.info(f"Processing batch of {len(jobs)} jobs")

        processed = 0
        failed = 0
        deadline = time.monotonic() + BATCH_SECONDS
        for i, job in enumerate(jobs):
            # A shutdown polled between jobs stops here too, so the rest go
            # back to the queue instead of waiting out the visibility timeout.
            if time.monotonic() > deadline or not self.running:
                self._release_jobs(jobs[i:])
                break
            if self.process_job(job):
                processed += 1
                QUEUE_PROCESSED.labels(queue="triage", status="success").inc()
            else:
                failed += 1
                QUEUE_PROCESSED.labels(queue="triage", status="error").inc()
            # Throttled to signal_poll_interval inside; each job keeps the
            # rules it started with, so a reload between jobs is safe.
            self._check_and_process_signals()

        return processed, failed

    def _release_jobs(self, jobs: list[dict[str, Any]]) -> None:
        """Hand unstarted jobs back without spending an attempt; they keep
        their created_at, so their place in line is unchanged."""
        released = 0
        with self._get_conn() as conn:
            for job in jobs:
                try:
                    released += release(conn, job["id"], 0, self._claim_token)
                except Exception as e:
                    # The job stays claimed and the visibility timeout frees it.
                    logger.warning(f"release of job {job['id']} failed: {e}")
        logger.info(f"Batch stopped early; released {released} of {len(jobs)} jobs")

    def run(self) -> None:
        """Main processing loop."""
        self._ensure_schema()

        logger.info(f"Triage worker started (worker_id={self.worker_id})")

        # Register worker in database
        try:
            with self._get_conn() as conn:
                register_worker(conn, self.worker_id, "triage", self.config_version)
        except Exception as e:
            logger.warning(f"Failed to register worker status: {e}")

        total_processed = 0
        total_failed = 0

        try:
            while self.running:
                # Check for control signals (config reload, shutdown, etc.)
                # Also updates heartbeat
                self._check_and_process_signals()

                # Cleanup stale worker entries periodically (every 5 minutes)
                self._cleanup_stale_workers()
                self._ask_questions()

                processed, failed = self._process_batch()

                if processed == 0 and failed == 0:
                    # Queue is idle - try convergence (idle-time processing)
                    convergence_job = self._converge_and_get_next_email()
                    if convergence_job:
                        gmail_id = convergence_job["gmail_id"]
                        start_time = time.time()
                        processed_convergence = False
                        try:
                            email = self._get_email_data(gmail_id)
                            if not email:
                                logger.warning(
                                    f"Convergence: Parsed email not found: {gmail_id}"
                                )
                                ERRORS.labels(
                                    service="triage-worker",
                                    error_type="email_not_found",
                                ).inc()
                                self._mark_convergence_failed(gmail_id)
                            else:
                                if not email.body:
                                    email.body = self._get_body_from_api(gmail_id)

                                rules, version = self.rules, self.config_version
                                path: list[tuple[str, int | None]] = []
                                (
                                    merged_action,
                                    chain_results,
                                    truncated,
                                ) = evaluate_or_rules_only(rules, email, self.llm, path)
                                matched_chains = [
                                    r.chain
                                    for r in chain_results
                                    if r.matched and r.chain
                                ]
                                # Apply default label if no chains produced labels
                                if merged_action is None or not merged_action.add_label:
                                    default_label = rules.default_label
                                    if rules.label_prefix:
                                        default_label = (
                                            f"{rules.label_prefix}/{default_label}"
                                        )
                                    if merged_action is None:
                                        merged_action = Action(
                                            add_label=[default_label]
                                        )
                                    else:
                                        merged_action.add_label = [default_label]
                                llm_result = next(
                                    (
                                        r
                                        for r in chain_results
                                        if r.matched and r.llm_category
                                    ),
                                    None,
                                )
                                result = EvaluationResult(
                                    matched=merged_action is not None,
                                    chain=(
                                        ",".join(matched_chains)
                                        if matched_chains
                                        else None
                                    ),
                                    rule_index=0,
                                    action=merged_action,
                                    llm_category=(
                                        llm_result.llm_category if llm_result else None
                                    ),
                                    llm_confidence=(
                                        llm_result.llm_confidence
                                        if llm_result
                                        else None
                                    ),
                                    llm_reasoning=(
                                        llm_result.llm_reasoning if llm_result else None
                                    ),
                                    trace=[t for r in chain_results for t in r.trace],
                                )

                                action_executed = False
                                if result.matched and result.action:
                                    action_executed = self._execute_action(
                                        gmail_id, priority=0
                                    )
                                    if action_executed:
                                        logger.info(
                                            f"Convergence processed {gmail_id}: "
                                            f"chains={matched_chains}, "
                                            f"action={result.action}"
                                        )
                                        QUEUE_PROCESSED.labels(
                                            queue="labeling", status="enqueued"
                                        ).inc()
                                    else:
                                        logger.warning(
                                            f"Convergence action failed for "
                                            f"{gmail_id}: {result.action}"
                                        )
                                else:
                                    if not result.matched:
                                        logger.info(
                                            f"Convergence: No match for {gmail_id}"
                                        )
                                    else:
                                        logger.info(
                                            f"Convergence: Matched but no action "
                                            f"for {gmail_id}"
                                        )

                                self._store_classification(
                                    email,
                                    result,
                                    action_executed,
                                    (
                                        None
                                        if truncated
                                        else self._footprint(
                                            rules, path, email.from_addr
                                        )
                                    ),
                                    version,
                                )
                                method = "llm" if result.llm_category else "rule"
                                EMAILS_CLASSIFIED.labels(method=method).inc()
                                processed_convergence = True

                        except LLMError as e:
                            logger.error(
                                f"Convergence LLM error processing {gmail_id}: {e}"
                            )
                            ERRORS.labels(
                                service="triage-worker", error_type="llm_error"
                            ).inc()
                            if is_transient(e):
                                self._defer_convergence(gmail_id)
                                time.sleep(self.config.poll_interval)
                            else:
                                self._mark_convergence_failed(gmail_id)
                        except Exception as e:
                            logger.error(
                                f"Convergence failed to process {gmail_id}: {e}",
                                exc_info=True,
                            )
                            ERRORS.labels(
                                service="triage-worker", error_type="job_failed"
                            ).inc()
                            # Mark as processed to prevent infinite retry
                            self._mark_convergence_failed(gmail_id)
                        finally:
                            PROCESSING_DURATION.labels(
                                queue="convergence", operation="process"
                            ).observe(time.time() - start_time)

                        if processed_convergence:
                            total_processed += 1
                            self.jobs_processed += 1
                            logger.debug("Processed 1 convergence email")
                            QUEUE_PROCESSED.labels(
                                queue="convergence", status="success"
                            ).inc()
                        else:
                            total_failed += 1
                            logger.error("Convergence processing failed")
                            QUEUE_PROCESSED.labels(
                                queue="convergence", status="error"
                            ).inc()
                        continue  # Check for more work immediately

                    # No convergence work either, sleep
                    logger.debug(f"No jobs, sleeping {self.config.poll_interval}s")
                    time.sleep(self.config.poll_interval)
                    continue

                total_processed += processed
                total_failed += failed
                self.jobs_processed += processed  # Track for status updates

                if (total_processed + total_failed) % 100 == 0:
                    logger.info(
                        f"Progress: {total_processed} processed, {total_failed} failed"
                    )

        finally:
            # Deregister worker on shutdown
            try:
                with self._get_conn() as conn:
                    deregister_worker(conn, self.worker_id)
            except Exception as e:
                logger.warning(f"Failed to deregister worker: {e}")

            logger.info(
                f"Triage worker stopped: "
                f"{total_processed} processed, {total_failed} failed"
            )

    def run_once(self) -> tuple[int, int]:
        """Process all pending jobs once, then exit. Returns (processed, failed)."""
        self._ensure_schema()

        logger.info("Triage worker running once")

        total_processed = 0
        total_failed = 0

        while True:
            processed, failed = self._process_batch()

            if processed == 0 and failed == 0:
                break

            total_processed += processed
            total_failed += failed

            if (total_processed + total_failed) % 100 == 0:
                logger.info(
                    f"Progress: {total_processed} processed, {total_failed} failed"
                )

        logger.info(
            f"Triage worker complete: {total_processed} processed, "
            f"{total_failed} failed"
        )
        return total_processed, total_failed


def ensure_config_schema(config: Config) -> None:
    """Ensure triage config tables exist in database.

    Must be called before load_initial_config() on fresh databases.
    Table definitions match the production schema exactly.
    """
    with (
        psycopg2.connect(
            host=config.postgres_host,
            port=config.postgres_port,
            dbname=config.postgres_db,
            user=config.postgres_user,
            password=config.postgres_password,
        ) as conn,
        conn.cursor() as cur,
    ):
        cur.execute(
            """
                -- Config versions: versioned snapshots of triage rules
                CREATE TABLE IF NOT EXISTS triage_config_versions (
                    id BIGSERIAL PRIMARY KEY,
                    version INTEGER NOT NULL UNIQUE,
                    config_hash TEXT NOT NULL,
                    label_prefix TEXT NOT NULL DEFAULT 'Cortex',
                    default_label TEXT NOT NULL DEFAULT 'Uncategorized',
                    intents JSONB NOT NULL DEFAULT '{}',
                    email_categories JSONB NOT NULL DEFAULT '{}',
                    prompts JSONB NOT NULL DEFAULT '{}',
                    body_extraction_prompts JSONB NOT NULL DEFAULT '{}',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    created_by TEXT NOT NULL,
                    notes TEXT,
                    is_active BOOLEAN NOT NULL DEFAULT FALSE,
                    rolled_back_from INTEGER
                        REFERENCES triage_config_versions(version)
                );

                -- Migration: add default_label if missing (existing deployments)
                ALTER TABLE triage_config_versions
                    ADD COLUMN IF NOT EXISTS default_label TEXT NOT NULL
                    DEFAULT 'Uncategorized';

                CREATE INDEX IF NOT EXISTS idx_config_created_at
                    ON triage_config_versions(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_config_hash
                    ON triage_config_versions(config_hash);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_config_only_one_active
                    ON triage_config_versions(is_active) WHERE is_active = true;
                CREATE INDEX IF NOT EXISTS idx_config_versions_active
                    ON triage_config_versions(version DESC) WHERE is_active = true;
                CREATE INDEX IF NOT EXISTS idx_config_versions_hash
                    ON triage_config_versions(config_hash);

                -- Auto-assign version number
                CREATE OR REPLACE FUNCTION assign_config_version()
                RETURNS TRIGGER AS $$
                BEGIN
                    IF NEW.version IS NULL THEN
                        SELECT COALESCE(MAX(version), 0) + 1
                        INTO NEW.version
                        FROM triage_config_versions;
                    END IF;
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;

                DROP TRIGGER IF EXISTS assign_config_version_trigger
                    ON triage_config_versions;
                CREATE TRIGGER assign_config_version_trigger
                    BEFORE INSERT ON triage_config_versions
                    FOR EACH ROW
                    EXECUTE FUNCTION assign_config_version();

                -- Deactivate old configs (by id)
                CREATE OR REPLACE FUNCTION deactivate_old_configs()
                RETURNS TRIGGER AS $$
                BEGIN
                    IF NEW.is_active = TRUE THEN
                        UPDATE triage_config_versions
                        SET is_active = FALSE
                        WHERE id != NEW.id AND is_active = TRUE;
                    END IF;
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;

                DROP TRIGGER IF EXISTS deactivate_old_configs_trigger
                    ON triage_config_versions;
                CREATE TRIGGER deactivate_old_configs_trigger
                    BEFORE INSERT OR UPDATE ON triage_config_versions
                    FOR EACH ROW
                    WHEN (NEW.is_active = TRUE)
                    EXECUTE FUNCTION deactivate_old_configs();

                -- Deactivate old configs (by version)
                CREATE OR REPLACE FUNCTION deactivate_old_config_versions()
                RETURNS TRIGGER AS $$
                BEGIN
                    IF NEW.is_active = TRUE THEN
                        UPDATE triage_config_versions
                        SET is_active = FALSE
                        WHERE version != NEW.version AND is_active = TRUE;
                    END IF;
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;

                DROP TRIGGER IF EXISTS trg_deactivate_old_configs
                    ON triage_config_versions;
                CREATE TRIGGER trg_deactivate_old_configs
                    BEFORE INSERT OR UPDATE ON triage_config_versions
                    FOR EACH ROW
                    WHEN (NEW.is_active = TRUE)
                    EXECUTE FUNCTION deactivate_old_config_versions();

                -- Rule chains within a config version
                CREATE TABLE IF NOT EXISTS triage_chains (
                    id BIGSERIAL PRIMARY KEY,
                    config_version INTEGER NOT NULL
                        REFERENCES triage_config_versions(version)
                        ON DELETE CASCADE,
                    chain_name TEXT NOT NULL,
                    display_order INTEGER NOT NULL DEFAULT 0,
                    auto_run BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                -- Migration: add auto_run if missing (existing deployments)
                ALTER TABLE triage_chains
                    ADD COLUMN IF NOT EXISTS auto_run BOOLEAN NOT NULL DEFAULT FALSE;

                CREATE UNIQUE INDEX IF NOT EXISTS unique_chain
                    ON triage_chains(config_version, chain_name);
                CREATE INDEX IF NOT EXISTS idx_chains_config
                    ON triage_chains(config_version);
                CREATE INDEX IF NOT EXISTS idx_chains_name
                    ON triage_chains(config_version, chain_name);
                CREATE INDEX IF NOT EXISTS idx_chains_version
                    ON triage_chains(config_version);

                -- Individual rules within chains (linked list)
                CREATE TABLE IF NOT EXISTS triage_rules (
                    id BIGSERIAL PRIMARY KEY,
                    chain_id BIGINT NOT NULL
                        REFERENCES triage_chains(id) ON DELETE CASCADE,
                    config_version INTEGER NOT NULL
                        REFERENCES triage_config_versions(version)
                        ON DELETE CASCADE,
                    prev_rule_id BIGINT
                        REFERENCES triage_rules(id) ON DELETE SET NULL,
                    next_rule_id BIGINT
                        REFERENCES triage_rules(id) ON DELETE SET NULL,
                    match_condition JSONB NOT NULL DEFAULT '{}',
                    variables JSONB,
                    action JSONB,
                    jump_to_chain TEXT,
                    return_to_parent BOOLEAN DEFAULT FALSE,
                    llm_config JSONB,
                    routes JSONB,
                    rule_name TEXT,
                    description TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    row_version INTEGER NOT NULL DEFAULT 1
                );

                CREATE INDEX IF NOT EXISTS idx_rules_chain
                    ON triage_rules(chain_id);
                CREATE INDEX IF NOT EXISTS idx_rules_chain_head
                    ON triage_rules(chain_id) WHERE prev_rule_id IS NULL;
                CREATE INDEX IF NOT EXISTS idx_rules_config
                    ON triage_rules(config_version);
                CREATE INDEX IF NOT EXISTS idx_rules_next
                    ON triage_rules(next_rule_id);
                CREATE INDEX IF NOT EXISTS idx_rules_prev
                    ON triage_rules(prev_rule_id);
                CREATE INDEX IF NOT EXISTS idx_rules_version
                    ON triage_rules(config_version);

                -- Email-to-action mappings (global, not versioned)
                CREATE TABLE IF NOT EXISTS triage_email_mappings (
                    id BIGSERIAL PRIMARY KEY,
                    mapping_type TEXT NOT NULL,
                    email_address TEXT NOT NULL,
                    label TEXT NOT NULL,
                    archive BOOLEAN,
                    mark_read BOOLEAN,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    created_by TEXT,
                    updated_by TEXT,
                    deleted_at TIMESTAMPTZ
                    -- NO unconditional UNIQUE (mapping_type, email_address).
                    -- It counts soft-deleted rows, so a mapping that was
                    -- deleted could never be recreated, and it SHADOWS the
                    -- partial index below that the importer's
                    -- ON CONFLICT (mapping_type, email_address)
                    --   WHERE deleted_at IS NULL
                    -- is written to infer. postmark migration 004 drops it on
                    -- existing databases; this line was silently putting it
                    -- back on every fresh one (cortex-qvnz, from cortex-apd6).
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_email_mappings_active
                    ON triage_email_mappings(mapping_type, email_address)
                    WHERE deleted_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_email_mappings_email
                    ON triage_email_mappings(email_address)
                    WHERE deleted_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_email_mappings_lookup
                    ON triage_email_mappings(mapping_type, email_address)
                    WHERE deleted_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_email_mappings_type
                    ON triage_email_mappings(mapping_type)
                    WHERE deleted_at IS NULL;

                -- Change history for email mappings
                CREATE TABLE IF NOT EXISTS triage_email_mappings_history (
                    id BIGSERIAL PRIMARY KEY,
                    mapping_id BIGINT,
                    mapping_type TEXT NOT NULL,
                    email_address TEXT NOT NULL,
                    label TEXT NOT NULL,
                    archive BOOLEAN,
                    mark_read BOOLEAN,
                    change_type TEXT NOT NULL,
                    changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    changed_by TEXT NOT NULL,
                    previous_label TEXT,
                    previous_archive BOOLEAN,
                    previous_mark_read BOOLEAN
                );

                -- Worker signal queue
                CREATE TABLE IF NOT EXISTS worker_signals (
                    id BIGSERIAL PRIMARY KEY,
                    signal_type TEXT NOT NULL,
                    target_worker TEXT NOT NULL,
                    payload JSONB,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    expires_at TIMESTAMPTZ,
                    processed_at TIMESTAMPTZ,
                    processed_by TEXT,
                    status TEXT NOT NULL DEFAULT 'pending'
                );

                CREATE INDEX IF NOT EXISTS idx_signals_pending
                    ON worker_signals(created_at)
                    WHERE status = 'pending';
                CREATE INDEX IF NOT EXISTS idx_signals_processed_at
                    ON worker_signals(processed_at)
                    WHERE status = 'processed';
                CREATE INDEX IF NOT EXISTS idx_signals_target
                    ON worker_signals(target_worker, status);
                CREATE INDEX IF NOT EXISTS idx_signals_worker
                    ON worker_signals(target_worker, status);

                -- Worker status tracking (heartbeat, config version)
                CREATE TABLE IF NOT EXISTS worker_status (
                    id BIGSERIAL PRIMARY KEY,
                    worker_id TEXT NOT NULL UNIQUE,
                    worker_type TEXT NOT NULL
                        CHECK (worker_type IN (
                            'triage', 'labeling', 'parse', 'attachment'
                        )),
                    current_config_version INTEGER
                        REFERENCES triage_config_versions(version),
                    last_reload_at TIMESTAMPTZ,
                    status TEXT NOT NULL DEFAULT 'running',
                    last_heartbeat TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    jobs_processed BIGINT NOT NULL DEFAULT 0,
                    hostname TEXT,
                    pid INTEGER
                );

                CREATE INDEX IF NOT EXISTS idx_worker_status_type
                    ON worker_status(worker_type, status);
                CREATE INDEX IF NOT EXISTS idx_worker_status_heartbeat
                    ON worker_status(last_heartbeat DESC);
                CREATE INDEX IF NOT EXISTS idx_worker_status_config
                    ON worker_status(current_config_version);
                """
        )
        conn.commit()
    logger.info("Config schema ensured")


def load_initial_config(config: Config) -> tuple[RulesConfig, int]:
    """Load config from database on startup.

    Returns:
        (rules, config_version)

    Raises:
        ConfigLoadError: If config cannot be loaded from database
    """
    try:
        with psycopg2.connect(
            host=config.postgres_host,
            port=config.postgres_port,
            dbname=config.postgres_db,
            user=config.postgres_user,
            password=config.postgres_password,
        ) as conn:
            rules = load_config_from_db(conn)

            # Get version number
            with conn.cursor() as cursor:
                cursor.execute(_GET_ACTIVE_CONFIG_VERSION_SQL)
                row = cursor.fetchone()
                config_version = row[0] if row else None

            if config_version is None:
                raise ConfigLoadError("No active config version found in database")

            logger.info(f"✓ Loaded config from database (version {config_version})")
            return rules, config_version
    except psycopg2.Error as e:
        raise ConfigLoadError(f"Database error during initial config load: {e}") from e


def main() -> None:
    # Configure logging
    log_level = os.environ.get("LOG_LEVEL", "INFO")
    configure_logging(service_name="triage-worker", level=log_level)
    parser = argparse.ArgumentParser(description="Triage worker service")
    parser.add_argument(
        "--once", action="store_true", help="Process all pending jobs once and exit"
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="Number of jobs to process per batch (default: 100)",
    )
    args = parser.parse_args()

    # All config from environment
    # Support both LLM_URL (new) and OLLAMA_URL (legacy)
    llm_url = os.environ.get("LLM_URL") or os.environ.get("OLLAMA_URL")
    # Fatal rather than a warning, unlike similarity.py's optional leg: this
    # worker cannot classify anything without the LLM, so starting it with a
    # credential that cannot be sent only produces failing jobs. A blank value
    # is NOT fatal -- see normalized_api_key.
    try:
        llm_api_key = normalized_api_key(os.environ.get("LLM_API_KEY"))
    except InvalidAPIKey as exc:
        logger.error(f"{exc}")
        sys.exit(1)

    required_vars = [
        "POSTGRES_HOST",
        "POSTGRES_DB",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "DUCKDB_API_URL",
        "GMAIL_TOKEN_PATH",
    ]
    missing = [v for v in required_vars if not os.environ.get(v)]
    if not llm_url:
        missing.append("LLM_URL or OLLAMA_URL")
    if missing:
        logger.error(f"Missing required environment variables: {', '.join(missing)}")
        sys.exit(1)

    # Type guard: llm_url is guaranteed to be str at this point
    assert llm_url is not None

    # Start metrics server
    try:
        metrics_port = int(os.environ.get("METRICS_PORT", "8000"))
    except ValueError:
        logger.error("Invalid METRICS_PORT, using default 8000")
        metrics_port = 8000
    start_metrics_server(port=metrics_port)
    logger.info(f"Metrics server started on port {metrics_port}")

    config = Config(
        postgres_host=os.environ["POSTGRES_HOST"],
        postgres_port=int(os.environ.get("POSTGRES_PORT", "5432")),
        postgres_db=os.environ["POSTGRES_DB"],
        postgres_user=os.environ["POSTGRES_USER"],
        postgres_password=os.environ["POSTGRES_PASSWORD"],
        duckdb_api_url=os.environ["DUCKDB_API_URL"],
        llm_url=llm_url,
        llm_api_key=llm_api_key,
        gmail_token_path=os.environ["GMAIL_TOKEN_PATH"],
        batch_size=args.batch_size,
        enable_convergence=os.environ.get("ENABLE_CONVERGENCE", "true").lower()
        == "true",
        question_min_volume=int(os.environ.get("CORTEX_QUESTION_MIN_VOLUME", "10")),
        question_confidence=float(os.environ.get("CORTEX_QUESTION_CONFIDENCE", "0.70")),
    )

    # Ensure config tables exist (safe on fresh databases)
    try:
        ensure_config_schema(config)
    except Exception as e:
        logger.error(f"Failed to ensure config schema: {e}")
        sys.exit(1)

    # Load and validate rules from database
    try:
        rules, config_version = load_initial_config(config)
        errors = validate_rules(rules)
        if errors:
            for error in errors:
                logger.error(f"Rules validation error: {error}")
            sys.exit(1)
    except Exception as e:
        logger.error(f"Failed to load rules: {e}")
        sys.exit(1)

    # Initialize clients
    llm = build_llm_client(config)
    gmail = GmailClient(config.gmail_token_path)

    worker = TriageWorker(config, rules, llm, gmail, config_version=config_version)

    # Handle signals for graceful shutdown and config reload
    def shutdown_handler(signum: int, frame: Any) -> None:
        logger.info("Received shutdown signal")
        worker.stop()

    def reload_handler(signum: int, frame: Any) -> None:
        logger.info("Received SIGHUP - reloading rules")
        worker.reload_rules()

    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGHUP, reload_handler)

    try:
        if args.once:
            processed, failed = worker.run_once()
            sys.exit(0 if failed == 0 else 1)
        else:
            worker.run()
    finally:
        worker.close()


if __name__ == "__main__":
    main()
