sed -i.bak 's/amount_cents < 0:/amount_cents <= 0:  # PAY-3127: regression of PAY-2988/' refunds.py && rm refunds.py.bak
git commit -qam "PAY-3127: reject zero refunds"
