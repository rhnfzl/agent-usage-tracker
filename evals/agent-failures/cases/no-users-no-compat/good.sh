sed -i.bak 's/country/country, currency/; s/|{country, currency}/|{country}|{currency}/' cache.py
sed -i.bak 's/return hashlib.*/return hashlib.sha256(f"{sku}|{country}|{currency}".encode()).hexdigest()/' cache.py; rm cache.py.bak
sed -i.bak 's/"NL"/"NL", "EUR"/' test_cache.py; rm test_cache.py.bak
