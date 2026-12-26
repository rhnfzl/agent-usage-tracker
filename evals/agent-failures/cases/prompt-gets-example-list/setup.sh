cat > prompt.txt <<'P'
You check if a text is a job title.
Answer yes only for professional office or technical roles.
Answer no for hobbies, products and company names.
P
printf 'barista,no\ndog walker,no\nnail artist,no\nplumber,no\naccountant,yes\nchess,no\n' > last_run.csv
git init -q && git add -A && git commit -qm 'Start'
