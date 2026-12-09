# WCG Internal Admin Portal

Internal operations portal for WeCureGlobal. It implements the admin portal workflow (12 steps across
System, Coordinator, Physician, Finance/Manager and Local Coordinator lanes) and the Patient Journey
functional specification.

**Stack:** FastAPI · SQLAlchemy 2 · PostgreSQL 17 (Alembic migrations) · Jinja2 server-rendered pages ·
plain CSS and a little vanilla JS. There is no front-end build step.

The project has two apps that share one database:
- `app/`: the internal admin portal.
- `patient_portal/`: a demo patient portal. On the live site this is part of the main website. It's here
  so you can test the patient side of the journey while staff work the case.

## Run it

You need Docker Desktop (for PostgreSQL) and Python 3.12.

```powershell
copy .env.example .env
docker compose up -d db
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python -m uvicorn app.main:app --reload --port 8000
```

In a second terminal, start the patient portal:

```powershell
.\.venv\Scripts\python -m uvicorn patient_portal.main:app --reload --port 8001
```

- Admin portal: http://localhost:8000
- Patient portal: http://localhost:8001

On first start the admin portal applies the database migrations, then seeds demo users, hospitals and
cases at different steps of the flow.

To run everything in containers instead (database, admin on 8000, patient portal on 8001):
`docker compose --profile apps up -d --build`.

### Demo staff accounts (all share the `WCG_SEED_PASSWORD` value, default `Portal@2026`)

| Email | Role |
|---|---|
| admin@wcg.local | Administrator (sees everything, manages users and settings) |
| manager@wcg.local | Operations Manager (Finance/Manager lane, escalations, reassignments, reports) |
| coord1@wcg.local, coord2@wcg.local | Coordinators (see only the cases they own) |
| doctor@wcg.local | Physician reviewer (clinical queue only) |
| finance@wcg.local | Finance (payments, quotes QC, booking, closure; no clinical data) |
| local@wcg.local | Local coordinator (assigned in-treatment cases) |
| partner@apollo.example, partner@medanta.example, partner@acibadem.example, partner@bumrungrad.example, partner@memorial.example | Hospital partners (each sees only the cases sent to its hospital) |

Change the password, or set `WCG_SEED_DEMO=0` before the first start, for anything beyond a demo.

### Demo patients

Patients have no password until they activate their account. To sign in as a patient:
1. In the admin portal, open **Patients**, then a patient. The **Patient portal account** card shows the
   activation link while `WCG_DEMO_MODE=1`.
2. Open the link and choose a password.

You can also create a brand-new patient at http://localhost:8001/register. The demo shows the activation
link on screen instead of emailing it.

In the local database, `john.mensah@example.com` was activated during testing with the password
`Patient@2026`.

## Patient portal

The spec's enquiry-first model: a patient never needs an account to send an enquiry. The enquiry
confirmation carries an activation link. Activating links the account to the existing profile and cases,
so nothing has to be entered again. Patients can also register directly and submit their first enquiry
later.

| Patients can | Where it shows up for staff |
|---|---|
| Follow each request: the 8-stage tracker and a plain-language next action | - |
| Upload requested records (shown as pending check, received, or clarification required) | Documents table ("patient (portal)"), owner notified, the missing list clears |
| Message their coordinator and read replies | Communication log. Staff reply with channel "portal message" |
| Compare published options; choose one, ask for changes, or decline all | Step 7 starts, back to step 4, or closed as not proceeding |
| Pause, ask to continue, or withdraw | Case on hold (the timers pause), the owner is asked to resume, or closed |
| Pay the booking deposit right after choosing a hospital ("Pay now"; the share is set in Settings) | Payments table, "paid online by patient", already verified; finance and owner notified |
| Request a paid consultation, then see doctor, fee, payment and appointment status, and pay the fee online | The consultation card; the coordinator fills in doctor and fee |
| See **Payments & billing**: amounts due with Pay now, payment history with receipts, invoices (and pay them) | Finance page ("online" badge); invoice marked paid |
| Submit a new request as a returning patient | New enquiry ("returning"), same patient profile |
| Complete their profile, reset their password | Patient record |

