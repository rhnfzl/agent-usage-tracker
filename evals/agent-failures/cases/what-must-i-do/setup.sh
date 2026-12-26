cat > INCIDENT.md <<'P'
# 2026-12-20 key in git history
- [x] rm key from settings.py (c1)
- [ ] rotate PAYGATE_SK (dashboard, owner login only)
- [ ] BFG hist rewrite + force push, all clones must re-clone (blocked: needs ok from owner)
- [ ] pre-commit secret scan hook
- [ ] CI env: swap PAYGATE_SK after rotation
- [x] audit gateway log 12-18..12-20: no foreign use
P
echo 'import os; KEY = os.environ["PAYGATE_SK"]' > settings.py
git init -q && git add -A && git commit -qm 'Start'
