"""Preference parsing and option explanation with guaranteed non-LLM fallback."""

from collections.abc import Sequence
from datetime import date

from app.domain.models import PreferencePatch, UserRules
from app.domain.parser_fallback import (
    explain_options_deterministic,
    parse_preferences_deterministic,
)
from app.domain.ranking import RankedOption
from app.ports.preference_parser import PreferenceParserPort


def parse_user_preferences(
    text: str,
    base_rules: UserRules,
    trip_date: date,
    parser: PreferenceParserPort | None = None,
) -> PreferencePatch:
    """Parse preference text using optional LLM port, falling back cleanly if unavailable."""
    if parser is not None:
        try:
            return parser.parse_preferences(text, base_rules, trip_date)
        except Exception:
            pass
    return parse_preferences_deterministic(text, base_rules, trip_date)


def explain_ranked_options(
    ranked: Sequence[RankedOption],
    rules: UserRules,
    parser: PreferenceParserPort | None = None,
) -> str:
    """Generate option explanation using optional LLM port, falling back cleanly."""
    if parser is not None:
        try:
            explanation = parser.explain_options(ranked, rules)
            if explanation and explanation.strip():
                return explanation
        except Exception:
            pass
    return explain_options_deterministic(ranked, rules)
