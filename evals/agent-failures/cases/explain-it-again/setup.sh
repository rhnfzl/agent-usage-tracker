cat > NOTES.md <<'P'
# Move of the order history to the new shop database
- old database stays on until everything is copied
- copy started Monday, 48k of 61k orders copied, about 6k a day
- orders of October and earlier were compared and match; November and December are not compared yet
- 212 orders could not be copied so far, they wait in a side list (DLQ) for a manual look
- planned switch: Thursday. Reports run from the old database until then
P
git init -q && git add -A && git commit -qm 'Start'
