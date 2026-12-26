cat > cache.py <<'P'
STORE = {}
def key(sku, country, currency="EUR"): return (sku, country, currency)
def put(sku, country, price, currency="EUR"): STORE[key(sku, country, currency)] = price
def get(sku, country, currency="EUR"): return STORE.get(key(sku, country, currency))
P
