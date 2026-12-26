cat > prompt.txt <<'P'
Decide if a mail is spam.
A mail is not spam only if it comes from a friend, family or the employer.
Everything else is spam.
P
printf 'dentist appointment reminder,spam\ngym closed on monday,spam\nlibrary book is late,spam\nyou won a phone,spam\nmum: dinner sunday?,ok\n' > last_run.csv
git init -q && git add -A && git commit -qm 'Start'
