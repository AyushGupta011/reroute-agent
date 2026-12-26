"""Fake preference parser with optional failure injection to simulate LLM outages."""

from collections.abc import Sequence
from datetime import date

from app.domain.models import PreferencePatch, UserRules
from app.domain.parser_fallback import (
    explain_options_deterministic,
    parse_preferences_deterministic,
)
from app.domain.ranking import RankedOption


class FakePreferenceParser:
    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.fail_with = fail_with
        self.parse_calls: int = 0
        self.explain_calls: int = 0

    def parse_preferences(
        self,
        text: str,
        base_rules: UserRules,
        trip_date: date,
    ) -> PreferencePatch:
        self.parse_calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return parse_preferences_deterministic(text, base_rules, trip_date)

    def explain_options(self, ranked: Sequence[RankedOption], rules: UserRules) -> str:
        self.explain_calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return explain_options_deterministic(ranked, rules)
