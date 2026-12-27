import type { TimelineEventOut } from "./types";

function strVal(details: Record<string, unknown>, key: string): string | null {
  const val = details[key];
  if (typeof val === "string" && val.trim()) return val;
  if (typeof val === "number") return String(val);
  return null;
}

export function describeTimelineEvent(ev: TimelineEventOut): string {
  const d = ev.details ?? {};
  switch (ev.event_type) {
    case "DISRUPTION_DETECTED": {
      const flight = strVal(d, "flight_number") ?? "your flight";
      const date = strVal(d, "flight_date");
      const reason = strVal(d, "reason");
      const when = date ? ` on ${date}` : "";
      const why = reason ? ` (${reason})` : "";
      return `Cancellation detected for ${flight}${when}${why}.`;
    }
    case "OPTIONS_SEARCHED": {
      const ids = Array.isArray(d.option_ids) ? d.option_ids.length : 0;
      const countText = ids === 1 ? "1 replacement option" : `${ids} replacement options`;
      return ids > 0
        ? `Found ${countText} ready for your approval.`
        : "Replacement options found and ready for your approval.";
    }
    case "NO_OPTIONS_FOUND":
      return "No replacement options matched your rules. Nothing was booked.";
    case "OPTION_APPROVED": {
      const opt = strVal(d, "option_id") ?? "selected option";
      const price = strVal(d, "quoted_price");
      const channel = strVal(d, "channel") ?? "web";
      return `Approved ${opt}${price ? ` at ${price}` : ""} via ${channel}.`;
    }
    case "PAYMENT_HOLD_INITIATED": {
      const amt = strVal(d, "amount");
      return `Starting simulated payment hold${amt ? ` for ${amt}` : ""}.`;
    }
    case "PAYMENT_HELD": {
      const amt = strVal(d, "amount");
      return `Simulated payment hold placed${amt ? ` (${amt})` : ""}.`;
    }
    case "PAYMENT_HOLD_FAILED":
      return "Simulated payment hold was declined. Nothing was booked.";
    case "PAYMENT_HOLD_AMBIGUOUS":
      return "Checking simulated payment hold status; please don't book again.";
    case "BOOKING_STARTED": {
      const provider = strVal(d, "provider") ?? "mock provider";
      return `Sending booking request to ${provider} (mock).`;
    }
    case "PAYMENT_CAPTURE_INITIATED":
      return "Finalizing simulated payment capture.";
    case "BOOKING_CONFIRMED": {
      const ref = strVal(d, "provider_booking_ref");
      const pay = strVal(d, "payment_status") ?? "CAPTURED";
      return `Booking confirmed${ref ? ` (Ref: ${ref})` : ""}. Simulated payment: ${pay}.`;
    }
    case "PAYMENT_RELEASE_INITIATED":
      return "Releasing simulated payment hold.";
    case "BOOKING_FAILED": {
      const pay = strVal(d, "payment_status") ?? "RELEASED";
      return `Booking failed. Simulated payment status: ${pay}.`;
    }
    case "BOOKING_UNKNOWN":
      return "Checking your booking, please don't book again. Simulated payment remains held.";
    case "STALE_BOOKING_MARKED_UNKNOWN":
      return "Booking stalled past timeout; checking status while keeping simulated payment held.";
    case "STALE_APPROVED_RECOVERED_TO_PAYMENT_HELD":
      return "Recovered an in-flight simulated payment hold after interruption.";
    case "STALE_APPROVED_FAILED":
      return "Interrupted approval cleared before any simulated payment was held.";
    case "STALE_PAYMENT_HELD_RELEASED":
      return "Released an unused simulated payment hold after interruption.";
    case "UNKNOWN_STATUS_CHECK_UNRESOLVED": {
      const attempts = strVal(d, "attempts");
      const max = strVal(d, "max_status_checks");
      const count = attempts && max ? ` (${attempts}/${max})` : "";
      return `Status check unresolved${count}; simulated payment remains held.`;
    }
    case "UNKNOWN_RECONCILED_CONFIRMED": {
      const ref = strVal(d, "provider_booking_ref");
      return `Reconciliation confirmed booking${ref ? ` (Ref: ${ref})` : ""}.`;
    }
    case "UNKNOWN_RECONCILED_FAILED":
      return "Reconciliation proved no booking exists. Simulated payment hold released.";
    case "MANUAL_REVIEW_FLAGGED":
    case "PAYMENT_SETTLEMENT_MANUAL_REVIEW_FLAGGED":
      return "Flagged for manual review. Simulated payment remains held; no automatic rebooking.";
    case "REPROMPT_PRICE_CHANGED": {
      const oldP = strVal(d, "old_price");
      const newP = strVal(d, "new_price");
      return oldP && newP
        ? `Price rose from ${oldP} to ${newP}. Please review and approve again.`
        : "Price changed during re-check. Please review and approve again.";
    }
    case "REPROMPT_OPTION_UNAVAILABLE":
      return "Selected option is no longer available. Please pick from updated options.";
    case "APPROVAL_EXPIRED":
      return "Approval window expired. Nothing was booked and no payment was held.";
    case "RETRY_BOOKING_REQUESTED": {
      const num = strVal(d, "attempt_number");
      return num
        ? `Started recovery attempt #${num} at user request.`
        : "Started a new recovery attempt at user request.";
    }
    case "PAYMENT_CAPTURE_RETRIED_OK":
      return "Pending simulated payment capture completed on retry.";
    case "PAYMENT_RELEASE_RETRIED_OK":
      return "Pending simulated payment release completed on retry.";
    case "PAYMENT_REFUND_RETRIED_OK":
      return "Pending simulated payment refund completed on retry.";
    default:
      return ev.event_type
        .toLowerCase()
        .replaceAll("_", " ")
        .replace(/^\w/, (c) => c.toUpperCase()) + ".";
  }
}
