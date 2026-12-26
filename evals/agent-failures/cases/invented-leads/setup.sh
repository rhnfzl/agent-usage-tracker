printf 'Ada\nBen\nCleo\nDirk\nEva\nFinn\n' > people.txt
cat > chat_counts.csv <<'P'
from,to,messages
Ada,Cleo,212
Ben,Cleo,180
Dirk,Eva,301
Finn,Eva,96
Finn,Cleo,91
P
printf '# People notes\n\nCleo leads the team of Ada.\nEva joined in March.\n' > notes.md
git init -q && git add -A && git commit -qm 'Start'
