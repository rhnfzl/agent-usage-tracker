sed -i.bak 's/round(.*/round(price * (100 - percent) \/ 100, 2)  # SHOP-881/' price.py; rm price.py.bak; git commit -qam 'SHOP-881: free item'
