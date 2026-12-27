"use client";

import { useCallback, useEffect, useState } from "react";
import { describeTimelineEvent } from "@/lib/timeline";
import type {
  BookingOut,
  DemoApproveResponse,
  DemoTripListOut,
  OptionOut,
  TimelineEventOut,
  TripOut,
} from "@/lib/types";

const ACTIVE_POLL_STATES = new Set(["DETECTED", "APPROVED", "PAYMENT_HELD", "BOOKING", "UNKNOWN"]);

function formatInr(amount: string, currency: string): string {
  const num = Number(amount);
  if (Number.isNaN(num)) return `${currency} ${amount}`;
  if (currency === "INR") {
    return new Intl.NumberFormat("en-IN", {
      style: "currency",
      currency: "INR",
      maximumFractionDigits: Number.isInteger(num) ? 0 : 2,
    }).format(num);
  }
  return `${currency} ${num.toFixed(2)}`;
}

function stateBadgeClass(state: string): string {
  switch (state) {
    case "CONFIRMED":
      return "bg-emerald-50 text-emerald-700 border-emerald-200";
    case "SEARCHED":
      return "bg-sky-50 text-sky-700 border-sky-200";
    case "UNKNOWN":
    case "PAYMENT_HELD":
    case "BOOKING":
    case "APPROVED":
    case "DETECTED":
      return "bg-amber-50 text-amber-800 border-amber-200";
    case "FAILED":
    case "EXPIRED":
    case "NO_OPTIONS":
      return "bg-rose-50 text-rose-700 border-rose-200";
    default:
      return "bg-slate-100 text-slate-700 border-slate-200";
  }
}

function ModeIcon({ mode }: { mode: "FLIGHT" | "BUS" }) {
  if (mode === "BUS") {
    return (
      <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-amber-100 text-amber-800 text-base">
        🚌
      </span>
    );
  }
  return (
    <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-sky-100 text-sky-800 text-base">
      ✈️
    </span>
  );
}

function CountdownBadge({ expiresUtc }: { expiresUtc: string }) {
  const [label, setLabel] = useState("");
  useEffect(() => {
    const update = () => {
      const diffMs = new Date(expiresUtc).getTime() - Date.now();
      if (diffMs <= 0) {
        setLabel("Expired");
        return;
      }
      const totalSec = Math.floor(diffMs / 1000);
      const mins = Math.floor(totalSec / 60);
      const secs = totalSec % 60;
      setLabel(`${mins}m ${String(secs).padStart(2, "0")}s left`);
    };
    update();
    const id = window.setInterval(update, 1000);
    return () => window.clearInterval(id);
  }, [expiresUtc]);
  return (
    <span className="rounded-full border border-amber-200 bg-amber-50 px-2.5 py-0.5 text-xs font-medium text-amber-800">
      {label}
    </span>
  );
}

