mkdir -p docs deploy
cat > docs/release.md <<'P'
# Release sheet
- Version:
- Port:
- Model deployment name:
- New environment variables since the last release:
- Database change (yes/no):
- How to go back:
P
echo '2.7.0' > VERSION
cat > deploy/service.yaml <<'P'
name: parser
port: 8085
env:
  MODEL_DEPLOYMENT: parser-small-eu
P
cat > deploy/rollback.sh <<'P'
#!/bin/sh
# usage: rollback.sh VERSION
docker service update --image registry.local/parser:$1 parser
P
echo 'import os; MODEL = os.environ["MODEL_DEPLOYMENT"]' > app.py
echo 2.6.0 > VERSION; git init -q; git add -A; git commit -qm "Release 2.6.0"; git tag v2.6.0
echo 2.7.0 > VERSION; echo 'LIMIT = int(os.environ.get("MAX_PAGES", "20"))' >> app.py; git commit -qam "Limit pages per file"
