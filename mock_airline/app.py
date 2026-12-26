"""Mock Airline HTTP service supporting search, price check, book, and lookup-by-reference.

MOCK ONLY: Never makes real airline calls or real bookings.
Fault injection via /admin/faults supports testing timeout, late_success, rejection,
price_change, sold_out, still_unknown, not_found_definitive, and slow_success.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, status
from pydantic import BaseModel, Field

MOCK_NOTICE = "MOCK AIRLINE SERVICE — NOT A REAL BOOKING"

FaultMode = Literal[
    "normal",
    "timeout",
    "late_success",
    "rejection",
    "price_change",
    "sold_out",
    "still_unknown",
    "not_found_definitive",
    "slow_success",
]


class SearchOffersRequest(BaseModel):
    origin: str = Field(min_length=3, max_length=16)
    destination: str = Field(min_length=3, max_length=16)
    departure_date: str | None = None


class CreateOrderRequest(BaseModel):
    offer_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=160)
    passenger_name: str = Field(default="Demo Traveler", max_length=128)
    trip_id: str = Field(default="", max_length=64)


class FaultConfig(BaseModel):
    offer_id: str | None = None  # None applies as default for all offers
    mode: FaultMode = "normal"
    new_price_amount: Decimal | None = Field(default=None, gt=0)
    delay_seconds: float = Field(default=0.0, ge=0.0, le=300.0)
    detail: str | None = None


def _default_offers(base_utc: datetime | None = None) -> dict[str, dict]:
    now = base_utc or datetime.now(UTC)
    return {
        "ma_6e_301": {
            "offer_id": "ma_6e_301",
            "provider": "mock_airline",
            "carrier": "MockGo (MOCK)",
            "service_code": "MG-301",
            "origin": "DEL",
            "destination": "BOM",
            "departure_utc": (now + timedelta(hours=2)).isoformat(),
            "arrival_utc": (now + timedelta(hours=4, minutes=5)).isoformat(),
            "price_amount": "5200.00",
            "price_currency": "INR",
            "seats_available": 4,
            "transfers": 0,
            "transfer_to_origin_minutes": 30,
            "transfer_from_dest_minutes": 20,
            "is_mock": True,
        },
        "ma_ai_804": {
            "offer_id": "ma_ai_804",
            "provider": "mock_airline",
            "carrier": "MockAir (MOCK)",
            "service_code": "MA-804",
            "origin": "DEL",
            "destination": "BOM",
            "departure_utc": (now + timedelta(hours=3)).isoformat(),
            "arrival_utc": (now + timedelta(hours=5, minutes=10)).isoformat(),
            "price_amount": "5800.00",
            "price_currency": "INR",
            "seats_available": 3,
            "transfers": 0,
            "transfer_to_origin_minutes": 30,
            "transfer_from_dest_minutes": 20,
            "is_mock": True,
        },
        "ma_uk_912": {
            "offer_id": "ma_uk_912",
            "provider": "mock_airline",
            "carrier": "MockVist (MOCK)",
            "service_code": "MV-912",
            "origin": "DEL",
            "destination": "BOM",
            "departure_utc": (now + timedelta(hours=4)).isoformat(),
            "arrival_utc": (now + timedelta(hours=6, minutes=30)).isoformat(),
            "price_amount": "4900.00",
            "price_currency": "INR",
            "seats_available": 2,
            "transfers": 1,
            "transfer_to_origin_minutes": 30,
            "transfer_from_dest_minutes": 20,
            "is_mock": True,
        },
    }


def create_mock_airline_app(*, admin_enabled: bool | None = None) -> FastAPI:
    allow_admin = (
        admin_enabled
        if admin_enabled is not None
        else os.environ.get("MOCK_AIRLINE_ADMIN_ENABLED", "false").lower() == "true"
    )
    app = FastAPI(title="Mock Airline HTTP Service (MOCK)", version="1.0.0")
    lock = threading.RLock()
    state: dict = {
        "offers": _default_offers(),
        "orders": {},  # idempotency_key -> {status, pnr, offer_id, detail}
        "faults": {},  # offer_id | "__default__" -> FaultConfig
        "book_calls": 0,
    }

    def _get_fault(offer_id: str) -> FaultConfig:
        return state["faults"].get(offer_id) or state["faults"].get("__default__") or FaultConfig()

    @app.get("/health")
    def health() -> dict[str, object]:
        return {"status": "ok", "service": "mock_airline", "is_mock": True, "notice": MOCK_NOTICE}

    @app.post("/v1/offers/search")
    def search_offers(payload: SearchOffersRequest) -> dict[str, object]:
        origin = payload.origin.strip().upper()
        dest = payload.destination.strip().upper()
        with lock:
            results = []
            for offer in state["offers"].values():
                if offer["origin"] != origin or offer["destination"] != dest:
                    continue
                item = dict(offer)
                fault = _get_fault(item["offer_id"])
                if fault.mode == "sold_out":
                    item["seats_available"] = 0
                elif fault.mode == "price_change" and fault.new_price_amount is not None:
                    item["price_amount"] = f"{fault.new_price_amount:.2f}"
                results.append(item)
        return {"is_mock": True, "notice": MOCK_NOTICE, "offers": results}

    @app.get("/v1/offers/{offer_id}")
    def check_offer(offer_id: str) -> dict[str, object]:
        with lock:
            base = state["offers"].get(offer_id)
            if base is None:
                return {
                    "is_mock": True,
                    "notice": MOCK_NOTICE,
                    "available": False,
                    "reason": "Offer not found",
                }
            item = dict(base)
            fault = _get_fault(offer_id)
            if fault.mode == "sold_out":
                item["seats_available"] = 0
                return {
                    "is_mock": True,
                    "notice": MOCK_NOTICE,
                    "available": False,
                    "reason": fault.detail or "Mock offer sold out",
                    "offer": item,
                }
            if fault.mode == "price_change" and fault.new_price_amount is not None:
                item["price_amount"] = f"{fault.new_price_amount:.2f}"
            return {"is_mock": True, "notice": MOCK_NOTICE, "available": True, "offer": item}

    @app.post("/v1/orders", status_code=status.HTTP_201_CREATED)
    def create_order(payload: CreateOrderRequest) -> dict[str, object]:
        with lock:
            state["book_calls"] += 1
            existing = state["orders"].get(payload.idempotency_key)
            if existing is not None and existing["status"] == "confirmed":
                return {
                    "is_mock": True,
                    "notice": MOCK_NOTICE,
                    "status": "confirmed",
                    "idempotency_key": payload.idempotency_key,
                    "pnr": existing["pnr"],
                    "deduplicated": True,
                }

            offer = state["offers"].get(payload.offer_id)
            if offer is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={"status": "rejected", "error": "Offer not found", "is_mock": True},
                )

            fault = _get_fault(payload.offer_id)
            delay = fault.delay_seconds

            if fault.mode == "rejection":
                state["orders"][payload.idempotency_key] = {
                    "status": "failed",
                    "pnr": None,
                    "offer_id": payload.offer_id,
                    "detail": fault.detail or "Mock airline rejected order",
                }
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "status": "rejected",
                        "error": fault.detail or "Mock airline rejected order",
                        "is_mock": True,
                    },
                )

            if fault.mode == "late_success":
                pnr = f"MOCK-{uuid4().hex[:8].upper()}"
                state["orders"][payload.idempotency_key] = {
                    "status": "confirmed",
                    "pnr": pnr,
                    "offer_id": payload.offer_id,
                    "detail": "Confirmed upstream after client timeout",
                }
            elif fault.mode == "still_unknown":
                state["orders"][payload.idempotency_key] = {
                    "status": "pending",
                    "pnr": None,
                    "offer_id": payload.offer_id,
                    "detail": fault.detail or "Mock airline supplier confirmation pending",
                }
            elif fault.mode == "not_found_definitive":
                state["orders"][payload.idempotency_key] = {
                    "status": "not_found_definitive",
                    "pnr": None,
                    "offer_id": payload.offer_id,
                    "detail": fault.detail or "Confirmed no order created for reference",
                }
            elif fault.mode in {"normal", "price_change", "slow_success"}:
                pnr = f"MOCK-{uuid4().hex[:8].upper()}"
                if fault.mode == "normal":
                    state["orders"][payload.idempotency_key] = {
                        "status": "confirmed",
                        "pnr": pnr,
                        "offer_id": payload.offer_id,
                        "detail": "Confirmed immediately (mock)",
                    }
                    return {
                        "is_mock": True,
                        "notice": MOCK_NOTICE,
                        "status": "confirmed",
                        "idempotency_key": payload.idempotency_key,
                        "pnr": pnr,
                    }
                if fault.mode == "price_change":
                    state["orders"][payload.idempotency_key] = {
                        "status": "confirmed",
                        "pnr": pnr,
                        "offer_id": payload.offer_id,
                        "detail": "Confirmed at updated mock price",
                    }
                    return {
                        "is_mock": True,
                        "notice": MOCK_NOTICE,
                        "status": "confirmed",
                        "idempotency_key": payload.idempotency_key,
                        "pnr": pnr,
                    }
                # slow_success waits below without holding lock, then returns 201
            elif fault.mode == "sold_out":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"status": "rejected", "error": "Mock offer sold out", "is_mock": True},
                )

        if delay > 0:
            time.sleep(delay)

        if fault.mode == "slow_success":
            pnr = f"MOCK-{uuid4().hex[:8].upper()}"
            with lock:
                state["orders"][payload.idempotency_key] = {
                    "status": "confirmed",
                    "pnr": pnr,
                    "offer_id": payload.offer_id,
                    "detail": "Confirmed after slow response (mock)",
                }
            return {
                "is_mock": True,
                "notice": MOCK_NOTICE,
                "status": "confirmed",
                "idempotency_key": payload.idempotency_key,
                "pnr": pnr,
            }

        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail={
                "status": "unknown",
                "error": fault.detail or f"Mock airline simulated {fault.mode}",
                "is_mock": True,
            },
        )

    @app.get("/v1/orders/lookup")
    def lookup_order(idempotency_key: str = Query(min_length=1, max_length=160)) -> dict:
        with lock:
            order = state["orders"].get(idempotency_key)
            if order is None:
                return {
                    "is_mock": True,
                    "notice": MOCK_NOTICE,
                    "idempotency_key": idempotency_key,
                    "status": "pending",
                    "detail": "No confirmed order visible yet",
                }
            return {
                "is_mock": True,
                "notice": MOCK_NOTICE,
                "idempotency_key": idempotency_key,
                "status": order["status"],
                "pnr": order["pnr"],
                "detail": order["detail"],
            }

    @app.post("/admin/faults")
    def set_fault(cfg: FaultConfig) -> dict[str, object]:
        if not allow_admin:
            raise HTTPException(status_code=403, detail="Admin fault injection disabled")
        key = cfg.offer_id or "__default__"
        with lock:
            state["faults"][key] = cfg
        return {"ok": True, "key": key, "fault": cfg.model_dump(mode="json"), "is_mock": True}

    @app.post("/admin/reset")
    def reset_state() -> dict[str, object]:
        if not allow_admin:
            raise HTTPException(status_code=403, detail="Admin fault injection disabled")
        with lock:
            state["offers"] = _default_offers()
            state["orders"] = {}
            state["faults"] = {}
            state["book_calls"] = 0
        return {"ok": True, "is_mock": True}

    @app.get("/admin/stats")
    def stats() -> dict[str, object]:
        if not allow_admin:
            raise HTTPException(status_code=403, detail="Admin fault injection disabled")
        with lock:
            return {
                "is_mock": True,
                "book_calls": state["book_calls"],
                "orders_count": len(state["orders"]),
            }

    return app


app = create_mock_airline_app()
