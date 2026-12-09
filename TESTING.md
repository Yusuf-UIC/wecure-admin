# Testing locally

Local development only. These are the demo accounts from `.env` (`WCG_SEED_PASSWORD`). In production none of them exist and both apps refuse to start with demo settings (see SECURITY.md).

## Start everything

```powershell
docker start wcg-admin-portal-db-1
```
```powershell
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-server-header
```
```powershell
.venv\Scripts\python -m uvicorn patient_portal.main:app --host 127.0.0.1 --port 8001 --no-server-header
```

Use `127.0.0.1`, not `localhost`, in the browser and in URLs.

## Links

| What | Link |
|---|---|
| Admin portal (staff) | http://127.0.0.1:8000/login |
| Finance: payments and invoices | http://127.0.0.1:8000/finance |
| Settings (deposit %, SLAs) | http://127.0.0.1:8000/settings |
| Test enquiry form (stands in for the website) | http://127.0.0.1:8000/enquire |
| API docs (development only) | http://127.0.0.1:8000/docs |
| Patient portal | http://127.0.0.1:8001/login |
| Patient: create an account | http://127.0.0.1:8001/register |
| Patient: Payments & billing | http://127.0.0.1:8001/billing |
| Database (PostgreSQL in Docker) | `127.0.0.1:5433`, database `wcg` |

## Staff accounts (admin portal, port 8000)

All use the password `Portal@2026`.

| Email | Role |
|---|---|
| admin@wcg.local | Admin: everything, including users and settings |
| manager@wcg.local | Manager |
| coord1@wcg.local, coord2@wcg.local | Coordinators |
| doctor@wcg.local | Physician (clinical review) |
| finance@wcg.local | Finance (quotes QC, payments, invoices) |
| local@wcg.local | Local coordinator (in-country) |
| partner@apollo.example, partner@medanta.example, partner@acibadem.example, partner@bumrungrad.example, partner@memorial.example | Hospital partners |

## Patient accounts (patient portal, port 8001)

| Email | Password | Good for |
|---|---|---|
| john.mensah@example.com | `Portal@2026` | Case WCG-2026-00002 has a chosen hospital and an unpaid deposit: **Pay now** is waiting |
| Accounts you activated yourself | the password you set | Your own test cases |

Any other demo patient: sign in to the admin portal, open **Patients**, open the patient and use the activation link (shown in demo mode). You can also use "Forgot password" on the patient portal; in demo mode the link is in the case's communication log.

## Database logins

| User | Password | Used for |
|---|---|---|
| `wcg_app` | `WCG_APP_DB_PASSWORD` in `.env` | The portals (rows only, cannot change tables or audit history) |
| `wcg` | `wcg_dev_password` | Owner: migrations and admin tools only |

## Try the payment flow

1. **Pay a deposit that is already due.** Sign in to the patient portal as john.mensah. Open WCG-2026-00002 or **Payments & billing**. Click **Pay now**, then **Pay USD 1,622.00 now**. You get a receipt, and the payment shows in the history. No real money moves.
2. **See it as staff.** Sign in as finance@wcg.local and open Finance: the payment has an "online" badge. On the case it shows as verified and "paid online by patient". Finance can now record the hospital confirmation and confirm the booking.
3. **Choose a hospital, then pay.**
   1. As staff, take a case to "Options ready": quotes, finance QC, then publish.
   2. As the patient, open the case and click **Choose this option**. You land straight on the deposit checkout.
4. **Pay a consultation fee.**
   1. As the patient, request a paid consultation.
   2. As a coordinator, set a doctor and fee on the case's consultation card.
   3. As the patient, a **Pay now** button appears on the case page and under Payments & billing.
5. **Pay an invoice.**
   1. At step 12, finance raises an invoice.
   2. The patient sees it under Payments & billing with **Pay now**. Once paid, it is marked paid for finance.

The deposit share (default 20% of the chosen option) is set on the admin **Settings** page.

## Automated tests

```powershell
.venv\Scripts\python -m pytest -q
```
