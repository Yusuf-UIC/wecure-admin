# Security

This page covers:
- what protects the two portals and their database
- how to switch everything on for production
- what still belongs to your infrastructure

The local demo keeps working exactly as before. The strict settings switch on with `WCG_ENV=production`.

## What is in place

### Sign-in and sessions (admin portal and patient portal)

| Control | Detail |
|---|---|
| Password storage | PBKDF2-HMAC-SHA256 at 600,000 iterations (the current OWASP figure), with a random salt per password. Older hashes are upgraded automatically at the next sign-in. |
| Account lockout | 5 wrong passwords lock the account for 15 minutes. The message stays generic, so nobody learns whether an account exists. Saving the user on **Users** unlocks it. |
| IP throttling | 20 failed staff sign-ins (10 for patients) from one address within 15 minutes pause sign-ins from that address. |
| Timing | Unknown emails take as long to reject as wrong passwords, so response times reveal nothing. |
| Password policy | Staff need at least 12 characters, patients at least 8. Common passwords, passwords based on them (`Password123!`) and passwords containing the email name are refused. Existing passwords keep working. |
| Session timeouts | Staff sessions end after 30 minutes idle or 12 hours in total. Patient sessions end after 30 minutes idle or 4 hours. |
| Session revocation | Changing a password ends every other session for that account. Deactivating a staff user ends their sessions at once. |
| Session fixation | A new session is issued at every sign-in. |
| Cookies | Signed, `HttpOnly`, `SameSite=Lax`. In production they are also `Secure` and named with the `__Host-` prefix, so they only travel over HTTPS and cannot be overwritten by a subdomain. |
| Patient links | Activation and reset links carry 192 random bits, expire after 72 hours, and work once. Invalid-link guessing is throttled per IP. |
| Email bombing | Registration and "forgot password" are limited to 5 per IP per 15 minutes. |
| Security log | The audit log records sign-ins, failures, lockouts, throttling, logouts and password changes, each with the client IP. |

### Requests and pages

