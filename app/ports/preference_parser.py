"""LLM-backed preference parser and option explainer port."""

from collections.abc import Sequence
from datetime import date
from typing import Protocol

from app.domain.models import PreferencePatch, UserRules
from app.domain.ranking import RankedOption


class PreferenceParserPort(Protocol):
    def parse_preferences(
        self,
        text: str,
        base_rules: UserRules,
        trip_date: date,
    ) -> PreferencePatch: ...

    def explain_options(self, ranked: Sequence[RankedOption], rules: UserRules) -> str: ...
