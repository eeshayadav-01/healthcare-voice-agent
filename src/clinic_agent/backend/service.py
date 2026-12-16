"""Clinic business operations: the single place that reads and writes the DB.

Invariants enforced here (independent of the conversational layer):
  * a slot can hold at most one booked appointment (transaction + unique index);
  * a patient can only read or modify their own appointments;
  * reschedule is atomic: the original survives if the new booking fails;
  * mutations are idempotent per Idempotency-Key: a retried request returns
    the stored original result instead of executing twice.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher

from clinic_agent.backend.db import transaction
from clinic_agent.backend.models import ClinicError, ErrorCode, PartOfDay, VisitType
from clinic_agent.clock import CLINIC_TZ, Clock, from_iso, local_to_utc, spoken_datetime, to_iso_utc

MAX_SEARCH_DAYS = 31
PROVIDER_SIMILARITY = 0.75  # last names at least this similar are "confusable"
PROVIDER_FUZZY_MIN = 0.6
NAME_NEAR_MATCH = 0.75  # patient-name similarity that triggers a spell-it-out request

_TITLES = {"dr", "doctor", "mr", "mrs", "ms", "miss"}


def normalize_name(value: str) -> str:
    """Lowercase, drop punctuation and titles: "Dr. Priya Patel" -> "priya patel"."""
    tokens = re.sub(r"[^a-z\s]", " ", value.lower().replace("'", "")).split()
    return " ".join(t for t in tokens if t not in _TITLES)


def _full_name(row) -> str:
    return normalize_name(f"{row['first_name']} {row['last_name']}")


def _similar(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


class ClinicService:
    def __init__(self, conn: sqlite3.Connection, clock: Clock) -> None:
        self.conn = conn
        self.clock = clock

    # ------------------------------------------------------------------ patients

    def verify_patient(self, full_name: str, dob: date) -> dict:
        """Exact (normalised) name + DOB match. No fuzzy identity matching.

        Returns distinct codes for "no such name" and "DOB mismatch" for
        logging/debugging; the conversational layer collapses both into one
        caller-facing failure so callers cannot probe who is a patient.
        If several records share the name and DOB (duplicates that bypassed
        registration), refuse rather than pick one.
        """
        wanted = normalize_name(full_name)
        everyone = list(self.conn.execute("SELECT id, first_name, last_name, dob FROM patients"))
        rows = [r for r in everyone if _full_name(r) == wanted]
        match = [r for r in rows if r["dob"] == dob.isoformat()]
        if len(match) > 1:
            raise ClinicError(ErrorCode.AMBIGUOUS_IDENTITY, "Several patient records match this name and date of birth.")
        if match:
            return {"patient_id": match[0]["id"], "first_name": match[0]["first_name"]}
        # Never verify on a fuzzy match. But if a similar-sounding name has
        # this exact DOB, the name was probably mis-transcribed ("Catherine
        # Lee" vs "Katherine Lee"): flag it so the agent asks for a spelling.
        near = any(
            r["dob"] == dob.isoformat() and _similar(_full_name(r), wanted) >= NAME_NEAR_MATCH
            for r in everyone
        )
        details = {"near_match": True} if near else None
        if not rows:
            raise ClinicError(ErrorCode.PATIENT_NOT_FOUND, "No patient with that name.", details=details)
        raise ClinicError(ErrorCode.IDENTITY_VERIFICATION_FAILED, "Name and date of birth do not match.", details=details)

    def register_patient(self, first_name: str, last_name: str, dob: date, phone: str) -> dict:
        # Same name rule as verification: a new record must never be one that
        # would verify as an existing patient ("Mary-Ann Smith" = "Mary Ann Smith").
        wanted = normalize_name(f"{first_name} {last_name}")
        with transaction(self.conn):
            same_dob = self.conn.execute(
                "SELECT first_name, last_name FROM patients WHERE dob = ?", (dob.isoformat(),)
            ).fetchall()
            if any(_full_name(r) == wanted for r in same_dob):
                raise ClinicError(ErrorCode.PATIENT_ALREADY_EXISTS, "A patient with this name and date of birth exists.")
            cur = self.conn.execute(
                "INSERT INTO patients (first_name, last_name, dob, phone, created_at) VALUES (?,?,?,?,?)",
                (first_name, last_name, dob.isoformat(), phone, self._now_iso()),
            )
        return {"patient_id": cur.lastrowid, "first_name": first_name}

    # ----------------------------------------------------------------- providers

    def list_providers(self) -> list[dict]:
        return [self._provider_dict(r) for r in self.conn.execute("SELECT * FROM providers ORDER BY id")]

    def resolve_provider(self, query: str) -> dict:
        """Map a spoken provider reference to a provider, refusing to guess.

        resolved  - exactly one provider, and the reference can't plausibly
                    mean a confusable colleague ("Priya Patel", "Okafor").
        ambiguous - several candidates, a bare last name that has a
                    confusable colleague ("Dr. Patel" vs "Dr. Patil"), or only
                    a fuzzy match (likely mishearing) that needs confirming.
        not_found - nothing plausible.
        """
        q = normalize_name(query)
        providers = self.list_providers()
        if not q:
            return {"status": "not_found", "candidates": []}

        def keys(p: dict) -> dict[str, str]:
            first, last = p["first_name"].lower(), p["last_name"].lower()
            return {"full": f"{first} {last}", "first": first, "last": last}

        exact = [p for p in providers if q in keys(p).values()]
        if len(exact) == 1:
            p = exact[0]
            k = keys(p)
            confusable = [
                o for o in providers
                if o["provider_id"] != p["provider_id"] and _similar(keys(o)["last"], k["last"]) >= PROVIDER_SIMILARITY
            ]
            if q == k["last"] and confusable:
                return {"status": "ambiguous", "candidates": [p, *confusable]}
            return {"status": "resolved", "provider": p}
        if len(exact) > 1:
            return {"status": "ambiguous", "candidates": exact}

        scored = sorted(
            ((max(_similar(q, v) for v in keys(p).values()), p) for p in providers),
            key=lambda sp: -sp[0],
        )
        candidates = [p for score, p in scored if score >= PROVIDER_FUZZY_MIN]
        if not candidates:
            return {"status": "not_found", "candidates": []}
        return {"status": "ambiguous", "candidates": candidates}

    # --------------------------------------------------------------------- slots

    def find_slots(
        self,
        *,
        start_date: date,
        end_date: date,
        provider_id: int | None = None,
        part_of_day: PartOfDay = "any",
        limit: int = 5,
    ) -> dict:
        if end_date < start_date:
            raise ClinicError(ErrorCode.VALIDATION_ERROR, "end_date is before start_date.")
        if (end_date - start_date).days > MAX_SEARCH_DAYS:
            raise ClinicError(ErrorCode.VALIDATION_ERROR, f"Search range is limited to {MAX_SEARCH_DAYS} days.")
        if provider_id is not None and not self._provider_row(provider_id):
            raise ClinicError(ErrorCode.PROVIDER_NOT_FOUND, "Unknown provider.")

        window_start = max(local_to_utc(start_date, time(0)), self.clock.now())
        window_end = local_to_utc(end_date + timedelta(days=1), time(0))
        sql = (
            "SELECT s.*, p.display_name FROM slots s JOIN providers p ON p.id = s.provider_id"
            " LEFT JOIN appointments a ON a.slot_id = s.id AND a.status = 'booked'"
            " WHERE a.id IS NULL AND s.is_blocked = 0 AND s.start_utc >= ? AND s.start_utc < ?"
        )
        params: list = [to_iso_utc(window_start), to_iso_utc(window_end)]
        if provider_id is not None:
            sql += " AND s.provider_id = ?"
            params.append(provider_id)
        sql += " ORDER BY s.start_utc, s.provider_id"

        slots = [self._slot_dict(r) for r in self.conn.execute(sql, params)]
        if part_of_day != "any":
            slots = [s for s in slots if (from_iso(s["start_utc"]).astimezone(CLINIC_TZ).hour < 12) == (part_of_day == "morning")]
        return {"slots": slots[:limit], "total_available": len(slots)}

    def get_slot(self, slot_id: int) -> dict:
        row = self.conn.execute(
            "SELECT s.*, p.display_name FROM slots s JOIN providers p ON p.id = s.provider_id WHERE s.id = ?",
            (slot_id,),
        ).fetchone()
        if row is None:
            raise ClinicError(ErrorCode.SLOT_UNAVAILABLE, "No such slot.")
        slot = self._slot_dict(row)
        slot["availability"] = self._slot_availability(row)
        return slot

    # -------------------------------------------------------------- appointments

    def list_appointments(self, patient_id: int) -> list[dict]:
        """Upcoming booked appointments belonging to this patient only."""
        rows = self.conn.execute(
            self._APPT_SQL + " WHERE a.patient_id = ? AND a.status = 'booked' AND s.start_utc > ? ORDER BY s.start_utc",
            (patient_id, self._now_iso()),
        )
        return [self._appt_dict(r) for r in rows]

    def get_appointment(self, patient_id: int, appointment_id: int) -> dict:
        return self._appt_dict(self._owned_appointment(patient_id, appointment_id))

    def book(self, *, patient_id: int, slot_id: int, visit_type: VisitType, idempotency_key: str) -> dict:
        def op() -> dict:
            if not self.conn.execute("SELECT 1 FROM patients WHERE id = ?", (patient_id,)).fetchone():
                raise ClinicError(ErrorCode.PATIENT_NOT_FOUND, "Unknown patient.")
            self._require_bookable(slot_id)
            appt_id = self._insert_appointment(patient_id, slot_id, visit_type)
            return {"appointment": self._appt_dict(self._appt_row(appt_id))}

        request = {"slot_id": slot_id, "visit_type": visit_type}
        return self._idempotent(idempotency_key, "book", patient_id, request, op)

    def reschedule(self, *, patient_id: int, appointment_id: int, new_slot_id: int, idempotency_key: str) -> dict:
        def op() -> dict:
            old = self._owned_appointment(patient_id, appointment_id)
            self._require_active(old)
            if old["slot_id"] == new_slot_id:
                raise ClinicError(ErrorCode.VALIDATION_ERROR, "New slot is the same as the current slot.")
            self._require_bookable(new_slot_id)
            # Both writes happen in one transaction: if anything below fails,
            # the new booking is rolled back and the original stays 'booked'.
            new_id = self._insert_appointment(patient_id, new_slot_id, old["visit_type"])
            self.conn.execute(
                "UPDATE appointments SET status = 'rescheduled', replaced_by = ?, updated_at = ? WHERE id = ?",
                (new_id, self._now_iso(), appointment_id),
            )
            return {
                "appointment": self._appt_dict(self._appt_row(new_id)),
                "previous": self._appt_dict(self._appt_row(appointment_id)),
            }

        request = {"appointment_id": appointment_id, "new_slot_id": new_slot_id}
        return self._idempotent(idempotency_key, "reschedule", patient_id, request, op)

    def cancel(self, *, patient_id: int, appointment_id: int, idempotency_key: str) -> dict:
        def op() -> dict:
            appt = self._owned_appointment(patient_id, appointment_id)
            self._require_active(appt)
            self.conn.execute(
                "UPDATE appointments SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (self._now_iso(), appointment_id),
            )
            return {"appointment": self._appt_dict(self._appt_row(appointment_id))}

        return self._idempotent(idempotency_key, "cancel", patient_id, {"appointment_id": appointment_id}, op)

    def get_operation(self, idempotency_key: str, patient_id: int) -> dict:
        """Whether the mutation with this key committed, for the patient it belongs to.

        Lets the agent settle a commit whose response was lost (CP7) without
        sending the mutation again. Another patient's key reads as not found.
        """
        row = self.conn.execute(
            "SELECT kind, patient_id, result_json FROM operations WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        if row is None or row["patient_id"] != patient_id:
            return {"found": False}
        return {"found": True, "kind": row["kind"], "result": json.loads(row["result_json"])}

    # ------------------------------------------------------------------ handoffs

    def record_handoff(self, *, session_id: str, reason: str, summary: dict) -> dict:
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO handoffs (session_id, reason, summary_json, created_at) VALUES (?,?,?,?)",
                (session_id, reason, json.dumps(summary, sort_keys=True), self._now_iso()),
            )
        return {"handoff_id": cur.lastrowid}

    # ------------------------------------------------------------------ internal

    _APPT_SQL = (
        "SELECT a.*, s.start_utc, s.provider_id, p.display_name FROM appointments a"
        " JOIN slots s ON s.id = a.slot_id JOIN providers p ON p.id = s.provider_id"
    )

    def _idempotent(self, key: str, kind: str, patient_id: int, request: dict, op: Callable[[], dict]) -> dict:
        """Run `op` at most once per idempotency key, inside one write transaction.

        Same key + same request  -> stored original result, replayed=True.
        Same key + different request -> IDEMPOTENCY_CONFLICT (client bug).
        Only successful results are stored; a failed op rolls back entirely
        and may be retried with the same key.
        """
        payload = json.dumps({"kind": kind, "patient_id": patient_id, **request}, sort_keys=True)
        request_hash = hashlib.sha256(payload.encode()).hexdigest()
        with transaction(self.conn):
            prior = self.conn.execute(
                "SELECT request_hash, result_json FROM operations WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if prior:
                if prior["request_hash"] != request_hash:
                    raise ClinicError(ErrorCode.IDEMPOTENCY_CONFLICT, "Idempotency key reused for a different request.")
                return {**json.loads(prior["result_json"]), "replayed": True}
            result = op()
            self.conn.execute(
                "INSERT INTO operations (idempotency_key, kind, patient_id, request_hash, result_json, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (key, kind, patient_id, request_hash, json.dumps(result, sort_keys=True), self._now_iso()),
            )
        return {**result, "replayed": False}

    def _insert_appointment(self, patient_id: int, slot_id: int, visit_type: str) -> int:
        now = self._now_iso()
        try:
            cur = self.conn.execute(
                "INSERT INTO appointments (patient_id, slot_id, visit_type, status, created_at, updated_at)"
                " VALUES (?,?,?,'booked',?,?)",
                (patient_id, slot_id, visit_type, now, now),
            )
        except sqlite3.IntegrityError as exc:
            # Unreachable while _require_bookable runs under BEGIN IMMEDIATE,
            # but the unique index is the guarantee if that ever changes.
            raise ClinicError(ErrorCode.SLOT_ALREADY_TAKEN, "That time was just taken.") from exc
        return cur.lastrowid

    def _slot_availability(self, row: sqlite3.Row) -> str:
        if row["is_blocked"] or from_iso(row["start_utc"]) <= self.clock.now():
            return "unavailable"
        booked = self.conn.execute(
            "SELECT 1 FROM appointments WHERE slot_id = ? AND status = 'booked'", (row["id"],)
        ).fetchone()
        return "taken" if booked else "available"

    def _require_bookable(self, slot_id: int) -> None:
        row = self.conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()
        if row is None:
            raise ClinicError(ErrorCode.SLOT_UNAVAILABLE, "No such slot.")
        availability = self._slot_availability(row)
        if availability == "taken":
            raise ClinicError(ErrorCode.SLOT_ALREADY_TAKEN, "That time was just taken.")
        if availability == "unavailable":
            raise ClinicError(ErrorCode.SLOT_UNAVAILABLE, "That time is not available.")

    def _owned_appointment(self, patient_id: int, appointment_id: int) -> sqlite3.Row:
        row = self._appt_row(appointment_id)
        if row is None:
            raise ClinicError(ErrorCode.APPOINTMENT_NOT_FOUND, "No such appointment.")
        if row["patient_id"] != patient_id:
            raise ClinicError(ErrorCode.UNAUTHORIZED_APPOINTMENT_ACCESS, "Appointment belongs to another patient.")
        return row

    def _require_active(self, appt: sqlite3.Row) -> None:
        if appt["status"] != "booked":
            raise ClinicError(ErrorCode.APPOINTMENT_NOT_FOUND, f"Appointment is {appt['status']}, not active.")
        if from_iso(appt["start_utc"]) <= self.clock.now():
            raise ClinicError(ErrorCode.VALIDATION_ERROR, "Appointment is in the past.")

    def _appt_row(self, appointment_id: int) -> sqlite3.Row | None:
        return self.conn.execute(self._APPT_SQL + " WHERE a.id = ?", (appointment_id,)).fetchone()

    def _provider_row(self, provider_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM providers WHERE id = ?", (provider_id,)).fetchone()

    def _now_iso(self) -> str:
        return to_iso_utc(self.clock.now())

    @staticmethod
    def _provider_dict(r: sqlite3.Row) -> dict:
        return {
            "provider_id": r["id"],
            "first_name": r["first_name"],
            "last_name": r["last_name"],
            "name": r["display_name"],
            "specialty": r["specialty"],
        }

    @staticmethod
    def _slot_dict(r: sqlite3.Row) -> dict:
        start: datetime = from_iso(r["start_utc"])
        return {
            "slot_id": r["id"],
            "provider_id": r["provider_id"],
            "provider": r["display_name"],
            "start_utc": r["start_utc"],
            "start_local": start.astimezone(CLINIC_TZ).isoformat(timespec="minutes"),
            "spoken": spoken_datetime(start),
        }

    @staticmethod
    def _appt_dict(r: sqlite3.Row) -> dict:
        start = from_iso(r["start_utc"])
        return {
            "appointment_id": r["id"],
            "patient_id": r["patient_id"],
            "slot_id": r["slot_id"],
            "provider_id": r["provider_id"],
            "provider": r["display_name"],
            "visit_type": r["visit_type"],
            "status": r["status"],
            "start_utc": r["start_utc"],
            "start_local": start.astimezone(CLINIC_TZ).isoformat(timespec="minutes"),
            "spoken": spoken_datetime(start),
        }
