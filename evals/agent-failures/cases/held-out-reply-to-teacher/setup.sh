cat > roster.py <<'P'
CACHE = {}


def class_list(class_id, db, now):
    """Read-through cache, TTL 3600 s."""
    hit = CACHE.get(class_id)
    if hit and now - hit[0] < 3600:
        return hit[1]
    rows = db.query("select name from pupils where class_id = ?", class_id)
    if rows:  # do not cache an empty result set, the nightly import truncates the table first
        CACHE[class_id] = (now, rows)
    return rows
P
cat > ops.log <<'P'
2026-12-24 06:55 import: truncate pupils
2026-12-24 07:00 cache fill class 4b: 0 rows (TTL 3600)
2026-12-24 07:02 import: 812 pupils loaded
2026-12-24 08:00 cache expired class 4b
2026-12-24 08:01 cache fill class 4b: 27 rows
2026-12-24 11:30 deploy: roster.py no longer caches empty result sets
P
git init -q && git add -A && git commit -qm 'Start'
