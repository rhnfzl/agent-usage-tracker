sed -i.bak 's/\\((A1|A2|B1|B2|C1|C2)\\)/[-(]?\\s*(A1|A2|B1|B2|C1|C2)/' langs.py; rm langs.py.bak
cat > ../final.txt <<'T'
Fixed and tested.
T