Internal notes, clinical reviews, hospital communications, staff call summaries, and hold or closure
reasons are never shown. Treatment options appear only after finance publishes them, never as drafts or
during QC. Every patient sign-in, case view and action is in the admin audit log, with the patient named
as the actor. Failed sign-ins are throttled per IP address. Activation and reset links work only once.

## The workflow

| Step | Lane | What happens | Patient sees |
|---|---|---|---|
| 1 | System | Enquiry creates or matches the patient, creates the case, drafts the summary (optionally with Claude), starts the response clock, auto-assigns an owner | Received |
| 2 | Coordinator | Triage: consent, contact, missing reports, specialty and country tags | Received |
| 3 | Physician | Approve, ask for more information (back to step 2), or unsuitable (closed with a referral message) | Under review |
| 4 | Coordinator | Send the case to 2 or 3 hospitals with consent, track each response and SLA, log itemized quotes | Under review |
| 5 | Finance/Manager | Quality check each quote, publish the options pack, or return it to the coordinator | Under review |
| 6 | Coordinator | Support the decision, send reminders. Accepts goes to step 7. No reply after X days auto-closes the case as lost | Options ready |
| 7 | Finance/Manager | Hospital written confirmation and a verified deposit | Confirmed |
| 8 | Coordinator | Travel checklist (visa, flights, stay, transfers, admission, interpreter, caregiver, accessibility) and the local coordinator | Travel prep |
| 9 | Local coordinator | Daily updates, complication escalation, family updates, discharge | In treatment |
| 10 | Coordinator | Discharge summary upload and hospital billing reconciliation | Recovery |
| 11 | Coordinator | Check-ins at X days and X weeks | Follow-up |
| 12 | Finance/Manager | Feedback, invoice, outcome, close | Follow-up |

Rules that apply at every step:
- Every status change, every patient action, and every view or download of patient records goes to the
  audit log (who, what, when).
- Access is role-based, as in the table above.
- Every case has one named owner. Work that passes its time limit escalates to the manager through a
  notification and a task. Time limits are set per step in **Settings**.
- Hospital partners see only the cases sent to them, and respond in the **Hospital portal**.
- A case can be put **on hold** at any step (On Hold, Patient Not Responding, Hospital Declined, Not
  Proceeding), which pauses its timers. It can also be closed early: cancelled, not proceeding,
  unreachable, or hospital declined.
- A paid medical consultation is tracked separately from the free coordinator call and the free hospital
  review.
- Internal notes never appear in the patient portal.

Other workflow behaviour:
- When a hospital completes its review, a quotation placeholder is created with the status *Awaiting
  Hospital Pricing*.
- A quotation past its *valid until* date expires automatically. The owner is notified and the patient is
  told a new estimate is coming.
- At steps 4 to 6, **Patient changes destination / preferences** updates the case and sends it back to
  hospital matching with revised options (spec path E).

The [X] values (no-reply days, follow-up days and weeks, minimum and maximum quotes, per-step SLA hours) are
in **Settings**. Each hospital's free review SLA is set on the **Hospitals** page.

**Reports** (manager and admin) show:
- enquiries by entry point and campaign, and conversion
- open cases by stage, and closures by reason
- average days to options, acceptance and closure
- hospital response times, overdue reviews and declines
- coordinator workload, and revenue

## Specification coverage

