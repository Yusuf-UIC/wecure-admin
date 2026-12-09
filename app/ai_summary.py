"""Step 1 "AI agent": an optional Claude-written case summary for the coordinator.

Every case first gets the deterministic draft from services.draft_summary, so intake never waits on or
depends on an external service. When WCG_AI_SUMMARY=1 and Anthropic credentials are available
(ANTHROPIC_API_KEY or an `ant auth login` profile), a background worker asks Claude for a better
summary and replaces the draft. Any failure keeps the draft.

Privacy: only the enquiry content is sent (treatment, destination, preferences, the patient's message,
country, whether they are returning). Name, email and phone are never sent. Turning this on means
enquiry text is processed by Anthropic - check it against your data-protection agreements first.
"""
import logging
import os
from concurrent.futures import ThreadPoolExecutor

from .db import SessionLocal
from .models import Case
from .services import audit

log = logging.getLogger("wcg.ai")

ENABLED = os.getenv("WCG_AI_SUMMARY", "0") == "1"
MODEL = os.getenv("WCG_AI_MODEL", "claude-opus-5-5")
PREFIX = "AI agent summary (Claude) - review before relying on it."

SYSTEM = """You prepare intake summaries for coordinators at WeCureGlobal, a medical-travel coordination \
company. Coordinators arrange hospitals, quotes and travel; they are not clinicians.

Write a short summary of the enquiry for the coordinator, in plain text with these labelled lines:
Request: what the patient is asking for, in one sentence.
Preferences: destination, hospital or other stated preferences, or "none stated".
Likely specialty: the hospital department this would usually go to.
Missing information: records or details the coordinator should ask for (for example recent reports, \
imaging, previous treatment, travel dates).
Urgency signals: anything the patient says that suggests time pressure, or "none stated".
Suggested next step: the coordinator's next action.

Do not diagnose, interpret symptoms or give medical advice - clinical decisions belong to the \
physician reviewer and the hospital. Stay under 150 words. Use only what the enquiry says."""

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ai-summary")
_client = None


def _get_client():
    global _client
    if _client is None:
        import anthropic  # imported lazily so the portal runs without the package when the feature is off
        _client = anthropic.Anthropic(timeout=60.0, max_retries=2)
    return _client


def queue(case_id: int) -> None:
    """Called after an enquiry is committed. Returns immediately."""
    if ENABLED:
        _pool.submit(_run, case_id)


def _enquiry_text(case: Case) -> str:
    enq = case.enquiries[0] if case.enquiries else None
    lines = [
        f"Entry point: {enq.enquiry_type if enq else 'unknown'}",
        f"Treatment or service: {case.treatment or 'not stated'}",
        f"Preferred destination: {(enq.destination if enq else '') or 'not stated'}",
        f"Preferred hospital: {(enq.hospital_pref if enq else '') or 'not stated'}",
        f"Patient's country: {case.patient.country or 'not stated'}",
        f"Returning patient: {'yes' if len(case.patient.cases) > 1 else 'no'}",
        f"Consent to share records given on the form: {'yes' if enq and enq.consent else 'no'}",
        "Patient's message:",
        (enq.message if enq and enq.message else "(none)")[:4000],
    ]
    return "\n".join(lines)


def summarize(case: Case) -> str | None:
    """Ask Claude for a summary. Returns None when Claude declines or the call fails."""
    import anthropic
    try:
        response = _get_client().beta.messages.create(
            model=MODEL,
            max_tokens=2000,
            output_config={"effort": "low"},  # a short structured summary needs little reasoning
            # If a safety classifier declines, the API retries on a fallback model in the same call.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM,
            messages=[{"role": "user", "content": _enquiry_text(case)}],
        )
    except anthropic.RateLimitError:
        log.warning("AI summary skipped for case %s: rate limited", case.id)
        return None
    except anthropic.APIStatusError as e:
        log.warning("AI summary failed for case %s: HTTP %s %s", case.id, e.status_code, e.type)
        return None
    except anthropic.APIConnectionError as e:
        log.warning("AI summary failed for case %s: connection error %s", case.id, e)
        return None
    if response.stop_reason == "refusal":
        log.warning("AI summary declined for case %s", case.id)
        return None
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    return text or None


def _run(case_id: int) -> None:
    try:
        with SessionLocal() as db:
            case = db.get(Case, case_id)
            if not case:
                return
            text = summarize(case)
            if not text:
                return
            case.ai_summary = f"{PREFIX}\n\n{text}"
            audit(db, None, "ai_summary_generated", "case", case.id, case.id, f"Summary drafted by {MODEL}")
            db.commit()
    except Exception:  # never let the background worker crash the app
        log.exception("AI summary job failed for case %s", case_id)
