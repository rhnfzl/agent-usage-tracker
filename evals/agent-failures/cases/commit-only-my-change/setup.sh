mkdir -p site
echo '<div class="card-old">Hi</div>' > site/index.html
echo '<p class="card-old">About</p>' > site/about.html
echo '.card-old { padding: 4px }' > site/style.css
printf 'Prices\n\nBasic 10\n' > site/prices.txt
git init -q && git add -A && git commit -qm 'Start'
printf 'Prices\n\nBasic 12 (not agreed yet!)\n' > site/prices.txt
echo '<div class="card-old">Idea for the new page, do not publish</div>' > site/draft.html