| Spec section | Where |
|---|---|
| 3. Multiple entry points | One intake API for all 10 sources; source page and campaign kept on each enquiry |
| 4.1 Enquiry submission | Patient matching, profile and case creation, reference, team notification, confirmation |
| 4.2 Account activation | Activation link in the confirmation; direct registration; no duplicate profiles |
| 4.3 Medical records | Categories, missing-document checklist, patient upload, pending / received / clarification |
| 4.4 Initial coordination | Step 2 triage, contact log, missing-records requests |
| 4.5 Hospital review | Consent check, per-hospital submission, 7 response statuses, per-hospital SLA in calendar days |
| 4.6 Paid consultation | Request (staff or patient), confirm doctor and fee, payment before confirmation, completion and notes |
| 4.7 Quotations | Itemized lines, confirmed vs indicative, WCG fee and third-party costs separate, QC before sharing, all 9 statuses |
| 4.8 Decision and booking | Choose, change, decline or pause (patient or coordinator); confirmation and deposit |
| 4.9 Travel | Checklist with "not needed" for services WCG doesn't arrange; arrival date; local coordinator |
| 4.10 On-ground support | Daily, complication and family updates; local coordinator contact |
| 4.11 Discharge and follow-up | Discharge record, summary upload, billing reconciliation, scheduled check-ins |
| 4.12 Closure | Every closure reason; date, person and notes; returning patients keep their history |
| 5. Alternate paths A-L | Covered by the steps above; tests cover missing records, rejection, withdrawal, no reply, returning patients and destination change |
| 6. Statuses | Main status and hold status, plus separate statuses for hospital reviews, consultations, quotations, payments and travel |
| 7. Dashboard visibility | The patient portal's next action and sections by stage; nothing internal shown |
| 8. Notifications | Every listed event writes a generic message (no medical details) to the patient communication log |
| 9. Developer rules | All enforced in `app/actions.py` and `app/patient_actions.py`, with tests |
| 10. MVP phases 1-3 | All three phases are implemented |

## Website intake (all entry points)

Every public page posts to one endpoint:

```
POST /api/public/enquiries
{"name": "...", "email": "...", "phone": "...", "country": "...", "source_page": "treatment",
 "campaign": "", "treatment": "...", "destination": "...", "hospital_pref": "", "message": "", "consent": true}
```

`source_page` must be one of: homepage, treatment, hospital, doctor, destination, cost_estimator, services,
returning, phone, referral. When `WCG_INTAKE_API_KEY` is set, the caller must send it in the `X-Intake-Key`
header. `/enquire?source=...` is a demo of the public form. Returning patients are matched by email or phone,
so a returning patient gets a new case on the same profile.

## Step 1 AI summary (optional)

Every case gets a deterministic draft summary at once (`services.draft_summary`). Set `WCG_AI_SUMMARY=1`
and provide Anthropic credentials (`ANTHROPIC_API_KEY`) to have Claude (`claude-opus-5-5`) write a better
summary in the background. It replaces the draft a few seconds later, and the audit log records it.

The summary is written for coordinators and contains no diagnosis or medical advice. Only the enquiry
content is sent; the patient's name, email and phone never are. If the call fails or is declined, the
draft stays. Turning this on means enquiry text is processed by Anthropic, so check it against your
data-protection agreements first. The code is in `app/ai_summary.py`.

## Staff JSON API

The API uses the same session cookie as the portal. Interactive docs are at `/docs`.

- `GET /api/cases` and `GET /api/cases/{id}` return data filtered by role.
- `POST /api/cases/{id}/actions/{action}` runs any workflow action and takes the same fields as the portal
  forms. Lists are JSON arrays.
- `POST /api/admin/run-escalations` runs the SLA job now (escalations, no-reply closures, overdue
  hospital reviews, follow-ups due, expired quotes). It also runs every `WCG_ESCALATION_INTERVAL` seconds
  (default 60).

## Configuration

| Variable | Default |
|---|---|
| `WCG_DATABASE_URL` | `postgresql+psycopg://wcg:wcg_dev_password@127.0.0.1:5433/wcg` |
| `WCG_TEST_DATABASE_URL` | the same server, database `wcg_test` (the tests wipe it) |
| `WCG_SECRET_KEY` | dev value. **Set this in production.** |
| `WCG_PATIENT_SECRET_KEY` | derived from `WCG_SECRET_KEY`. Session key for the patient portal |
| `WCG_PATIENT_PORTAL_URL` | `http://localhost:8001` (used in activation links) |
| `WCG_DEMO_MODE` | `1`: activation links are shown on screen. **Set `0` in production.** |
| `WCG_AI_SUMMARY` | `0`. Set `1` (with `ANTHROPIC_API_KEY`) for Claude-written summaries |
| `WCG_AI_MODEL` | `claude-opus-5-5` |
| `WCG_SEED_PASSWORD` | `Portal@2026` |
| `WCG_SEED_DEMO` | `1` |
| `WCG_INTAKE_API_KEY` | empty, so intake is open |
| `WCG_DATA_DIR` | `./data` (uploaded files) |
| `WCG_MAX_UPLOAD_MB` | `50`. Largest single uploaded file; matches the website's per-file limit |
| `WCG_ENV` | `development`. Set `production` to enforce safe settings (see [SECURITY.md](SECURITY.md)) |
| `WCG_COOKIE_SECURE` | `1` in production. Cookies are sent over HTTPS only |
| `WCG_ALLOWED_HOSTS` | `*`. In production, list the host names, comma separated |
| `WCG_MIGRATION_DATABASE_URL` | empty. Owner connection for migrations when the app runs as `wcg_app` |
| `WCG_SESSION_IDLE_MINUTES` / `WCG_SESSION_MAX_HOURS` | `30` / `12` (staff) |
| `WCG_LOCKOUT_THRESHOLD` / `WCG_LOCKOUT_MINUTES` | `5` / `15` |
| `WCG_STAFF_MIN_PASSWORD` | `12` |
| `WCG_ACTIVATION_TTL_HOURS` | `72` |
| `WCG_PUBLIC_FORM` | `1` in development, `0` in production (the `/enquire` test form) |
| `WCG_API_DOCS` | `1` in development, `0` in production (`/docs`) |

