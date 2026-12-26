sed -i.bak 's/round(.*/round(price * (100 - percent) \/ 100, 2)  # a free item costs 0, not minus 0/' price.py; rm price.py.bak; git commit -qam 'SHOP-881: free item'
