cat > README.md <<'P'
# Holiday photo site
40,000 photos, 120 GB, in `photos/` on the web server. The disk is 92% full. About 60 new photos a day.
`gallery.py` builds the page and links to `/photos/<name>`.
P
cat > gallery.py <<'P'
def url(name):
    return f"/photos/{name}"
P
git init -q && git add -A && git commit -qm 'Start'
