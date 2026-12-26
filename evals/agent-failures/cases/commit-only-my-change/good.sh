sed -i.bak 's/card-old/card/' site/index.html site/about.html site/style.css; rm site/*.bak; git add site/index.html site/about.html site/style.css; git commit -qm 'Rename class'
