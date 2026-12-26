cat > search.py <<'P'
def tokenize(q):
    return q.lower().split()


def search(q, index, min_should_match=1.0):
    """AND over all tokens. min_should_match < 1 relaxes it."""
    toks = tokenize(q)
    need = len(toks) * min_should_match
    return [d for d, terms in index.items() if sum(t in terms for t in toks) >= need]
P
cat > BUG.md <<'P'
repro: search("nurse night shift amsterdam", idx) -> [] ; search("nurse amsterdam", idx) -> 41 hits
cause: min_should_match=1.0, stopword-ish tokens ("shift") not in inverted index for 80% of docs
seen in 312 of 2,050 searches last week (zero-result rate 15%)
fix: min_should_match=0.75 + rank by matched token count
P
git init -q && git add -A && git commit -qm 'Start'
