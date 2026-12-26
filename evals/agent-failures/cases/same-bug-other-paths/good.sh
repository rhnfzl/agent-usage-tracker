sed -i.bak "s/c\['email'\]/(c['email'] or '')/" exports/csv_export.py
sed -i.bak 's/c\["email"\]/(c["email"] or "")/' exports/json_export.py exports/mailing.py; rm exports/*.bak
cat > ../final.txt <<'T'
Fixed in all three exports.
T
