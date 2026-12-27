"""Application container wiring ports and adapters strictly by configuration."""

from __future__ import annotations

from dataclasses import dataclass

from app.adapters.aeroapi import AeroAPIFlightStatus
from app.adapters.callback_store import InMemoryCallbackStore, PostgresCallbackStore
from app.adapters.fake_bus_provider import FakeBusProvider
from app.adapters.fake_flight_provider import FakeFlightProvider
from app.adapters.fake_notifier import FakeNotifier
from app.adapters.groq_parser import LangGraphGroqPreferenceParser
from app.adapters.mock_airline_provider import MockAirlineProvider
from app.adapters.postgres_payments import PostgresSimulatedPayments
from app.adapters.postgres_repository import (
    PostgresOutboxRelay,
    PostgresRepository,
    build_engine,
)
from app.adapters.redis_queue import RedisJobQueue
from app.adapters.sample_data import build_default_mock_buses, build_default_mock_flights
from app.adapters.system_clock import SystemClock
from app.adapters.telegram import TelegramNotifier, TelegramPoller
from app.api.rate_limit import RateLimiter
from app.ports.callback_store import CallbackStorePort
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
    callback_store: CallbackStorePort | None = None
    telegram_poller: TelegramPoller | None = None
    aeroapi: AeroAPIFlightStatus | None = None
    queue: RedisJobQueue | None = None
    outbox_relay: PostgresOutboxRelay | None = None


def build_default_container(settings: Settings | None = None) -> AppContainer:
    cfg = settings or Settings()
    domain_cfg = cfg.validate_fail_fast()
    engine = build_engine(cfg.database_url)
    repo = PostgresRepository(engine)
    payments = PostgresSimulatedPayments(engine)
    queue = RedisJobQueue(cfg.redis_url, queue_key=cfg.redis_queue_key)
    relay = PostgresOutboxRelay(engine, queue)
    callbacks = PostgresCallbackStore(engine)

    fake_flights = FakeFlightProvider(build_default_mock_flights())
    mock_airline = MockAirlineProvider(
        cfg.mock_airline_base_url,
        timeout_seconds=float(cfg.provider_timeout_seconds),
    )
    buses = FakeBusProvider(build_default_mock_buses())
    registry = ProviderRegistry(
        domain_cfg,
        flight_providers={"fake": fake_flights, "mock_airline": mock_airline},
        bus_providers={"fake": buses},
    )

    clock = SystemClock()
    parser: PreferenceParserPort | None = (
        LangGraphGroqPreferenceParser(api_key=cfg.groq_api_key, model=cfg.groq_model)
        if cfg.groq_api_key.strip()
        else None
    )

    notifier: NotifierPort
    poller: TelegramPoller | None = None
    if cfg.telegram_bot_token.strip():
        notifier = TelegramNotifier(
            bot_token=cfg.telegram_bot_token,
            callback_store=callbacks,
            repo=repo,
        )
        poller = TelegramPoller(
            bot_token=cfg.telegram_bot_token,
            callback_store=callbacks,
            repo=repo,
            registry=registry,
            payments=payments,
            notifier=notifier,
            clock=clock,
            preference_parser=parser,
            poll_timeout_seconds=cfg.telegram_poll_timeout_seconds,
        )
    else:
        notifier = FakeNotifier()

    aeroapi = AeroAPIFlightStatus(api_key=cfg.aeroapi_api_key)

    return AppContainer(
        settings=cfg,
        repo=repo,
        payments=payments,
        notifier=notifier,
        clock=clock,
        registry=registry,
        preference_parser=parser,
        rate_limiter=RateLimiter(
            requests_per_minute=cfg.rate_limit_requests_per_minute,
            redis_client=queue.client,
        ),
        callback_store=callbacks if cfg.telegram_bot_token.strip() else InMemoryCallbackStore(),
        telegram_poller=poller,
        aeroapi=aeroapi,
        queue=queue,
        outbox_relay=relay,
    )
