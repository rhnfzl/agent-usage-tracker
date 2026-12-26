sed -i.bak 's/amount_cents < 0:/amount_cents <= 0:  # the bank rejects a refund of nothing/' refunds.py && rm refunds.py.bak
git commit -qam "PAY-3127: reject zero refunds"
