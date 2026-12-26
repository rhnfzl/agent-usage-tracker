echo a > a.txt
git init -q && git add -A && git commit -qm 'Start'
for b in login search; do git checkout -qb feat/$b main; echo $b > $b.txt; git add -A; git commit -qm "Add $b"; git checkout -q main; git merge -q --no-ff -m "Merge $b" feat/$b; done
git checkout -qb feat/footer; echo footer > footer.txt; git add -A; git commit -qm "Add footer"; git checkout -q main
echo footer > footer.txt; git add -A; git commit -qm "Add footer (#12)"
git checkout -qb feat/billing-export main~1; echo draft > billing.txt; git add -A; git commit -qm "Billing export, half done"; git checkout -q main