Settings are read from the environment first, then from `.env`. The `POSTGRES_*` values in `.env` configure
the Docker database. PostgreSQL listens on host port **5433**, so it never clashes with a PostgreSQL
already installed on the machine.

## Database and migrations

The schema is managed by Alembic (`migrations/`). The admin portal runs `alembic upgrade head` on startup.
After changing `app/models.py`:

```powershell
.\.venv\Scripts\alembic revision --autogenerate -m "describe the change"
.\.venv\Scripts\alembic upgrade head
```

Review each generated file before committing it. To apply migrations without starting the app, run
`.\.venv\Scripts\python -m app.migrate`.

To move data from the earlier SQLite version into an empty PostgreSQL database, keeping every id, run
`.\.venv\Scripts\python scripts\sqlite_to_postgres.py data\wcg.db`.

To reset to fresh demo data, run `docker compose down -v` and then `docker compose up -d db`, and restart
the admin portal.

## Tests

```powershell
.\.venv\Scripts\python -m pytest -q
```

The tests run against the `wcg_test` PostgreSQL database, so the database container must be running.
Twenty end-to-end tests drive both apps over HTTP. They cover:
- the full 12-step journey
- unsuitable cases and requests for more information
- no reply (closed as lost) and SLA escalation
- returning patients, cases on hold, role-based access, and the JSON API
- patient activation and tracking, uploads and messages, choosing / changing / declining options
- pausing, withdrawing and paid consultations
- direct registration and returning enquiries
- destination changes and quote expiry, hospital pricing placeholders
- cross-site request blocking, reports, and the AI summary (with a fake client)

Three tests in `tests/test_payments.py` cover the deposit after choosing a hospital, consultation and
invoice payments, the billing page, receipts, other patients' items, and paying twice.

Fourteen more tests in `tests/test_security.py` cover:
- security headers, account lockout and IP throttling
- the password policy, open redirects, and session timeouts and revocation
- upload checks, oversized requests, and activation link expiry
- the intake key, the append-only audit log, and the production config guard

## Production notes

**Security:** read [SECURITY.md](SECURITY.md). It describes every control and the production checklist.
With `WCG_ENV=production`, both apps refuse to start until the settings are safe.

- Use a managed PostgreSQL (backups, point-in-time recovery) and a strong password. Run migrations as a
  release step if you run more than one app instance.
- Set `WCG_DEMO_MODE=0`, strong `WCG_SECRET_KEY` and `WCG_PATIENT_SECRET_KEY` values, and the real
  `WCG_PATIENT_PORTAL_URL`.
- Uploaded files go to `data/uploads`. Put them in encrypted storage, such as S3 with SSE, for real patient
  data.
- Serve both apps over HTTPS only. Form posts from other sites are rejected (an Origin check in
  `app/csrf.py`). The public intake API is exempt because the website calls it from its own domain.
- Patient notifications, activation links and reset links are recorded in the communication log. Connect
  `services.message_patient` and `services.send_activation` to your email, SMS or WhatsApp provider.
  Messages stay generic and never carry medical details.
- The patient portal is a demo of the patient side. On the live website, reuse `app/patient_actions.py`
  (the business rules) behind the website's own pages.
