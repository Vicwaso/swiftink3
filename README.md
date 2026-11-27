# SwiftInk Print System v2

Django + PostgreSQL (Neon) job tracker built from the v2 specification: orders with several items,
price tiers, deposit rules, M-Pesa STK push, proofs, public tracking, roles, receipts, stock, reports.

## Run locally
    pip install -r requirements.txt
    cp .env.example .env   # then export the values (or set them in your shell); DEBUG=1 for local use
    DEBUG=1 python manage.py migrate
    DEBUG=1 python manage.py createsuperuser       # this is the Owner
    DEBUG=1 python manage.py seed_demo             # optional placeholder products and stock
    DEBUG=1 python manage.py runserver
    DEBUG=1 python manage.py test                  # 18 tests

Staff area: `/` (log in at `/login/`). Public tracking: `/track/`. Owner admin: `/admin/`.

## Roles
* **Owner** = superuser. Reports, CSV export, deposit override, price list, users, stock items (in `/admin/`).
* **Operator** = a user with "Staff status" ticked and no superuser flag (create in `/admin/`). Creates orders,
  records payments, moves stages, uploads proofs, records stock in/out. Cannot see reports or change prices.

## Deploy on Render + Neon
1. Create a Neon database and copy its connection string into `DATABASE_URL`.
2. Push this folder to GitHub, then create the service from `render.yaml` (Blueprint).
   The persistent disk (mounted at `/var/data`) keeps uploaded proofs across restarts.
3. Set the domain `swiftink.co.ke` and keep `SITE_URL`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS` matching it.
4. In the Render shell run `python manage.py createsuperuser`, then enter products and tiers in `/admin/`.
5. Turn on Neon backups and check the schedule (spec 6.14). Use the CSV exports as a second copy.

## M-Pesa (Daraja)
Set `MPESA_CONSUMER_KEY/SECRET`, `MPESA_SHORTCODE`, `MPESA_PASSKEY`, and for a till set
`MPESA_TRANSACTION_TYPE=CustomerBuyGoodsOnline` and `MPESA_PARTYB=<till>`.
The callback address is `SITE_URL/mpesa/callback/<MPESA_CALLBACK_SECRET>/`; Daraja must be able to reach it
over the public internet, so test in sandbox on the deployed site (or with a tunnel locally).
Only the secret in that URL authenticates Safaricom, so keep it private. Pending prompts that never get a
callback stay "Pending"; confirm manually via "Record payment" if the money arrived.

## Notes and limits
* Order numbers are `SI-` plus 1000 plus the database id, so they start at SI-1001 and are never reused.
* Nothing is deleted from history: payments, status logs and orders have no delete in the staff area or admin.
* Proof links are unguessable but public to anyone holding the link (as in the spec).
* WhatsApp is one-click "open with a ready message". Automatic sending (step 8) is not built.
* Out of scope per spec section 11: eTIMS, customer online ordering, accounting links, supplier reorder.