| Control | Detail |
|---|---|
| Cross-site forgery | `SameSite` cookies plus an Origin/Referer check on every POST (`app/csrf.py`). In production a cookie-bearing POST with no origin at all is refused too. |
| Content Security Policy | Scripts only from the portal itself: no inline script, no `eval`, no plugins, no framing (`frame-ancestors 'none'`), and forms post only to the portal. |
| Other headers | `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin` (activation tokens never leak to other sites), a `Permissions-Policy` that turns off camera, microphone and location, plus `Cross-Origin-Opener-Policy` and `Cross-Origin-Resource-Policy`. HSTS is sent when served over HTTPS. |
| No caching of patient data | Every page is sent `Cache-Control: no-store`. |
| Host header | Only the host names in `WCG_ALLOWED_HOSTS` are answered. |
| Request size | Anything over the upload limit (`WCG_MAX_UPLOAD_MB`, default 50 MB, the same as the website's per-file limit) plus 1 MB is refused with 413 before it is read. |
| Open redirects | Sign-in `next=` targets and other in-app redirects must be same-site paths. |
| API docs | `/docs` and `/openapi.json` are off in production. |
| Error pages | Errors never show stack traces, and database errors never include query values (`hide_parameters`). |

### Uploaded documents

- **Accepted types:** PDF, images, DICOM, Word/Excel/ODT, RTF, text/CSV and ZIP.
- **Content check:** each file is checked by its first bytes, not just its name. A `.pdf` that is really HTML is refused.
- **Content type:** the type the browser claims is ignored. The file is stored and served with the type that matches what was checked.
- **Storage:** files are saved under a random name, with no part of the user's filename on disk. They are readable only by the app's own user (mode 600).
- **Downloads:** always served as attachments with `Content-Security-Policy: sandbox`. A file can never run as a page inside the portal.
- **Access:** the existing role rules decide who may download. Every download is audited.

### Patient payments

- **Amounts:** worked out on the server from the case: the deposit is a share of the chosen option (Settings), consultation fees and invoices come from finance. The browser never sends an amount.
- **Ownership and double payment:** a patient can only see and pay their own items. The case row is locked while paying, so two clicks cannot pay twice.
- **Record:** every online payment is audited with the client IP. Finance and the case owner are notified, and the patient gets a receipt.
- **Demo checkout:** `WCG_PAYMENTS=demo` takes no money and asks for no card details. Production refuses to start with it. Connect a hosted checkout (Stripe Checkout, Adyen or similar) in `app/billing.py`, and record payments from the gateway's signed webhook, so card data never reaches these servers (this keeps you at PCI DSS SAQ A).

### Public intake API (`POST /api/public/enquiries`)

- **Key:** `X-Intake-Key` is compared in constant time. It is mandatory in production.
- **Limits:** a per-IP rate limit, and maximum lengths on every field.
- **No account details:** the response never contains activation links or other account data.
- **Test form:** `/enquire` stands in for the website. It is switched off in production (`WCG_PUBLIC_FORM`). It now shows an activation link only in demo mode, and only for a brand-new patient. Before, typing an existing patient's email showed that patient's link.

### Database

| Control | Detail |
|---|---|
| Network | The Docker database listens on `127.0.0.1` only, so other machines on the network cannot reach it. |
| Authentication | New databases use SCRAM-SHA-256 password authentication. |
| No default passwords | `docker compose` refuses to start without `POSTGRES_PASSWORD`, `WCG_SECRET_KEY` and `WCG_PATIENT_SECRET_KEY` in `.env`. |
| Least privilege | `scripts/setup_db_roles.py` creates `wcg_app`, which can read and write rows only. It cannot create, alter or drop tables, and cannot change audit history. Migrations run with a separate owner connection (`WCG_MIGRATION_DATABASE_URL`). |
| Tamper-proof audit trail | A trigger rejects every `UPDATE`, `DELETE` and `TRUNCATE` on `audit_log`, whoever runs it. On top of that, the app role has no such rights. |
| Guard rails | A 60-second statement timeout and a 2-minute idle-in-transaction timeout, so one bad request cannot hold locks or connections. |
| SQL injection | All queries go through the SQLAlchemy ORM with bound parameters. |

### Containers

- **User:** apps run as an unprivileged user (uid 10001). The code is root-owned and read-only to it.
- **Filesystem and privileges:** read-only root filesystem, every Linux capability dropped, `no-new-privileges`.
- **Ports:** published on `127.0.0.1` only.
- **Uvicorn:** `--no-server-header`. `--proxy-headers` makes the real client IP come from your TLS proxy.

### Production guard

With `WCG_ENV=production`, both apps **refuse to start** if any of these are true:
- a secret is a demo value or shorter than 32 characters
- demo mode or demo seeding is on, or the seed password is the demo one
- the intake key is missing
- cookies are not `Secure`
- `WCG_ALLOWED_HOSTS` is `*`
- the patient portal URL is not `https://`
- the database password is the development password
- the demo payment checkout is on

## Going to production

1. **Generate secrets.** Generate a separate value for each key:
   ```powershell
   python -c "import secrets; print(secrets.token_urlsafe(48))"
   ```
2. **Set the environment.** Use a secrets manager, not a committed file:
   ```
   WCG_ENV=production
   WCG_SECRET_KEY=<random>
   WCG_PATIENT_SECRET_KEY=<another random>
   WCG_INTAKE_API_KEY=<random, shared only with the website server>
   WCG_ALLOWED_HOSTS=admin.wecureglobal.com,patients.wecureglobal.com
   WCG_PATIENT_PORTAL_URL=https://patients.wecureglobal.com
   WCG_DEMO_MODE=0
   WCG_SEED_DEMO=0
   WCG_SEED_PASSWORD=<random; only used if the users table is empty>
   WCG_MIGRATION_DATABASE_URL=postgresql+psycopg://<owner>:<pw>@<db-host>/wcg?sslmode=require
   WCG_DATABASE_URL=postgresql+psycopg://wcg_app:<pw>@<db-host>/wcg?sslmode=require
   FORWARDED_ALLOW_IPS=<address of your load balancer>
   ```
3. **Create the database role:**
   ```powershell
   $env:WCG_APP_DB_PASSWORD="<random>"; .venv\Scripts\python -m scripts.setup_db_roles
   ```
4. **Create real staff accounts.** Then deactivate any seeded ones. The script asks for the password, so it never lands in shell history:
   ```powershell
   .venv\Scripts\python -m scripts.create_admin admin@wecureglobal.com "Full Name"
   ```
5. **Put HTTPS in front.** Use nginx, Caddy, or a cloud load balancer, with TLS 1.2 or later and HTTP redirected to HTTPS. Only the proxy should reach ports 8000/8001.
6. **Have the website call the intake API** from its server with the `X-Intake-Key` header.

## What your infrastructure still has to provide

- **Single sign-on and MFA for staff.** For example Microsoft Entra ID, Okta or Google Workspace, in front of the admin portal or through an identity-aware proxy. This is how large companies protect internal tools, and it adds MFA and central offboarding.
- **A private network for the admin portal.** VPN or zero-trust access, so it is not on the open internet at all.
- **A managed PostgreSQL.** It should provide encryption at rest, TLS, automated backups with point-in-time recovery, and no public IP.
- **Encrypted file storage for uploads.** For example S3 with SSE-KMS or Azure Blob with customer-managed keys, plus malware scanning (ClamAV or the cloud provider's scanner).
- **WAF and rate limits at the edge.** The in-app limits are per process.
- **Central logging and alerting.** Ship the app logs and `audit_log` to your SIEM. Alert on `login_locked`, `login_throttled` and bursts of `document_downloaded`.
- **Patching.** Run `pip-audit` and `docker scout` (or similar) in CI, and rebuild images regularly.
- **Compliance review.** Consult your data-protection officer before going live: health data means HIPAA, GDPR or local equivalents. If `WCG_AI_SUMMARY=1` is used, that review must include the AI summary.

## Reporting a vulnerability

Email the WCG security contact. Don't open a public issue.
