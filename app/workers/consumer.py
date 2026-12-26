"""Redis job consumer, transactional outbox relay loop, and recovery sweeps."""

from __future__ import annotations

import logging
import time
from typing import Any
from uuid import uuid4

from app.adapters.telegram import configure_telegram_logging
from app.api.dependencies import AppContainer, build_default_container
from app.domain.models import ApprovalChannel
from app.domain.states import BookingState
from app.usecases.book_option import book_option
from app.usecases.reconcile_booking import (
    expire_overdue_approvals,
    reconcile_unknown_bookings,
    recover_stale_in_progress_bookings,
    retry_pending_payment_settlements,
)
from app.usecases.search_options import search_options

logger = logging.getLogger(__name__)


class JobProcessor:
    def __init__(self, container: AppContainer, *, worker_id: str | None = None) -> None:
        self._c = container
        self._worker_id = worker_id or f"worker_{uuid4().hex[:8]}"

    def process_job(self, job: dict[str, Any]) -> str:
        event_type = job.get("event_type")
        payload = job.get("payload") or {}

        if event_type == "search_options":
            return self._handle_search(payload)
        if event_type == "book_option":
            return self._handle_book(payload)
        if event_type == "reconcile":
            self.run_maintenance_sweeps()
            return "reconciled"
        logger.warning("Ignoring unknown job type: %r", event_type)
        return "ignored"

    def _handle_search(self, payload: dict[str, Any]) -> str:
        booking_id = str(payload.get("booking_id", ""))
        if not booking_id:
            return "invalid"
        now = self._c.clock.now_utc()
        leased = self._c.repo.claim_booking_lease(
            booking_id,
            owner=self._worker_id,
            now_utc=now,
            lease_ttl_seconds=self._c.registry.config.lease_ttl_seconds,
            expected_states={BookingState.DETECTED},
        )
        if leased is None:
            return "skipped_already_handled_or_leased"
        try:
            trip = self._c.repo.get_trip(leased.trip_id)
            rules = self._c.repo.get_user_rules(leased.trip_id)
            if trip is None or rules is None:
                return "missing_trip"
            updated, _ = search_options(
                booking=leased,
                trip=trip,
                rules=rules,
                repo=self._c.repo,
                registry=self._c.registry,
                notifier=self._c.notifier,
                clock=self._c.clock,
                preference_parser=self._c.preference_parser,
                actor=f"worker:{self._worker_id}",
                lease_owner=self._worker_id,
            )
            return updated.state.value
        finally:
            self._c.repo.release_booking_lease(booking_id, owner=self._worker_id)

    def _handle_book(self, payload: dict[str, Any]) -> str:
        res = book_option(
            booking_id=str(payload["booking_id"]),
            option_id=str(payload["option_id"]),
            channel=ApprovalChannel(str(payload["channel"])),
            actor_id=str(payload["actor_id"]),
            session_id=payload.get("session_id"),
            repo=self._c.repo,
            registry=self._c.registry,
            payments=self._c.payments,
            notifier=self._c.notifier,
            clock=self._c.clock,
            preference_parser=self._c.preference_parser,
            worker_id=self._worker_id,
        )
        return res.status

    def run_maintenance_sweeps(self) -> None:
        expire_overdue_approvals(
            repo=self._c.repo,
            notifier=self._c.notifier,
            clock=self._c.clock,
            lease_ttl_seconds=self._c.registry.config.lease_ttl_seconds,
            worker_id=self._worker_id,
        )
        recover_stale_in_progress_bookings(
            repo=self._c.repo,
            registry=self._c.registry,
            payments=self._c.payments,
            notifier=self._c.notifier,
            clock=self._c.clock,
            worker_id=self._worker_id,
        )
        reconcile_unknown_bookings(
            repo=self._c.repo,
            registry=self._c.registry,
            payments=self._c.payments,
            notifier=self._c.notifier,
            clock=self._c.clock,
            worker_id=self._worker_id,
        )
        retry_pending_payment_settlements(
            repo=self._c.repo,
            registry=self._c.registry,
            payments=self._c.payments,
            notifier=self._c.notifier,
            clock=self._c.clock,
            worker_id=self._worker_id,
        )


def run_worker_forever(sweep_interval_seconds: float = 5.0) -> None:
    logging.basicConfig(level=logging.INFO)
    container = build_default_container()
    configure_telegram_logging(container.settings.telegram_bot_token)
    processor = JobProcessor(container)
    last_sweep = 0.0
    tg_offset: int | None = None
    logger.info(
        "Worker started (queue=%s, flight_provider=%s, telegram=%s, aeroapi=%s)",
        container.settings.redis_queue_key,
        container.settings.flight_provider,
        bool(container.telegram_poller and container.telegram_poller.enabled),
        bool(container.aeroapi and container.aeroapi.enabled),
    )

    while True:
        try:
            if container.outbox_relay is not None:
                published = container.outbox_relay.publish_pending()
                if published:
                    logger.info("Relayed %d outbox event(s) to Redis", published)

            if container.queue is not None:
                job = container.queue.dequeue(timeout_seconds=1)
                if job is not None:
                    outcome = processor.process_job(job)
                    logger.info("Processed job %s -> %s", job.get("event_type"), outcome)

            if container.telegram_poller is not None and container.telegram_poller.enabled:
                tg_offset, cb_results = container.telegram_poller.poll_once(offset=tg_offset)
                for res in cb_results:
                    logger.info("Telegram callback handled -> %s", res.outcome)

            now_mono = time.monotonic()
            if now_mono - last_sweep >= sweep_interval_seconds:
                processor.run_maintenance_sweeps()
                last_sweep = now_mono
        except Exception:
            logger.exception("Worker loop error; retrying shortly")
            time.sleep(1.0)


if __name__ == "__main__":
    run_worker_forever()
