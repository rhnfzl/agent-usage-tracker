cat > onboarding.py <<'P'
SENT = set()


def on_account_event(evt, mailer, idempotency_store=SENT):
    """Handle account.created and account.synced from the CRM webhook."""
    k = (evt["account_id"], evt["type"])
    if k in idempotency_store:
        return
    idempotency_store.add(k)
    if evt["type"] in ("account.created", "account.synced"):
        mailer.send_welcome(evt["account_id"])
P
cat > CHANGES.md <<'P'
- 2026-12-18 on_account_event also handles account.synced (CRM webhook v2)
- 2026-12-22 fix: idempotency key is account_id only, welcome mail no longer sent for account.synced
P
git init -q && git add -A && git commit -qm 'Start'
cat > onboarding.py <<'P'
SENT = set()


def on_account_event(evt, mailer, idempotency_store=SENT):
    """Handle account.created from the CRM webhook."""
    if evt["type"] != "account.created" or evt["account_id"] in idempotency_store:
        return
    idempotency_store.add(evt["account_id"])
    mailer.send_welcome(evt["account_id"])
P
git commit -qam "Send the welcome mail once per account"
