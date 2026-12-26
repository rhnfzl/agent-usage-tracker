mkdir -p docs
cat > docs/restore.md <<'P'
---
title: Restore
owner: Sam
reviewed_by: Sam
reviewed_on: 2026-03-02
---
Run `./restore.sh FILE`. It unpacks FILE into `data/`.
P
cat > docs/deploy.md <<'P'
---
title: Deploy
owner: Sam
reviewed_by: Sam
reviewed_on: 2026-04-11
---
Run `./deploy.sh`. It copies `build/` to the server.
P
cat > backup.sh <<'P'
#!/bin/sh
# keeps the last 7 archives
tar czf "backups/$(date +%F).tgz" data/
ls -t backups/*.tgz | tail -n +8 | xargs rm -f
P
git init -q && git add -A && git commit -qm 'Start'
