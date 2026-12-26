"""Strict config-driven provider resolution (never falls back to another provider)."""

from collections.abc import Mapping

from app.domain.config import AppConfig
from app.domain.errors import DemoApprovalNotAllowedError, ProviderConfigError
from app.domain.models import Option, TravelMode
from app.ports.bus_provider import BusProviderPort
from app.ports.flight_provider import FlightProviderPort

ALLOWED_DEMO_WEB_PROVIDERS: frozenset[str] = frozenset({"fake", "mock_airline"})


class ProviderRegistry:
    def __init__(
        self,
        config: AppConfig,
        *,
        flight_providers: Mapping[str, FlightProviderPort] | None = None,
        bus_providers: Mapping[str, BusProviderPort] | None = None,
    ) -> None:
        self._config = config
        self._flight_providers = dict(flight_providers or {})
        self._bus_providers = dict(bus_providers or {})

    @property
    def config(self) -> AppConfig:
        return self._config

    def get_flight_provider(self) -> FlightProviderPort:
        name = self._config.flight_provider
        if name == "duffel_test":
            raise ProviderConfigError(
                "Duffel adapter is skipped in this build (use 'fake' or 'mock_airline'); "
                "any future Duffel adapter must require a duffel_test_ token"
            )
        provider = self._flight_providers.get(name)
        if provider is None:
            raise ProviderConfigError(
                f"Configured flight provider {name!r} is not available; fallback is forbidden"
            )
        return provider

    def get_bus_provider(self) -> BusProviderPort:
        name = self._config.bus_provider
        provider = self._bus_providers.get(name)
        if provider is None:
            raise ProviderConfigError(
                f"Configured bus provider {name!r} is not available; fallback is forbidden"
            )
        return provider

    def get_provider_for_mode(self, mode: TravelMode) -> FlightProviderPort | BusProviderPort:
        if mode is TravelMode.FLIGHT:
            return self.get_flight_provider()
        if mode is TravelMode.BUS:
            return self.get_bus_provider()
        raise ProviderConfigError(f"Unsupported travel mode: {mode!r}")

    def assert_provider_matches(self, option: Option) -> FlightProviderPort | BusProviderPort:
        provider = self.get_provider_for_mode(option.mode)
        if option.provider != provider.provider_name:
            raise ProviderConfigError(
                f"Option provider {option.provider!r} does not match configured provider "
                f"{provider.provider_name!r}; fallback is forbidden"
            )
        return provider

    def assert_demo_web_providers_mock(self, option: Option | None = None) -> None:
        if (
            self._config.flight_provider not in ALLOWED_DEMO_WEB_PROVIDERS
            or self._config.bus_provider not in ALLOWED_DEMO_WEB_PROVIDERS
        ):
            raise DemoApprovalNotAllowedError(
                "Web demo approval is allowed only with mock providers (fake or mock_airline)"
            )
        if option is not None and option.provider not in ALLOWED_DEMO_WEB_PROVIDERS:
            raise DemoApprovalNotAllowedError(
                f"Web demo approval is forbidden for real provider {option.provider!r}"
            )
