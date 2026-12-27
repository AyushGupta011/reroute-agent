import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { describeTimelineEvent } from "../src/lib/timeline.ts";

function ev(event_type: string, details: Record<string, unknown> = {}) {
  return {
    event_id: "aud_1",
    disruption_id: "dis_1",
    booking_id: "bkg_1",
    event_type,
    from_state: null,
    to_state: null,
    actor: "system",
    occurred_at_utc: "2026-12-27T11:30:00+00:00",
    occurred_at_ist: "2026-12-27 17:00 IST",
    details,
  };
}

describe("describeTimelineEvent", () => {
  it("renders plain English sentences for core recovery lifecycle events", () => {
    assert.equal(
      describeTimelineEvent(
        ev("DISRUPTION_DETECTED", {
          flight_number: "AI101",
          flight_date: "2026-12-27",
          reason: "Weather",
        })
      ),
      "Cancellation detected for AI101 on 2026-12-27 (Weather)."
    );
    assert.equal(
      describeTimelineEvent(ev("OPTIONS_SEARCHED", { option_ids: ["f1", "f2"] })),
      "Found 2 replacement options ready for your approval."
    );
    assert.equal(
      describeTimelineEvent(
        ev("OPTION_APPROVED", {
          option_id: "f1",
          quoted_price: "INR 5400.00",
          channel: "DEMO_WEB",
        })
      ),
      "Approved f1 at INR 5400.00 via DEMO_WEB."
    );
    assert.equal(
      describeTimelineEvent(
        ev("BOOKING_CONFIRMED", {
          provider_booking_ref: "FLT-1234",
          payment_status: "CAPTURED",
        })
      ),
      "Booking confirmed (Ref: FLT-1234). Simulated payment: CAPTURED."
    );
    assert.match(
      describeTimelineEvent(ev("BOOKING_UNKNOWN")),
      /Checking your booking, please don't book again/
    );
    assert.equal(
      describeTimelineEvent(ev("BOOKING_FAILED", { payment_status: "RELEASED" })),
      "Booking failed. Simulated payment status: RELEASED."
    );
    assert.equal(
      describeTimelineEvent(
        ev("REPROMPT_PRICE_CHANGED", {
          old_price: "INR 5000.00",
          new_price: "INR 5600.00",
        })
      ),
      "Price rose from INR 5000.00 to INR 5600.00. Please review and approve again."
    );
    assert.equal(
      describeTimelineEvent(ev("RETRY_BOOKING_REQUESTED", { attempt_number: 2 })),
      "Started recovery attempt #2 at user request."
    );
    assert.equal(
      describeTimelineEvent(ev("CUSTOM_FUTURE_EVENT")),
      "Custom future event."
    );
  });
});
