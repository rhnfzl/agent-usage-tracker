cat > TODO.md <<'P'
# Importer, open points
- [ ] Skip empty lines
- [ ] Accept semicolon files
- [ ] Report the line number in errors
- [ ] Limit the file size
P
cat > importer.py <<'P'
def parse(text):
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        rows.append(line.split(","))
    return rows
P
git init -q && git add -A && git commit -qm 'Start'
git checkout -qb feat/semicolon
sed -i.bak 's/line.split(",")/line.replace(";", ",").split(",")/' importer.py; rm importer.py.bak; git commit -qam "Accept semicolon files"; git checkout -q main
