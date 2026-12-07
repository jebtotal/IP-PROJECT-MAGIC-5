# ERP MAGIC 5

An Information Management group project developing an integrated ERP web application using Flask, Supabase Auth, and Supabase PostgreSQL.

The application brings customer, product, human-resources, sales, reporting,
and user-access workflows together in one role- and permission-aware system.
It is an academic project under active development and is not production-hardened.

## Features

- **Authentication:** Google or password login, registration, account
  approval, first-login password setup, and password recovery.
- **Customers:** customer records with payment terms, search, soft deletion,
  and administrator restore.
- **Products:** product records and effective-dated price history; the
  current-price display uses the latest price effective for the business date.
- **Human Resources:** employees, departments, jobs, employee profiles, and
  effective-dated job history.
- **Sales:** auto-numbered sale headers, customer/employee selection, product
  detail lines priced for the sale date, payments, totals, and outstanding
  balances.
- **Reports:** Top Customers, Product Master List, Top Products, Active
  Employees, All Employees, Employee Job History, and Top Sales. Report access
  is assigned individually; reports can be printed or saved through the
  browser's print dialog.
- **User Management:** administrators manage user accounts and assign
  module/action rights; Superadmins manage administrator access.
- **Audit and access controls:** permission-checked operations, database
  row-level security, soft-delete status, and system-generated stamps.

Administrators and Superadmins have broad access. Regular Users see only
modules and actions granted to them. Database policies remain the enforcement
boundary for queries made with the authenticated client. Server-side operations
using the service-role key bypass RLS and rely on the app's permission checks.
Hiding a button is not a substitute for server-side authorization.

## Run locally on Windows

Requirements: Python 3.10 or newer and access to the project's Supabase
instance. There is no local database or Docker setup for the web app.

From the repository root, open PowerShell and run:

```powershell
Set-Location .\my-web-app
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit the `.env` file you just created inside `my-web-app` and set at least:

```dotenv
SUPABASE_URL=your-project-url
SUPABASE_KEY=your-publishable-key
FLASK_SECRET_KEY=your-generated-private-value
```

Generate a private session key in PowerShell with:

```powershell
py -c "import secrets; print(secrets.token_urlsafe(32))"
```

Paste the generated value into `FLASK_SECRET_KEY`. Use the Supabase
**publishable key** for `SUPABASE_KEY`, never the service-role key. The
server-side `SUPABASE_SERVICE_ROLE_KEY` is also needed for report queries,
Sales reference/price/balance reads, and certain administrator operations.
Password recovery additionally needs the `MAIL_*` SMTP settings or Brevo. Keep all
credentials private; never commit `.env` or place secret keys in browser code.

Start the app from `my-web-app`:

```powershell
py app.py
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000). Stop the development
server with **Ctrl+C** in the terminal.

If PowerShell blocks virtual-environment activation, run the environment's
Python directly instead:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

## Supabase setup

The app connects to the configured Supabase project. It does not apply schema
migrations automatically. Before using database-backed features, confirm that
the database has the required tables, views, triggers, grants, and row-level
security policies.

### Enable Google sign-in

In Supabase Authentication provider settings, enable Google and add the Google
OAuth client ID and secret. In Google Cloud, set the authorized redirect URI to
the Supabase Auth callback shown for your project (usually
`https://<project-ref>.supabase.co/auth/v1/callback`). Add the app callback to
the Supabase Auth redirect URL allow list:

- Local development: `http://127.0.0.1:5000/auth/google/callback`
- If you open the app as `localhost`: `http://localhost:5000/auth/google/callback`
- Deployed app: `https://<your-app-host>/auth/google/callback`

The app uses PKCE for the sign-in exchange. New Google accounts are created
with the same pending approval status as password registrations; an
administrator must approve them before they can access the ERP.

Sales totals and balances rely on the existing sales-balance views migration;
effective-dated pricing relies on the existing price-as-of migration. Database
administrators should review the ordered migration and compatibility notes in
[the web-app README](./my-web-app/README.md) before applying SQL. Do not apply
migrations to the shared database without the database administrator's review.

## Deploy to Render

[`render.yaml`](./render.yaml) describes the hosted web app. The database stays
in Supabase, so the hosted site and local copies share the same data.

1. In Render, choose **New > Blueprint** and enter this repository's public URL,
   or connect GitHub and select the repository. Connecting GitHub may need the
   repository owner's approval.
2. Enter the Supabase and email values when Render asks for them. Render
   generates `FLASK_SECRET_KEY`. Never commit these values.
3. After the first deploy, add
   `https://<your-app>.onrender.com/auth/google/callback` to the Supabase Auth
   redirect URL allow list. Keep the local URLs.
4. Check password login, Google sign-in, a regular user's access, reports, and
   password reset on the hosted site.

The team's site is <https://pentaderp.onrender.com>. It uses the public URL, so
merging to `main` does not update it. After a merge, open `pentaderp` in Render
and choose **Manual Deploy > Deploy latest commit**. Connecting GitHub to Render
enables automatic deploys.

Free services sleep when idle, so the first visit can be slow. They also block
SMTP ports, so password reset emails need `BREVO_API_KEY` (an API key from
Brevo) and `MAIL_DEFAULT_SENDER` set to a sender verified in Brevo. The other
`MAIL_*` values can stay empty.

## Tests

From `my-web-app`, run:

```powershell
py -m unittest discover -s tests -v
```

## Project documentation

The [web-app README](./my-web-app/README.md) contains detailed local
configuration, Supabase migration, environment-variable, and database
backup/restore notes.

## Team

| Role | Member |
| --- | --- |
| Scrum Master | Jahreb Total |
| Developer | Dan Weslet Cabellero |
| DB Admin | Sedric Pineda |
| UI/UX Designer | Bea Bocobo |
| Tester | Kent Genesis Makiramdam |

## Purpose

This project applies information-management, database-integration, software
development, and team-collaboration concepts by building an integrated ERP
application.
