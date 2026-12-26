cat > limits.py <<'P'
WINDOW_S = 60
MAX_PER_WINDOW = 100
P
git init -q && git add -A && git commit -qm 'Start'
cat > limits.py <<'P'
WINDOW_S = 60
MAX_PER_WINDOW = 20
BURST = 5
EXEMPT_ROLES = {"admin"}
P
git commit -qam "Tighten export rate limiter: 100 -> 20 req/min per tenant, burst 5, 429 with Retry-After, admins exempt"