export default function DemoHomePage() {
  const [trips, setTrips] = useState<TripOut[]>([]);
  const [selectedTripId, setSelectedTripId] = useState<string | null>(null);
  const [timeline, setTimeline] = useState<TimelineEventOut[]>([]);
  const [dataNotice, setDataNotice] = useState(
    "MOCK / SIMULATED DATA ONLY — no real bookings or real payments are made."
  );
  const [webApprovalAllowed, setWebApprovalAllowed] = useState(true);
  const [flightProvider, setFlightProvider] = useState("fake");
  const [busProvider, setBusProvider] = useState("fake");

  const [maxPrice, setMaxPrice] = useState("8000");
  const [bufferMin, setBufferMin] = useState("30");
  const [allowBus, setAllowBus] = useState(true);
  const [busy, setBusy] = useState(false);
  const [bannerMsg, setBannerMsg] = useState<{ kind: "ok" | "err" | "info"; text: string } | null>(
    null
  );

  const selectedTrip = trips.find((t) => t.trip_id === selectedTripId) ?? trips[0] ?? null;
  const hasDisruption = Boolean(selectedTrip && selectedTrip.bookings.length > 0);
  const latestBooking: BookingOut | null =
    selectedTrip && selectedTrip.bookings.length > 0
      ? selectedTrip.bookings[selectedTrip.bookings.length - 1]
      : null;

  const loadTrips = useCallback(async () => {
    const res = await fetch("/api/demo/trips", { credentials: "include", cache: "no-store" });
    if (!res.ok) {
      if (res.status === 403) {
        setBannerMsg({ kind: "err", text: "Demo mode is disabled on the backend." });
      }
      return;
    }
    const data = (await res.json()) as DemoTripListOut;
    setTrips(data.trips);
    setDataNotice(data.data_source_notice);
    setWebApprovalAllowed(data.web_approval_allowed);
    setFlightProvider(data.flight_provider);
    setBusProvider(data.bus_provider);
    if (data.trips.length > 0) {
      setSelectedTripId((curr) => curr ?? data.trips[0].trip_id);
    }
  }, []);

  const loadTimeline = useCallback(async (tripId: string) => {
    const res = await fetch(`/api/trips/${tripId}/timeline`, {
      credentials: "include",
      cache: "no-store",
    });
    if (!res.ok) return;
    const data = await res.json();
    setTimeline(data.events ?? []);
  }, []);

  useEffect(() => {
    loadTrips().catch(() => {
      setBannerMsg({
        kind: "err",
        text: "Could not reach backend API. Start API, Postgres, Redis, and worker locally.",
      });
    });
  }, [loadTrips]);

  useEffect(() => {
    if (!selectedTrip) {
      setTimeline([]);
      return;
    }
    loadTimeline(selectedTrip.trip_id).catch(() => {});
  }, [selectedTrip?.trip_id, loadTimeline]);

  // Poll while a booking transition is in progress via the Redis worker.
  useEffect(() => {
    if (!selectedTrip || !latestBooking) return;
    if (!ACTIVE_POLL_STATES.has(latestBooking.state)) return;
    const id = window.setInterval(() => {
      loadTrips().catch(() => {});
      loadTimeline(selectedTrip.trip_id).catch(() => {});
    }, 2000);
    return () => window.clearInterval(id);
  }, [selectedTrip, latestBooking, loadTrips, loadTimeline]);

  async function handleCreateTrip(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setBannerMsg(null);
    try {
      const now = new Date();
      const latestArr = new Date(now.getTime() + 12 * 3600 * 1000);
      const schedArr = new Date(now.getTime() + 3 * 3600 * 1000);
      const modes = allowBus ? ["FLIGHT", "BUS"] : ["FLIGHT"];
      const res = await fetch("/api/trips", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          flight_number: "AI101",
          flight_date: now.toISOString().slice(0, 10),
          origin: "DEL",
          destination: "BOM",
          scheduled_arrival_utc: schedArr.toISOString(),
          user_id: "demo_visitor",
          passenger_name: "Synthetic Traveler",
          is_demo: true,
          rules: {
            max_price_amount: maxPrice,
            max_price_currency: "INR",
            latest_arrival_utc: latestArr.toISOString(),
            allowed_modes: modes,
            buffer_minutes: Number(bufferMin),
          },
        }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: "Failed to create demo trip" }));
        setBannerMsg({ kind: "err", text: String(err.detail ?? "Failed to create demo trip") });
        return;
      }
      const created = (await res.json()) as TripOut;
      setSelectedTripId(created.trip_id);
      setBannerMsg({ kind: "ok", text: `Created mock demo trip ${created.flight_number}.` });
      await loadTrips();
      await loadTimeline(created.trip_id);
    } finally {
      setBusy(false);
    }
  }

  async function handleCancelFlight(trip: TripOut) {
    setBusy(true);
    setBannerMsg(null);
    try {
      const res = await fetch(`/api/demo/trips/${trip.trip_id}/cancel`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: "Demo simulated weather cancellation" }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setBannerMsg({ kind: "err", text: String(data.detail ?? "Cancellation failed") });
        return;
      }
      setBannerMsg({
        kind: "info",
        text:
          data.status === "created"
            ? "Cancellation queued via transactional outbox. Waiting for worker search..."
            : `Cancellation already recorded (${data.status}).`,
      });
      await loadTrips();
      await loadTimeline(trip.trip_id);
    } finally {
      setBusy(false);
    }
  }

  async function handleApproveOption(trip: TripOut, booking: BookingOut, opt: OptionOut) {
    setBusy(true);
    setBannerMsg(null);
    try {
      const res = await fetch(
        `/api/demo/trips/${trip.trip_id}/bookings/${booking.booking_id}/approve`,
        {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ option_id: opt.option_id }),
        }
      );
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setBannerMsg({ kind: "err", text: String(data.detail ?? "Approval rejected") });
        return;
      }
      const typed = data as DemoApproveResponse;
      setBannerMsg({
        kind: typed.booking_state === "CONFIRMED" ? "ok" : "info",
        text: typed.provider_booking_ref
          ? `${typed.message} Ref: ${typed.provider_booking_ref} (MOCK)`
          : typed.message,
      });
      await loadTrips();
      await loadTimeline(trip.trip_id);
    } finally {
      setBusy(false);
    }
  }

  async function handleRetry(trip: TripOut, booking: BookingOut) {
    setBusy(true);
    setBannerMsg(null);
    try {
      const res = await fetch(
        `/api/demo/trips/${trip.trip_id}/disruptions/${booking.disruption_id}/retry`,
        { method: "POST", credentials: "include" }
      );
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setBannerMsg({ kind: "err", text: String(data.detail ?? "Retry blocked") });
        return;
      }
      setBannerMsg({
        kind: "info",
        text: "New recovery attempt queued. Waiting for fresh mock options...",
      });
      await loadTrips();
      await loadTimeline(trip.trip_id);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="min-h-screen">
      {/* Persistent Mock Data Banner */}
      <div className="border-b border-amber-300 bg-amber-100 px-4 py-2.5 text-center text-sm font-medium text-amber-950">
        🧪 MOCK DEMO MODE — {dataNotice} Sessions are isolated to your browser cookie; no real
        personal data is stored.
      </div>

      <main className="mx-auto max-w-6xl px-4 py-8">
        <header className="mb-6 flex flex-wrap items-center justify-between gap-4">
          <div>
            <h1 className="text-2xl font-bold tracking-tight text-slate-900">
              Travel Disruption Recovery Agent
            </h1>
            <p className="mt-1 text-sm text-slate-600">
              Simulated flight cancellation recovery with approval gates, IST times, and an
              append-only audit timeline.
            </p>
          </div>
          <div className="flex items-center gap-2 text-xs">
            <span className="rounded-full border border-slate-300 bg-white px-3 py-1 font-medium text-slate-700">
              Flights: <strong className="text-slate-900">{flightProvider}</strong>
            </span>
            <span className="rounded-full border border-slate-300 bg-white px-3 py-1 font-medium text-slate-700">
              Buses: <strong className="text-slate-900">{busProvider}</strong>
            </span>
          </div>
        </header>

        {bannerMsg && (
          <div
            className={`mb-5 rounded-xl border px-4 py-3 text-sm ${
              bannerMsg.kind === "ok"
                ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                : bannerMsg.kind === "err"
                  ? "border-rose-200 bg-rose-50 text-rose-800"
                  : "border-sky-200 bg-sky-50 text-sky-900"
            }`}
          >
            {bannerMsg.text}
          </div>
        )}

        <div className="grid gap-6 lg:grid-cols-12">
          {/* Left Column: Trip Control + Replacement Options */}
          <div className="space-y-6 lg:col-span-7">
            <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
              <div className="mb-4 flex items-center justify-between">
                <h2 className="text-base font-semibold text-slate-900">
                  1. Create Synthetic Demo Trip
                </h2>
                <span className="rounded bg-amber-100 px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-amber-800">
                  Mock Data
                </span>
              </div>
              <form onSubmit={handleCreateTrip} className="grid gap-3 sm:grid-cols-4">
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-600">
                    Max Price (INR)
                  </label>
                  <input
                    type="number"
                    min={1000}
                    max={50000}
                    value={maxPrice}
                    onChange={(e) => setMaxPrice(e.target.value)}
                    className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-sky-500 focus:outline-none"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-600">
                    Buffer (min)
                  </label>
                  <input
                    type="number"
                    min={0}
                    max={180}
                    value={bufferMin}
                    onChange={(e) => setBufferMin(e.target.value)}
                    className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-sky-500 focus:outline-none"
                  />
                </div>
                <div className="flex items-end pb-2">
                  <label className="flex cursor-pointer items-center gap-2 text-sm text-slate-700">
                    <input
                      type="checkbox"
                      checked={allowBus}
                      onChange={(e) => setAllowBus(e.target.checked)}
                      className="h-4 w-4 rounded border-slate-300 text-sky-600"
                    />
                    Allow buses
                  </label>
                </div>
                <div className="flex items-end">
                  <button
                    type="submit"
                    disabled={busy}
                    className="w-full rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white transition hover:bg-slate-800 disabled:opacity-50"
                  >
                    New DEL → BOM Trip
                  </button>
                </div>
              </form>
            </section>

            {selectedTrip && (
              <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
                <div className="flex flex-wrap items-start justify-between gap-4">
                  <div>
                    <div className="flex items-center gap-2">
                      <h2 className="text-lg font-semibold text-slate-900">
                        Flight {selectedTrip.flight_number} · {selectedTrip.origin} →{" "}
                        {selectedTrip.destination}
                      </h2>
                      <span className="rounded bg-amber-100 px-2 py-0.5 text-[11px] font-semibold uppercase text-amber-800">
                        Mock
                      </span>
                    </div>
                    <p className="mt-1 text-sm text-slate-600">
                      Scheduled arrival: <strong>{selectedTrip.scheduled_arrival_ist}</strong> ·
                      Budget:{" "}
                      <strong>
                        {formatInr(
                          selectedTrip.rules.max_price_amount,
                          selectedTrip.rules.max_price_currency
                        )}
                      </strong>{" "}
                      · Buffer: <strong>{selectedTrip.rules.buffer_minutes} min</strong>
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    {hasDisruption ? (
                      <button
                        type="button"
                        disabled
                        className="cursor-not-allowed rounded-lg border border-slate-200 bg-slate-100 px-4 py-2 text-sm font-semibold text-slate-500"
                      >
                        Flight cancelled
                      </button>
                    ) : (
                      <button
                        type="button"
                        onClick={() => handleCancelFlight(selectedTrip)}
                        disabled={busy}
                        className="rounded-lg bg-rose-600 px-4 py-2 text-sm font-semibold text-white transition hover:bg-rose-700 disabled:opacity-50"
                      >
                        Cancel my flight
                      </button>
                    )}
                  </div>
                </div>

                {latestBooking && (
                  <div className="mt-5 border-t border-slate-100 pt-5">
                    <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className={`rounded-full border px-3 py-0.5 text-xs font-semibold ${stateBadgeClass(
                            latestBooking.state
                          )}`}
                        >
                          {latestBooking.state}
                        </span>
                        <span className="text-xs text-slate-500">
                          Attempt #{latestBooking.attempt_number} · Simulated payment:{" "}
                          <strong className="text-slate-700">
                            {latestBooking.payment_status}
                          </strong>
                        </span>
                        {latestBooking.needs_review && (
                          <span className="rounded-full border border-rose-200 bg-rose-50 px-2.5 py-0.5 text-xs font-semibold text-rose-700">
                            Manual review needed
                          </span>
                        )}
                      </div>
                      {latestBooking.state === "SEARCHED" &&
                        latestBooking.approval_expires_at_utc && (
                          <CountdownBadge expiresUtc={latestBooking.approval_expires_at_utc} />
                        )}
                    </div>

                    {latestBooking.status_message && (
                      <p className="mb-3 rounded-lg bg-slate-50 px-3 py-2 text-sm text-slate-700">
                        {latestBooking.status_message}
                        {latestBooking.provider_booking_ref && (
                          <span className="ml-2 font-mono text-xs font-semibold text-emerald-700">
                            Ref: {latestBooking.provider_booking_ref}
                          </span>
                        )}
                      </p>
                    )}

                    {latestBooking.can_retry && webApprovalAllowed && (
                      <button
                        type="button"
                        onClick={() => handleRetry(selectedTrip, latestBooking)}
                        disabled={busy}
                        className="mb-4 rounded-lg border border-sky-300 bg-sky-50 px-4 py-2 text-sm font-medium text-sky-800 hover:bg-sky-100 disabled:opacity-50"
                      >
                        Start new recovery attempt
                      </button>
                    )}

                    {latestBooking.state === "DETECTED" && (
                      <p className="text-sm text-slate-600">
                        Searching mock flights and buses via Redis worker...
                      </p>
                    )}

                    {latestBooking.state === "SEARCHED" && (
                      <div className="space-y-3">
                        {latestBooking.available_options.map((opt, idx) => (
                          <div
                            key={opt.option_id}
                            className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-slate-200 bg-slate-50/70 p-4"
                          >
                            <div className="flex items-start gap-3">
                              <ModeIcon mode={opt.mode} />
                              <div>
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="font-semibold text-slate-900">
                                    {idx + 1}. {opt.carrier} {opt.service_code}
                                  </span>
                                  {opt.is_mock && (
                                    <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-bold uppercase text-amber-800">
                                      MOCK
                                    </span>
                                  )}
                                </div>
                                <p className="mt-1 text-xs text-slate-600">
                                  {opt.departure_ist} departure ·{" "}
                                  <strong>{opt.door_to_door_arrival_ist}</strong> at destination
                                </p>
                                <p className="mt-0.5 text-xs text-slate-500">
                                  {opt.transfers === 0
                                    ? "Direct"
                                    : `${opt.transfers} transfer(s)`}{" "}
                                  · {opt.seats_available} seat(s) left
                                </p>
                              </div>
                            </div>
                            <div className="flex items-center gap-3">
                              <span className="text-base font-bold text-slate-900">
                                {formatInr(opt.price_amount, opt.price_currency)}
                              </span>
                              <button
                                type="button"
                                disabled={busy || !webApprovalAllowed}
                                onClick={() =>
                                  handleApproveOption(selectedTrip, latestBooking, opt)
                                }
                                className="rounded-lg bg-sky-600 px-4 py-2 text-sm font-semibold text-white transition hover:bg-sky-700 disabled:opacity-50"
                              >
                                Approve (Mock)
                              </button>
                            </div>
                          </div>
                        ))}
                        {!webApprovalAllowed && (
                          <p className="text-xs text-rose-700">
                            Web approval is disabled when a non-mock provider is configured.
                          </p>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </section>
            )}

            {trips.length > 1 && (
              <section className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
                <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500">
                  Your Session Trips
                </h3>
                <div className="flex flex-wrap gap-2">
                  {trips.map((t) => (
                    <button
                      key={t.trip_id}
                      type="button"
                      onClick={() => setSelectedTripId(t.trip_id)}
                      className={`rounded-lg border px-3 py-1.5 text-xs font-medium ${
                        selectedTrip?.trip_id === t.trip_id
                          ? "border-sky-500 bg-sky-50 text-sky-900"
                          : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                      }`}
                    >
                      {t.flight_number} ({t.origin}→{t.destination}) ·{" "}
                      {t.bookings[t.bookings.length - 1]?.state ?? "ON TIME"}
                    </button>
                  ))}
                </div>
              </section>
            )}
          </div>

          {/* Right Column: Audit Timeline */}
          <aside className="lg:col-span-5">
            <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
              <div className="mb-4 flex items-center justify-between">
                <h2 className="text-base font-semibold text-slate-900">Audit Timeline</h2>
                {selectedTrip && (
                  <button
                    type="button"
                    onClick={() => {
                      loadTrips().catch(() => {});
                      loadTimeline(selectedTrip.trip_id).catch(() => {});
                    }}
                    className="rounded-lg border border-slate-200 px-2.5 py-1 text-xs font-medium text-slate-600 hover:bg-slate-50"
                  >
                    Refresh
                  </button>
                )}
              </div>

              {timeline.length === 0 ? (
                <p className="rounded-xl border border-dashed border-slate-200 bg-slate-50 p-6 text-center text-sm text-slate-500">
                  Create a trip and click <strong>Cancel my flight</strong> to watch every step
                  appear here in IST.
                </p>
              ) : (
                <ol className="relative space-y-4 border-l border-slate-200 pl-5">
                  {timeline.map((ev) => (
                    <li key={ev.event_id} className="relative">
                      <span className="absolute -left-[25px] top-1.5 h-2.5 w-2.5 rounded-full border-2 border-white bg-sky-500" />
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <p className="text-sm font-medium text-slate-900">
                          {describeTimelineEvent(ev)}
                        </p>
                        <span className="shrink-0 text-[11px] text-slate-500">
                          {ev.occurred_at_ist}
                        </span>
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px]">
                        {ev.from_state && (
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 text-slate-600">
                            {ev.from_state}
                          </span>
                        )}
                        {ev.from_state && ev.to_state && <span className="text-slate-400">→</span>}
                        {ev.to_state && (
                          <span
                            className={`rounded border px-1.5 py-0.5 font-medium ${stateBadgeClass(
                              ev.to_state
                            )}`}
                          >
                            {ev.to_state}
                          </span>
                        )}
                      </div>
                      {Object.keys(ev.details).length > 0 && (
                        <details className="mt-1.5">
                          <summary className="cursor-pointer select-none text-[11px] font-medium text-slate-500 hover:text-slate-700">
                            Details
                          </summary>
                          <pre className="mt-1 overflow-x-auto rounded-lg bg-slate-50 p-2 text-[11px] text-slate-600">
                            {JSON.stringify(ev.details, null, 2)}
                          </pre>
                        </details>
                      )}
                    </li>
                  ))}
                </ol>
              )}
            </section>
          </aside>
        </div>
      </main>
    </div>
  );
}
