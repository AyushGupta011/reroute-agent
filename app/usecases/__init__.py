"""Application use cases orchestrating domain rules through ports."""

from app.usecases.book_option import BookOptionResult, book_option
from app.usecases.handle_cancellation import HandleCancellationResult, handle_cancellation
from app.usecases.parse_preferences import explain_ranked_options, parse_user_preferences
from app.usecases.provider_registry import ProviderRegistry
from app.usecases.reconcile_booking import (
    ReconciliationSummary,
    SettlementRetrySummary,
    StaleRecoverySummary,
    expire_overdue_approvals,
    mark_stale_bookings_unknown,
    reconcile_unknown_bookings,
    recover_stale_approved_bookings,
    recover_stale_in_progress_bookings,
    recover_stale_payment_held_bookings,
    retry_pending_payment_settlements,
)
from app.usecases.retry_booking import RetryBookingResult, start_retry_booking
from app.usecases.search_options import search_options

__all__ = [
    "BookOptionResult",
    "HandleCancellationResult",
    "ProviderRegistry",
    "ReconciliationSummary",
    "RetryBookingResult",
    "SettlementRetrySummary",
    "StaleRecoverySummary",
    "book_option",
    "expire_overdue_approvals",
    "explain_ranked_options",
    "handle_cancellation",
    "mark_stale_bookings_unknown",
    "parse_user_preferences",
    "reconcile_unknown_bookings",
    "recover_stale_approved_bookings",
    "recover_stale_in_progress_bookings",
    "recover_stale_payment_held_bookings",
    "retry_pending_payment_settlements",
    "search_options",
    "start_retry_booking",
]
