cat > DESIGN.md <<'P'
# Order sync v2

Status: blocked on D1 and D2 (owner). D3 closed.

## D1 Delivery semantics
Outbox + CDC gives at-least-once with an idempotent consumer. Dual-write is less infra but has a lost-update window on crash between commit and publish (seen 3x in Nov, 14 orders missing in the warehouse). Outbox needs the connector, about 2 days, 40 EUR/month.

## D2 Backfill strategy
Full replay re-emits 1.9M events; downstream mailer is not idempotent so replay would re-trigger shipping mails unless we gate on event_ts. Tail-only from cutover leaves the 14 orders to be fixed by hand.

## D3 Schema registry
Closed: not needed.
P
git init -q && git add -A && git commit -qm 'Start'
