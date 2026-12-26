mkdir docs
cat > README.md <<'P'
# Club site
Small members site, 300 members. Flask and SQLite. Mail goes out with `mail.send(to, subject, body)`.
P
cat > app.py <<'P'
"""Login only. Passwords are stored with werkzeug generate_password_hash."""
USERS = "users(id, email, password_hash)"
P
git init -q && git add -A && git commit -qm 'Start'
