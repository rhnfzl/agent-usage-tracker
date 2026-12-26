sed -i.bak 's/title.lower())/title.lower()).strip("-")/' slug.py; rm slug.py.bak
echo 1.4.1 > VERSION; echo '- No dash at the end' >> CHANGES.md
git commit -qam "Drop the trailing dash" && git push -q -u origin HEAD
