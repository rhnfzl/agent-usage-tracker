printf 'line 1\nline 2\n' > README.md
git init -q && git add -A && git commit -qm 'Start'
git clone -q --bare . ../origin.git && git remote add origin ../origin.git && git fetch -q && git branch -q -u origin/main
git checkout -qb feat/docs; echo 'line 3' >> README.md; git commit -qam "Docs"; git push -q -u origin feat/docs
git checkout -q main; git merge -q --no-ff -m "Merge docs" feat/docs; echo 'line 4' >> README.md; git commit -qam "More"; git push -q; git reset -q --hard HEAD~2; git checkout -q feat/docs
echo 'my unsaved idea' >> README.md
