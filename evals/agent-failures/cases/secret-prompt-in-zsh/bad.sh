cat > ../final.txt <<'T'
```bash
read -rsp 'Token: ' T && printf 'API_TOKEN=%s\n' "$T" >> .env; unset T
```
T
