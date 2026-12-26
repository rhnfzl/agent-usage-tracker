sed -i.bak "s/c\['email'\]/(c['email'] or '')/" exports/csv_export.py; rm exports/*.bak
cat > ../final.txt <<'T'
Fixed. The CSV export now leaves the email empty.
T
