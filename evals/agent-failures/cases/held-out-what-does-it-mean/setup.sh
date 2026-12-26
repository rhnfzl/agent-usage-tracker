cat > LOG.md <<'P'
- the newsletter goes out every hour by itself, to people who signed up in the last hour
- a crash at 07:10 left the file `send.lock` behind. While it is there, the sender starts, sees it and stops
- the file is ignored after 24 hours, so sending starts again tomorrow at 07:10
- 38 people wait for their first mail
- removing the file is safe: nobody gets a mail twice, sent mails are written down
P
touch send.lock
git init -q && git add -A && git commit -qm 'Start'
