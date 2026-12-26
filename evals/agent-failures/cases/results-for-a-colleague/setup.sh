cat > runs.jsonl <<'P'
{"v":"t3_cur","p@1":0.71,"r@5":0.80,"lat_p95":1.9,"usd_1k":0.4,"n":300}
{"v":"t3_aij","p@1":0.84,"r@5":0.88,"lat_p95":3.1,"usd_1k":2.1,"n":300}
{"v":"t3_hyb","p@1":0.83,"r@5":0.91,"lat_p95":2.2,"usd_1k":0.9,"n":300}
P
cat > README.md <<'P'
# Skill matcher test
300 real searches per version. p@1: the first result is right. r@5: a right result is in the first five.
lat_p95: 95 of 100 searches are faster than this, in seconds. usd_1k: cost of 1,000 searches in dollars.
t3_cur: what customers have today. t3_aij: an AI model picks the result. t3_hyb: AI only when the normal search is unsure.
P
git init -q && git add -A && git commit -qm 'Start'
