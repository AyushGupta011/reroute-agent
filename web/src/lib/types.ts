export interface OptionOut {
  option_id: string;
  provider: string;
  is_mock: boolean;
  provider_label: string;
  mode: "FLIGHT" | "BUS";
  carrier: string;
  service_code: string;
  origin: string;
  destination: string;
  departure_utc: string;
  departure_ist: string;
  arrival_utc: string;
  arrival_ist: string;
  door_to_door_arrival_utc: string;
  door_to_door_arrival_ist: string;
  price_amount: string;
  price_currency: string;
  seats_available: number;
  transfers: number;
  transfer_to_origin_minutes: number;
  transfer_from_dest_minutes: number;
}

export interface BookingOut {
  booking_id: string;
  disruption_id: string;
  state: string;
  attempt_number: number;
  payment_status: string;
  needs_review: boolean;
  selected_option_id: string | null;
  approval_expires_at_utc: string | null;
  approval_expires_at_ist: string | null;
  provider_booking_ref: string | null;
  explanation: string | null;
  status_message: string | null;
  can_retry: boolean;
  available_options: OptionOut[];
}

export interface TripOut {
  trip_id: string;
  flight_number: string;
  flight_date: string;
  origin: string;
  destination: string;
  scheduled_arrival_utc: string;
  scheduled_arrival_ist: string;
  is_demo: boolean;
  flight_provider: string;
  bus_provider: string;
  data_source_notice: string;
  rules: {
    max_price_amount: string;
    max_price_currency: string;
    latest_arrival_utc: string;
    latest_arrival_ist: string;
    allowed_modes: string[];
    buffer_minutes: number;
  };
  bookings: BookingOut[];
}

export interface DemoTripListOut {
  demo_mode: boolean;
  web_approval_allowed: boolean;
  flight_provider: string;
  bus_provider: string;
  data_source_notice: string;
  trips: TripOut[];
}

export interface TimelineEventOut {
  event_id: string;
  disruption_id: string;
  booking_id: string | null;
  event_type: string;
  from_state: string | null;
  to_state: string | null;
  actor: string;
  occurred_at_utc: string;
  occurred_at_ist: string;
  details: Record<string, unknown>;
}

export interface TimelineOut {
  trip_id: string;
  events: TimelineEventOut[];
}

export interface DemoApproveResponse {
  status: string;
  booking_id: string;
  booking_state: string;
  payment_status: string;
  provider_booking_ref: string | null;
  message: string;
}
