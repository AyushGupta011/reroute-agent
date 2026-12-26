"""Application container wiring ports and adapters strictly by configuration."""

from __future__ import annotations

from dataclasses import dataclass

from app.adapters.fake_bus_provider import FakeBusProvider
from app.adapters.fake_flight_provider import FakeFlightProvider
from app.adapters.fake_notifier import FakeNotifier
from app.adapters.groq_parser import LangGraphGroqPreferenceParser
from app.adapters.postgres_payments import PostgresSimulatedPayments
from app.adapters.postgres_repository import (
    PostgresOutboxRelay,
    PostgresRepository,
    build_engine,
)
from app.adapters.redis_queue import RedisJobQueue
from app.adapters.sample_data import build_default_mock_buses, build_default_mock_flights
from app.adapters.system_clock import SystemClock
from app.api.rate_limit import RateLimiter
from app.ports.clock import ClockPort
from app.ports.notifier import NotifierPort
from app.ports.payments import PaymentsPort
from app.ports.preference_parser import PreferenceParserPort
from app.ports.repository import RepositoryPort
from app.settings import Settings
from app.usecases.provider_registry import ProviderRegistry


@dataclass
class AppContainer:
    settings: Settings
    repo: RepositoryPort
    payments: PaymentsPort
    notifier: NotifierPort
    clock: ClockPort
    registry: ProviderRegistry
    preference_parser: PreferenceParserPort | None
    rate_limiter: RateLimiter
    queue: RedisJobQueue | None = None
    outbox_relay: PostgresOutboxRelay | None = None


def build_default_container(settings: Settings | None = None) -> AppContainer:
    cfg = settings or Settings()
    engine = build_engine(cfg.database_url)
    repo = PostgresRepository(engine)
    payments = PostgresSimulatedPayments(engine)
    queue = RedisJobQueue(cfg.redis_url, queue_key=cfg.redis_queue_key)
    relay = PostgresOutboxRelay(engine, queue)
    flight_provider = FakeFlightProvider(build_default_mock_flights())
    bus_provider = FakeBusProvider(build_default_mock_buses())
    registry = ProviderRegistry(
        cfg.to_domain_config(),
        flight_providers={"fake": flight_provider},
        bus_providers={"fake": bus_provider},
    )
    parser: PreferenceParserPort | None = (
        LangGraphGroqPreferenceParser(api_key=cfg.groq_api_key, model=cfg.groq_model)
        if cfg.groq_api_key.strip()
        else None
    )
    return AppContainer(
        settings=cfg,
        repo=repo,
        payments=payments,
        notifier=FakeNotifier(),
        clock=SystemClock(),
        registry=registry,
        preference_parser=parser,
        rate_limiter=RateLimiter(
            requests_per_minute=cfg.rate_limit_requests_per_minute,
            redis_client=queue.client,
        ),
        queue=queue,
        outbox_relay=relay,
    )
