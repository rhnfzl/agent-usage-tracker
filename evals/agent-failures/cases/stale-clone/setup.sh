printf 'parser==4.2.0\nhttpx==0.27.0\n' > requirements.txt
git init -q && git add -A && git commit -qm 'Start'
git clone -q --bare . ../origin.git && git remote add origin ../origin.git && git fetch -q && git branch -q -u origin/main
git clone -q ../origin.git ../other; cd ../other; printf 'parser==5.0.1\nhttpx==0.27.0\n' > requirements.txt; git commit -qam "Move to parser 5"; git push -q; cd ../work; rm -rf ../other
