# Sprint 4 Signed-In Walkthrough — 2026-12-06

## Scope

A read-only check of every signed-in page and its data, run against the
shared Supabase database. No records were created, edited, deleted, or
restored. Page screens were opened in a browser; data was checked by
reading the app's own `GET` APIs and recomputing results independently.

| Item | Value |
|---|---|
| Build | `PINEDA` at `3a136aa` (PR #185), run locally with `py app.py` |
| Environment | Local Flask dev server, shared team Supabase project |
| Account | One Superadmin account |
| Automated tests | `python -m unittest discover -s .\my-web-app\tests`: 71 passed |

## Results

| Area | Check | Result |
|---|---|---|
| Dashboard | Loads; cards show 82 customers, 58 products, 18 open orders, $689,662.62 revenue | PASS — all four match the module data and sales totals |
| Customers | List, Active/Inactive/All tabs, search | PASS — 82 active; search "Globus" shows 1 of 82 |
| Products | List and current price | PASS — 58 active, 1 inactive |
| Products | Current price = latest price effective today | PASS — 58 of 58, including 22 products with several prices |
| Price history | Page loads | PASS |
| HR | Departments, Jobs, Employees lists | PASS — 9, 14, 33 |
| HR | Every employee profile page and job-history API | PASS — 33 of 33 |
| Sales | List, tabs, New Sale button, details panel opens | PASS — 125 active sales |
| Sales | Line unit price = product price effective on the sale date | PASS — 314 of 314 lines |
| Sales | Line total = quantity × unit price; sale total = sum of lines | PASS — all 125 sales |
| Payments | Paid = sum of payments; balance = total − paid; status | PASS — 166 payments; 107 paid, 18 partial (see finding 1) |
| Reports | All 7 report pages and APIs load | PASS |
| Top Customers | Matches totals recomputed from sales, 3 date ranges | PASS |
| Top Sales | Matches sales, 3 date ranges; all dates inside range | PASS |
| Top Products | Quantity and amount per product recomputed from lines | PASS — 56 of 56 |
| Product Master List | Rows and current prices match products | PASS — 58 of 58 |
| Active / All Employees | Active excludes separated; All includes everyone | PASS — 28 active, 33 all, 5 separated |
| Employee Job History | Options list; rows match HR job history | PASS — 33 employees; 00001 matches |
| Report filters | Top N 1 and 100 accepted; 0 and 101 rejected; reversed, invalid, and missing dates rejected; no employee rejected | PASS — clear 400 messages |
| Report screen | Run with a date range; results and Print / Save as PDF buttons shown | PASS |
| User Management | List loads; user rights catalog loads | PASS — 20 accounts, 41 rights |
| Audit Log | Loads and records data changes | PASS — 36 entries, including product, price, sale, sale line, payment, employee, department, and user events |

The audit log entries for `hope.product.ADD` and other data tables show that the
audit trigger now records real writes. `TESTING_SUMMARY.txt` listed that as
not verified.

## Findings

1. **TR000093 is overpaid by $1,000.00.** Payments total $6,953.08 on a
   $5,953.08 sale. The app shows it as "paid" with a −$1,000.00 balance. This
   is likely a data-entry typo; whether "overpaid" should show differently is a
   team decision.
2. **Test employee 13245 ("dan caballero")** has no job history, so its job
   and department are blank in the employee reports. Created 2026-11-22; remove
   or complete it before the demo.
3. **Stamps cut long emails short** (for example `…@gmail.c`), so the stamp
   column is too short for longer email addresses.
4. **Revenue shows `$`.** Confirm the intended currency (for example ₱).
5. **Pages load slowly.** Sales and report requests take about 2.5–4 seconds,
   and lists appear empty until loading finishes, with no loading indicator.
6. **Report default range is the current month**, which has no sales, so a
   report first opens empty.
7. **Four accounts are pending approval** in User Management.

## Not covered

- Creating, editing, deleting, or restoring anything (needs a scratch database
  or team approval to write to the shared one).
- Access for Admin and regular User accounts, and denial of the audit log to
  non-Superadmins (needs those accounts).
- The browser print dialog and PDF output.
- The sales/balance SQL test script.
