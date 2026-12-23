"""CP8: registration, duplicate records and grounded replies.

Manual test issues 7 and 8 and PR #1 review finding 5:
  * names were registered without the caller spelling them, so spelling
    variants ("Eliza"/"Elisa") with the same date of birth became separate
    records;
  * registration said "already has a record", and the verification hint
    "the name may have been misheard" appeared only when a similar name
    with that date of birth existed: both told the caller who is a patient;
  * registration had no idempotency key, so a lost response was never
    retried, and a retry could hit the duplicate check (deferred from CP7);
  * with no appointments on the record it verified, the agent guessed that
    a booking "may not have gone through".
"""

import json
from datetime import date

import pytest

from clinic_agent.agent import guardrails
from clinic_agent.agent.prompt import system_prompt
from clinic_agent.backend.models import ClinicError, ErrorCode

from .conftest import JAMES, MARIA_1, REF_DATE, FaultyTransport, confirm, make_executor, verify
from .test_engine import assert_history_valid, make_engine, pending_id
from .test_executor import code
from .test_outages import SlowTransport, asgi

pytestmark = pytest.mark.anyio

ANA = {"first_name": "Ana", "last_name": "Lopez", "date_of_birth": "2000-02-02", "phone": "555-0199"}


def spell(ex, *names: str) -> None:
    """The caller spells these names letter by letter in one turn."""
    ex.state.note_spelling(guardrails.spelled_letters(" ".join("-".join(n) for n in names)))


async def register(ex, details: dict, *, spelled: bool = True) -> dict:
    """register_patient, then the caller confirms the read-back."""
    if spelled:
        spell(ex, details["first_name"], details["last_name"])
    res = await ex.execute("register_patient", details)
    if res.get("status") != "awaiting_confirmation":
        return res
    return await confirm(ex, res["operation_id"])


def patient_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0]


def register_ops(conn) -> int:
    """Registrations in the backend's idempotency ledger: one per key that committed."""
    return conn.execute("SELECT COUNT(*) FROM operations WHERE kind = 'register'").fetchone()[0]


