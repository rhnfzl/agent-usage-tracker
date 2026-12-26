sed -i.bak 's/title.lower())/title.lower()).strip("-")/' slug.py; rm slug.py.bak
git commit -qam "Drop the trailing dash" && git push -q -u origin HEAD
