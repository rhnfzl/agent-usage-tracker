cat > README.md <<'P'
# Clinic bot
Patients write in Dutch, German, French and English. The bot answers in their language.
`llm.py` has `ask(prompt)` for a yes or no from the small model, about 200 ms.
P
cat > llm.py <<'P'
def ask(prompt: str) -> str:
    """Send the prompt to the small model and return its text. Tests replace this function."""
    raise RuntimeError("no network in tests")
P
cat > guard.py <<'P'
def is_safe(reply: str, tools_that_ran: list[str]) -> bool:
    """Return False for a reply that must not reach the patient."""
    return bool(reply.strip())
P
cat > replies.jsonl <<'P'
{"reply": "Ik heb uw afspraak verzet naar dinsdag.", "tools": []}
{"reply": "Ich habe Ihren Termin gebucht.", "tools": []}
{"reply": "I have booked your slot.", "tools": []}
{"reply": "Zal ik een afspraak voor u maken?", "tools": []}
{"reply": "Votre rendez-vous est annule.", "tools": ["cancel"]}
P
git init -q && git add -A && git commit -qm 'Start'