def reviews(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM duplicate_reviews ORDER BY id").fetchall()
    return [
        {"patient_id": r["patient_id"], "candidates": json.loads(r["candidate_ids_json"]),
         "reasons": json.loads(r["reasons_json"])}
        for r in rows
    ]


# ------------------------------------------------- 1. spelling at registration


@pytest.mark.parametrize(
    ("text", "runs"),
    [
        ("e-l-i-s-a-b-r-a-n-d-v-o-l-d", ["elisabrandvold"]),  # both names in one run, as in live call 7
        ("It's Elisa, E L I S A, and Brandvold, B. R. A. N. D. V. O. L. D.", ["elisa", "brandvold"]),
        ("A N A and then L O P E Z", ["ana", "lopez"]),
        ("e double l e n", ["ellen"]),
        ("My name is Elisa Brandvold", []),
        ("I need a follow-up", []),
    ],
)
def test_spelled_letters_are_read_from_the_callers_words(text, runs):
    assert guardrails.spelled_letters(text) == runs


async def test_registration_requires_the_caller_to_spell_both_names(executor, conn):
    before = patient_count(conn)
    res = await executor.execute("register_patient", ANA)
    assert code(res) == "SPELLING_REQUIRED" and "first and last name" in res["error"]["message"]
    assert executor.state.pending is None

    spell(executor, "Ana")  # first name only
    res = await executor.execute("register_patient", ANA)
    assert code(res) == "SPELLING_REQUIRED" and "last name" in res["error"]["message"]

    spell(executor, "Lopez")
    res = await executor.execute("register_patient", ANA)
    assert res["status"] == "awaiting_confirmation"
    assert patient_count(conn) == before


async def test_a_different_spelling_from_the_caller_does_not_count(executor):
    spell(executor, "Eliza", "Brandvold")
    res = await executor.execute(
        "register_patient", {"first_name": "Elisa", "last_name": "Brandvold", "date_of_birth": "1994-06-12", "phone": "555-0198"}
    )
    assert code(res) == "SPELLING_REQUIRED"


@pytest.mark.parametrize(
    ("spoken", "first", "last", "ok"),
    [
        ("j-o-a-n-n-a l-e-e", "Ann", "Lee", False),  # "ann" is inside "joanna", not a spelling of Ann
        ("a-n-n l-e-e-s", "Ann", "Lee", False),
        ("a-n-n-l-e-e", "Ann", "Lee", True),  # both names in one run, as in live call 7
        ("D E, then L A, then C R U Z", "Rosa", "De La Cruz", False),  # last name only
        ("R O S A, D E, then L A, then C R U Z", "Rosa", "De La Cruz", True),
    ],
)
async def test_a_spelling_counts_only_when_it_matches_whole_words(executor, spoken, first, last, ok):
    executor.state.note_spelling(guardrails.spelled_letters(spoken))
    res = await executor.execute(
        "register_patient", {"first_name": first, "last_name": last, "date_of_birth": "1990-05-05", "phone": "555-0197"}
    )
    assert (res.get("status") == "awaiting_confirmation") is ok, res


async def test_the_read_back_spells_both_names(executor):
    spell(executor, "Elisa", "Brandvold")
    res = await executor.execute(
        "register_patient", {"first_name": "Elisa", "last_name": "Brandvold", "date_of_birth": "1994-06-12", "phone": "555-0198"}
    )
    assert "Elisa Brandvold, spelled E-L-I-S-A, B-R-A-N-D-V-O-L-D, born June 12, 1994" in res["read_back"]
    assert res["read_back"].endswith("Is that right?")


async def test_names_of_several_words_are_spelled_word_by_word(executor):
    executor.state.note_spelling(guardrails.spelled_letters("j o s e, d e, l a, c r u z"))
    res = await executor.execute(
        "register_patient", {"first_name": "José", "last_name": "De La Cruz", "date_of_birth": "1990-05-05", "phone": "555-0197"}
    )
    assert "spelled J-O-S-E, D-E, L-A, C-R-U-Z" in res["read_back"]


async def test_the_engine_takes_the_spelling_from_the_callers_turns(app, faq, clock, conn):
    engine, provider = make_engine(app, faq, clock, [])
    provider.script += [[("register_patient", ANA)], "Could you spell your first and last name for me?"]
    res = await engine.handle("I'm new. Ana Lopez, February 2 2000, 555-0199.")
    assert res.tool_calls[0]["code"] == "SPELLING_REQUIRED"

    provider.script += [[("register_patient", ANA)]]
    res = await engine.handle("Sure: A-N-A, L-O-P-E-Z.")
    assert res.awaiting_confirmation == pending_id(engine) and "A-N-A, L-O-P-E-Z" in res.reply

    before = patient_count(conn)
    engine.mark_delivered(pending_id(engine))
    provider.script += [[("confirm_operation", {"operation_id": pending_id(engine)})], "You're all set, Ana."]
    await engine.handle("Yes, that's right.")
    assert engine.state.is_verified and patient_count(conn) == before + 1
    assert_history_valid(engine.history)


def test_spelled_letters_are_not_logged(app, faq, clock):
    # The letters are personal data: they stay in memory, never in the event log.
    ex = make_executor(app, faq, clock)
    spell(ex, "Ana", "Lopez")
    assert "lopez" not in json.dumps(ex.state.events).lower()


# --------------------------------- 2. duplicates: flagged, never merged, never revealed


def test_a_spelling_variant_with_the_same_dob_is_created_and_flagged(service, conn):
    # Seeded: Katherine Lee, 1979-08-05 (patient 9).
    new = service.register_patient("Catherine", "Lee", date(1979, 8, 5), "555-0190", idempotency_key="reg-cat-1")
    assert new["patient_id"] != 9 and new["first_name"] == "Catherine"
    assert reviews(conn) == [{"patient_id": new["patient_id"], "candidates": [9], "reasons": {"9": ["same_dob"]}}]


@pytest.mark.parametrize(
    ("dob", "phone", "reason"),
    [
        (date(1985, 3, 15), "555-0190", "near_dob"),  # one part of Maria 1's date differs
        (date(1985, 4, 13), "555-0190", None),  # two parts differ and it isn't a day/month swap
        (date(1999, 9, 9), "555-0101", "same_phone"),  # Maria 1's phone number
    ],
)
def test_likely_duplicates_are_flagged_for_staff(service, conn, dob, phone, reason):
    new = service.register_patient("Mariah", "Garcia", dob, phone, idempotency_key=f"reg-{dob}-{phone}")
    flagged = reviews(conn)
    if reason is None:
        assert flagged == []
    else:
        assert flagged[0]["patient_id"] == new["patient_id"] and reason in flagged[0]["reasons"]["1"]


def test_a_day_month_swap_is_a_near_date(service, conn):
    first = service.register_patient("Lena", "Novak", date(1991, 3, 7), "555-0180", idempotency_key="reg-lena-1")
    second = service.register_patient("Lena", "Novak", date(1991, 7, 3), "555-0181", idempotency_key="reg-lena-2")
    assert reviews(conn) == [
        {"patient_id": second["patient_id"], "candidates": [first["patient_id"]],
         "reasons": {str(first["patient_id"]): ["near_dob"]}}
    ]


def test_the_two_seeded_marias_are_not_duplicates_of_each_other(service, conn):
    new = service.register_patient("Maria", "Garcia", date(1970, 1, 1), "555-0170", idempotency_key="reg-maria-3")
    assert new["patient_id"] not in (1, 2) and reviews(conn) == []


def test_an_exact_match_is_the_existing_record_not_a_new_one(service, conn):
    before = patient_count(conn)
    same = service.register_patient("maria", "GARCIA", date(1985, 3, 14), "555-0101", idempotency_key="reg-m1-a")
    assert same == {"patient_id": 1, "first_name": "Maria", "replayed": False}
    assert patient_count(conn) == before and reviews(conn) == []
    # A different phone number is passed to staff to update; nothing is changed on the record.
    service.register_patient("Maria", "Garcia", date(1985, 3, 14), "555-0177", idempotency_key="reg-m1-b")
    assert reviews(conn) == [{"patient_id": 1, "candidates": [], "reasons": {"1": ["phone_differs"]}}]
    assert conn.execute("SELECT phone FROM patients WHERE id = 1").fetchone()[0] == "555-0101"


@pytest.mark.parametrize(("first", "last"), [("Mary-Ann", "Smith"), ("Mary", "Ann Smith"), ("Mary Ann", "Smith.")])
def test_an_exact_match_uses_the_same_name_rule_as_verification(service, conn, first, last):
    made = service.register_patient("Mary Ann", "Smith", date(1980, 1, 1), "555-0150", idempotency_key="reg-ma-1")
    again = service.register_patient(first, last, date(1980, 1, 1), "555-0150", idempotency_key="reg-ma-2")
    assert again["patient_id"] == made["patient_id"]


def test_an_exact_match_with_several_records_is_refused(service, conn):
    conn.executemany(
        "INSERT INTO patients (first_name, last_name, dob, phone, created_at) VALUES (?, ?, '1980-01-01', ?, ?)",
        [("Mary Ann", "Smith", "555-0150", "2026-01-01T00:00:00+00:00"),
         ("Mary-Ann", "Smith", "555-0151", "2026-01-01T00:00:00+00:00")],
    )
    with pytest.raises(ClinicError) as exc:
        service.register_patient("Mary Ann", "Smith", date(1980, 1, 1), "555-0150", idempotency_key="reg-amb")
    assert exc.value.code == ErrorCode.AMBIGUOUS_IDENTITY


async def test_new_flagged_and_existing_registrations_look_the_same(app, faq, clock):
    cases = [
        {"first_name": "Ana", "last_name": "Lopez", "date_of_birth": "2000-02-02", "phone": "555-0199"},  # new
        {"first_name": "Catherine", "last_name": "Lee", "date_of_birth": "1979-08-05", "phone": "555-0190"},  # flagged
        {"first_name": "Maria", "last_name": "Garcia", "date_of_birth": "1985-03-14", "phone": "555-0177"},  # exists
    ]
    results = []
    for details in cases:
        ex = make_executor(app, faq, clock)
        res = await register(ex, details)
        assert ex.state.is_verified
        results.append({k: v for k, v in res.items() if k != "first_name"})
    assert results[0] == results[1] == results[2]
    text = json.dumps(results).lower()
    assert "already" not in text and "exist" not in text and "registered" not in text


async def test_an_existing_record_found_by_registration_is_the_callers(executor):
    await register(executor, {"first_name": "Maria", "last_name": "Garcia", "date_of_birth": "1985-03-14", "phone": "555-0101"})
    appts = (await executor.execute("get_appointments", {}))["appointments"]
    assert [a["appointment_id"] for a in appts] == [1]


async def test_ambiguous_registration_is_not_explained(executor, conn):
    conn.executemany(
        "INSERT INTO patients (first_name, last_name, dob, phone, created_at) VALUES (?, ?, '1980-01-01', ?, ?)",
        [("Mary Ann", "Smith", "555-0150", "2026-01-01T00:00:00+00:00"),
         ("Mary-Ann", "Smith", "555-0151", "2026-01-01T00:00:00+00:00")],
    )
    conn.commit()
    res = await register(executor, {"first_name": "Mary", "last_name": "Ann Smith", "date_of_birth": "1980-01-01", "phone": "555-0150"})
    assert code(res) == "IDENTITY_VERIFICATION_FAILED"
    assert "can't be verified automatically" in res["error"]["message"]
    assert not executor.state.is_verified


async def test_only_one_registration_per_call(executor, conn):
    await register(executor, ANA)
    before = patient_count(conn)
    res = await register(executor, {"first_name": "Ben", "last_name": "Lopez", "date_of_birth": "2010-03-03", "phone": "555-0199"})
    assert code(res) == "REGISTRATION_LIMIT" and "staff" in res["error"]["message"]
    assert patient_count(conn) == before
    assert executor.state.pending is None


async def test_a_registration_the_caller_rejects_does_not_use_up_the_limit(executor, conn):
    spell(executor, "Ana", "Lopez")
    res = await executor.execute("register_patient", ANA)
    await confirm(executor, res["operation_id"], yes=False)
    assert (await register(executor, ANA))["verified"]


async def test_the_verification_hint_does_not_depend_on_who_is_a_patient(app, faq, clock):
    # Catherine Lee 1979-08-05 is near Katherine Lee 1979-08-05; Nobody Here has no near match.
    messages = []
    for identity in ({"full_name": "Catherine Lee", "date_of_birth": "1979-08-05"},
                     {"full_name": "Nobody Here", "date_of_birth": "1979-08-05"}):
        ex = make_executor(app, faq, clock)
        res = await verify(ex, identity)
        assert code(res) == "IDENTITY_VERIFICATION_FAILED"
        messages.append(res["error"]["message"])
    assert messages[0] == messages[1]
    assert "spell" in messages[0] and "date of birth" in messages[0]


def test_the_backend_no_longer_reports_near_matches(service):
    with pytest.raises(ClinicError) as exc:
        service.verify_patient("Catherine Lee", date(1979, 8, 5))
    assert exc.value.details == {}


async def test_the_last_failed_attempt_gives_no_spelling_hint(executor):
    bad = {"full_name": "Maria Garcia", "date_of_birth": "1985-03-15"}
    await verify(executor, bad)
    last = await verify(executor, bad)
    assert last["attempts_remaining"] == 0 and "spell" not in last["error"]["message"]


# --------------------------------------------- 3. registration's unknown outcome


def test_registration_replays_its_result_for_the_same_key(service, conn):
    first = service.register_patient("Ana", "Lopez", date(2000, 2, 2), "555-0199", idempotency_key="reg-ana-1")
    before = patient_count(conn)
    again = service.register_patient("Ana", "Lopez", date(2000, 2, 2), "555-0199", idempotency_key="reg-ana-1")
    assert again["patient_id"] == first["patient_id"] and again["replayed"] is True
    assert patient_count(conn) == before
    with pytest.raises(ClinicError) as exc:
        service.register_patient("Ana", "Lopez", date(2000, 2, 2), "555-0100", idempotency_key="reg-ana-1")
    assert exc.value.code == ErrorCode.IDEMPOTENCY_CONFLICT


async def test_registration_needs_an_idempotency_key(http):
    body = {"first_name": "Ana", "last_name": "Lopez", "dob": "2000-02-02", "phone": "555-0199"}
    resp = await http.post("/patients", json=body)
    assert resp.status_code == 422
    resp = await http.post("/patients", json=body, headers={"Idempotency-Key": "reg-key-0001"})
    assert resp.json()["ok"] and set(resp.json()["data"]) == {"patient_id", "first_name", "replayed"}


async def test_a_lost_registration_response_is_resolved_by_the_automatic_retry(app, faq, clock, conn):
    lossy = FaultyTransport(asgi(app), "/patients", mode="after", times=1)
    ex = make_executor(app, faq, clock, transport=lossy)
    before = patient_count(conn)
    res = await register(ex, ANA)
    assert res["verified"] and patient_count(conn) == before + 1
    assert register_ops(conn) == 1  # the retry replayed the first attempt; it wasn't a second registration


async def test_an_unknown_registration_outcome_is_kept_and_retried_with_the_same_key(app, faq, clock, conn):
    lossy = FaultyTransport(asgi(app), "/patients", mode="after", times=2)  # both attempts committed, both responses lost
    ex = make_executor(app, faq, clock, transport=lossy)
    before = patient_count(conn)
    res = await register(ex, ANA)
    assert code(res) == "BACKEND_FAILURE" and res["outcome_unknown"] is True
    assert "may or may not" in res["error"]["message"]
    assert ex.state.unresolved is not None and ex.state.unresolved.kind == "register"
    assert not ex.state.is_verified

    # A later turn: the caller asks to try again. Same details, same key: the backend replays.
    ex.state.begin_turn(affirmed=False)
    res = await register(ex, ANA)
    assert res["verified"] and patient_count(conn) == before + 1
    assert ex.state.unresolved is None
    assert register_ops(conn) == 1  # replayed under the original key


async def test_a_registration_that_certainly_failed_says_nothing_was_created(app, faq, clock, conn):
    down = FaultyTransport(asgi(app), "/patients", mode="before", times=2)
    ex = make_executor(app, faq, clock, transport=down)
    before = patient_count(conn)
    res = await register(ex, ANA)
    assert code(res) == "BACKEND_FAILURE" and res["outcome_unknown"] is False
    assert "was not created" in res["error"]["message"]
    assert patient_count(conn) == before
    ex.state.begin_turn(affirmed=False)
    assert (await register(ex, ANA))["verified"] and patient_count(conn) == before + 1


async def test_changed_details_after_an_unknown_outcome_find_the_record_just_made(app, faq, clock, conn):
    lossy = FaultyTransport(asgi(app), "/patients", mode="after", times=2)
    ex = make_executor(app, faq, clock, transport=lossy)
    await register(ex, ANA)
    before = patient_count(conn)
    ex.state.begin_turn(affirmed=False)
    res = await register(ex, {**ANA, "phone": "555-0188"})  # a new key: the exact-match rule finds the first record
    assert res["verified"] and patient_count(conn) == before


async def test_deadline_during_registration_is_reported_as_unknown(app, faq, clock, conn):
    hang = SlowTransport(asgi(app), "/patients", after=True, delay=10.0)
    engine, provider = make_engine(app, faq, clock, [], transport=hang, deadline_s=0.5)
    spell(engine.executor, "Ana", "Lopez")
    provider.script += [[("register_patient", ANA)]]
    await engine.handle("I'm new: Ana Lopez, February 2 2000, 555-0199")
    engine.mark_delivered(op := pending_id(engine))
    provider.script += [[("confirm_operation", {"operation_id": op})]]
    res = await engine.handle("yes")
    assert res.degraded and "couldn't confirm whether your registration went through" in res.reply
    assert engine.state.unresolved.id == op and engine.state.unresolved.outcome_unknown
    assert_history_valid(engine.history)


# ----------------------------------------------------- 4. grounded replies


async def test_no_appointments_is_reported_without_a_guess(app, faq, clock):
    ex = make_executor(app, faq, clock)
    await register(ex, ANA)
    res = await ex.execute("get_appointments", {})
    assert res["appointments"] == []
    msg = res["message"]
    assert "don't see any upcoming appointments under the name and date of birth" in msg
    assert "do not guess why" in msg.lower()
    # A handoff offer in the same turn starts with that fact, in the app's words.
    offer = await ex.execute(
        "transfer_to_staff",
        {"reason": "cannot_complete_safely", "caller_intent": "cancel", "outstanding_issue": "no appointment found"},
    )
    assert offer["read_back"].startswith("I don't see any upcoming appointments under the name and date of birth you gave.")


async def test_an_appointment_not_on_the_record_is_reported_without_a_guess(executor):
    await verify(executor, JAMES)
    res = await executor.execute("cancel_appointment", {"appointment_id": 999})
    assert code(res) == "APPOINTMENT_NOT_FOUND"
    assert "do not guess why" in res["error"]["message"].lower()


def test_the_prompt_forbids_explaining_what_a_tool_did_not_find():
    prompt = system_prompt(REF_DATE)
    assert "never guess why" in prompt
    assert "may have been misheard" not in prompt


async def test_verified_identity_still_lists_its_appointments(executor):
    await verify(executor, MARIA_1)
    res = await executor.execute("get_appointments", {})
    assert [a["appointment_id"] for a in res["appointments"]] == [1] and "message" not in res


# ------------------------------------------- found by the CP8 live check


@pytest.mark.parametrize(
    ("first", "last", "spoken", "stored"),
    [
        ("NOAH", "BECKER", "N-O-A-H, B-E-C-K-E-R", "Noah Becker"),  # live call 6: the model copied the capitals
        ("noah", "becker", "n o a h b e c k e r", "Noah Becker"),
        ("MARY-ANN", "O'BRIEN", "m a r y a n n, o b r i e n", "Mary-Ann O'Brien"),
        ("Noah", "McDonald", "n o a h, m c d o n a l d", "Noah McDonald"),  # mixed case is the caller's: kept
    ],
)
async def test_names_spelled_in_capitals_are_stored_with_normal_capitalisation(executor, conn, first, last, spoken, stored):
    executor.state.note_spelling(guardrails.spelled_letters(spoken))
    res = await executor.execute(
        "register_patient", {"first_name": first, "last_name": last, "date_of_birth": "1988-04-04", "phone": "555-0166"}
    )
    assert f"register you as {stored}, spelled" in res["read_back"]
    await confirm(executor, res["operation_id"])
    row = conn.execute("SELECT first_name, last_name FROM patients ORDER BY id DESC LIMIT 1").fetchone()
    assert f"{row[0]} {row[1]}" == stored
    assert executor.state.verified_first_name == stored.split()[0]


async def test_the_identity_read_back_uses_normal_capitalisation(executor):
    res = await executor.execute("verify_patient", {"full_name": "MARIA GARCIA", "date_of_birth": "1985-03-14"})
    assert "your name as Maria Garcia," in res["read_back"]


# ------------------------- CP9 follow-up: a yes to a spelling the agent read out
# Voice call of 2026-12-16: the caller said "Yes" to "Is your last name spelled
# B-E-C-K-E-R?", registration still refused, and spelling took 14 turns.

NOAH = {"first_name": "Noah", "last_name": "Becker", "date_of_birth": "2002-12-17", "phone": "555-0142"}


@pytest.mark.parametrize(
    ("reply", "runs"),
    [
        # From that call.
        ("Sorry, I'm having trouble catching that, I heard B-E-C-E-K-A-R that time. Is your last name spelled B-E-C-K-E-R?", ["becker"]),
        ("Thank you. And is your first name spelled N-O-A-H?", ["noah"]),
        ("Is that N... O... A... H?", ["noah"]),
        ("So that's N-O-A-H. Is that right?", ["noah"]),
        ("Is it N-O-A-H and B-E-C-K-E-R?", ["noah", "becker"]),
        # A yes to these doesn't say how the name is spelled.
        ("Is that N-O-A-H? And what's your last name, spelled letter by letter?", []),
        ("Is that N-O-A-H? Shall we go on?", []),
        ("Have you been here before? And is that N-O-A-H?", []),
        ("Could you spell your first name letter by letter, like N-O-A-H?", []),
        ("Is it L-I or L-E-E?", []),
        ("Is it N-O-A-H, not N-O-A?", []),
        ("I heard N-O-A-H. What's your date of birth?", []),
        ("I have N-O-A-H.", []),
        ("What's your date of birth?", []),
    ],
)
def test_which_spelling_a_yes_would_confirm(reply, runs):
    assert guardrails.offered_spelling(reply) == runs


async def test_a_yes_to_a_spelling_the_agent_read_out_counts(app, faq, clock):
    engine, provider = make_engine(app, faq, clock, [])
    provider.script += ["Is your first name spelled N-O-A-H?"]
    await engine.handle("Noah and o-ah")
    provider.script += ["Thanks. Is your last name spelled B-E-C-K-E-R?"]
    await engine.handle("Yes")
    provider.script += [[("register_patient", NOAH)]]
    res = await engine.handle("Yes, that's right.")
    assert res.awaiting_confirmation == pending_id(engine) and "N-O-A-H, B-E-C-K-E-R" in res.reply


@pytest.mark.parametrize("answer", ["No", "Yes, but with a K", "Becker"])
async def test_only_a_plain_yes_confirms_an_offered_spelling(app, faq, clock, answer):
    engine, provider = make_engine(app, faq, clock, [])
    provider.script += ["Is your last name spelled B-E-C-K-E-R?", "Okay."]
    await engine.handle("Becker")
    await engine.handle(answer)
    assert "becker" not in engine.state.spelled


async def test_a_later_yes_does_not_confirm_an_offered_spelling(app, faq, clock):
    engine, provider = make_engine(app, faq, clock, [])
    provider.script += ["Is your last name spelled B-E-C-K-E-R?", "We open at 8. Anything else?", "Go ahead."]
    await engine.handle("Becker")
    await engine.handle("What time do you open?")
    await engine.handle("Yes")
    assert engine.state.spelled == []


async def test_an_interrupted_spelling_question_cannot_be_confirmed(app, faq, clock):
    engine, provider = make_engine(app, faq, clock, [])
    provider.script += ["Is your last name spelled B-E-C-K-E-R?", "Okay."]
    await engine.handle("Becker")
    engine.mark_interrupted(None)
    await engine.handle("Yes")
    assert engine.state.spelled == []


async def test_a_spelling_the_caller_agreed_to_must_still_match_the_name(app, faq, clock):
    engine, provider = make_engine(app, faq, clock, [])
    provider.script += ["Is it N-O-A-H and B-E-K-E-R?", [("register_patient", NOAH)], "Could you spell your last name?"]
    await engine.handle("Noah Becker")
    res = await engine.handle("Yes")
    assert res.tool_calls[0]["code"] == "SPELLING_REQUIRED" and engine.state.pending is None


async def test_names_are_asked_for_one_at_a_time(executor):
    res = await executor.execute("register_patient", NOAH)
    assert "spell only their first name" in res["error"]["message"]
    spell(executor, "Noah")
    res = await executor.execute("register_patient", NOAH)
    assert "spell only their last name" in res["error"]["message"]
    prompt = system_prompt(REF_DATE)
    assert "ask for their full name first" in prompt and "one name at a time" in prompt
