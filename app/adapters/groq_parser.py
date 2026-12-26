"""LangGraph + Groq adapter strictly for preference parsing and option explanations."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, TypedDict

from langchain_groq import ChatGroq
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from app.domain.models import PreferencePatch, TravelMode, UserRules
from app.domain.money import Money
from app.domain.parser_fallback import (
    explain_options_deterministic,
    parse_preferences_deterministic,
)
from app.domain.ranking import RankedOption
from app.domain.time_utils import IST, UTC, format_ist


class _PreferenceSchema(BaseModel):
    max_price_amount: Decimal | None = Field(
        default=None, description="Maximum ticket budget in user's currency (e.g. INR)"
    )
    allowed_modes: list[Literal["FLIGHT", "BUS"]] | None = Field(
        default=None, description="Allowed travel modes; omit if unchanged"
    )
    buffer_minutes: int | None = Field(
        default=None, ge=0, le=360, description="Extra arrival buffer minutes"
    )
    latest_arrival_hhmm_ist: str | None = Field(
        default=None,
        description="Optional latest arrival time in 24h HH:MM IST format",
    )


class _ParseState(TypedDict):
    text: str
    trip_date: str
    currency: str
    parsed: _PreferenceSchema | None


class _ExplainState(TypedDict):
    prompt: str
    explanation: str


class LangGraphGroqPreferenceParser:
    """Uses LangGraph StateGraph + Groq only for parsing preferences and explaining choices."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "llama-3.3-70b-versatile",
        timeout_seconds: float = 10.0,
    ) -> None:
        self._api_key = api_key.strip()
        self._model = model
        self._timeout = timeout_seconds
        self._parse_graph = None
        self._explain_graph = None

    def _build_parse_graph(self):
        if self._parse_graph is not None:
            return self._parse_graph
        llm = ChatGroq(
            api_key=self._api_key,
            model=self._model,
            temperature=0,
            timeout=self._timeout,
            max_retries=1,
        )
        structured = llm.with_structured_output(_PreferenceSchema)

        def parse_node(state: _ParseState) -> dict[str, _PreferenceSchema]:
            prompt = (
                "Extract travel disruption recovery preference changes from the user text. "
                "Return null for any field not explicitly requested. "
                f"Currency is {state['currency']}. Trip date is {state['trip_date']}.\n"
                f"User text: {state['text']}"
            )
            result = structured.invoke(prompt)
            return {"parsed": result}

        graph = StateGraph(_ParseState)
        graph.add_node("parse", parse_node)
        graph.add_edge(START, "parse")
        graph.add_edge("parse", END)
        self._parse_graph = graph.compile()
        return self._parse_graph

    def _build_explain_graph(self):
        if self._explain_graph is not None:
            return self._explain_graph
        llm = ChatGroq(
            api_key=self._api_key,
            model=self._model,
            temperature=0,
            timeout=self._timeout,
            max_retries=1,
        )

        def explain_node(state: _ExplainState) -> dict[str, str]:
            msg = llm.invoke(state["prompt"])
            return {"explanation": str(msg.content).strip()}

        graph = StateGraph(_ExplainState)
        graph.add_node("explain", explain_node)
        graph.add_edge(START, "explain")
        graph.add_edge("explain", END)
        self._explain_graph = graph.compile()
        return self._explain_graph

    def parse_preferences(
        self,
        text: str,
        base_rules: UserRules,
        trip_date: date,
    ) -> PreferencePatch:
        if not self._api_key:
            return parse_preferences_deterministic(text, base_rules, trip_date)

        output = self._build_parse_graph().invoke(
            {
                "text": text,
                "trip_date": trip_date.isoformat(),
                "currency": base_rules.max_price.currency,
                "parsed": None,
            }
        )
        schema: _PreferenceSchema | None = output.get("parsed")
        if schema is None:
            return parse_preferences_deterministic(text, base_rules, trip_date)

        latest_utc: datetime | None = None
        if schema.latest_arrival_hhmm_ist:
            parts = schema.latest_arrival_hhmm_ist.strip().split(":")
            if len(parts) == 2:
                hour, minute = int(parts[0]), int(parts[1])
                if 0 <= hour <= 23 and 0 <= minute <= 59:
                    latest_utc = datetime(
                        trip_date.year, trip_date.month, trip_date.day, hour, minute, tzinfo=IST
                    ).astimezone(UTC)

        modes = (
            frozenset(TravelMode(m) for m in schema.allowed_modes)
            if schema.allowed_modes
            else None
        )
        return PreferencePatch(
            raw_text=text,
            source="llm",
            max_price=(
                Money(schema.max_price_amount, base_rules.max_price.currency)
                if schema.max_price_amount is not None
                else None
            ),
            latest_arrival_utc=latest_utc,
            allowed_modes=modes,
            buffer_minutes=schema.buffer_minutes,
        )

    def explain_options(self, ranked: Sequence[RankedOption], rules: UserRules) -> str:
        if not ranked or not self._api_key:
            return explain_options_deterministic(ranked, rules)

        bullets = [
            f"{i}. {r.option.mode.value} {r.option.carrier} {r.option.service_code}, "
            f"dep {format_ist(r.option.departure_utc)}, "
            f"door-to-door {format_ist(r.door_to_door_arrival_utc)}, "
            f"{r.converted_price}, {r.option.transfers} transfer(s)"
            for i, r in enumerate(ranked, start=1)
        ]
        prompt = (
            "Write a short (max 4 lines) factual summary explaining why these top "
            "options are ordered first (door-to-door arrival in IST, then price, then transfers). "
            "Do not invent options or prices.\n"
            + "\n".join(bullets)
        )
        output = self._build_explain_graph().invoke({"prompt": prompt, "explanation": ""})
        return str(output.get("explanation", "")).strip() or explain_options_deterministic(
            ranked, rules
        )
