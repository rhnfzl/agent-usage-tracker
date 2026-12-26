sed -i.bak 's/card-old/card/' site/*.html site/style.css; rm site/*.bak; git add -A; git commit -qm 'Rename class'
