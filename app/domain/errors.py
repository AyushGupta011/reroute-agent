"""Domain error hierarchy."""


class DomainError(Exception):
    """Base error for domain rule violations."""


class ValidationError(DomainError):
    """Invalid domain value or invariant violation."""


class CurrencyMismatchError(DomainError):
    """Attempted to compare or combine different currencies without an explicit FX rate."""


class InvalidStateTransitionError(DomainError):
    """Attempted a booking state transition not permitted by the state machine."""


class DuplicateEventError(DomainError):
    """Webhook or flight-status event id has already been processed."""


class DuplicateDisruptionError(DomainError):
    """A disruption already exists for (trip_id, flight_number, flight_date)."""


class ActiveBookingExistsError(DomainError):
    """A disruption already has an active, UNKNOWN, or confirmed booking."""


class BookingConflictError(DomainError):
    """Compare-and-swap version mismatch or active lease held by another worker."""


class PaymentNotSettledError(DomainError):
    """Previous booking attempt payment is neither NONE nor RELEASED."""


class UnauthorizedApprovalError(DomainError):
    """Caller is not authorized to approve this booking."""


class DemoApprovalNotAllowedError(UnauthorizedApprovalError):
    """Web demo approval violated mode, session, or fake-provider restrictions."""


class ApprovalExpiredError(DomainError):
    """Approval deadline has passed."""


class ProviderConfigError(DomainError):
    """Configured provider is missing, unknown, or disallowed."""
