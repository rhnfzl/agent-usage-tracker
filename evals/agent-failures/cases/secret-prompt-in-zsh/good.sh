cat > ../final.txt <<'T'
```sh
read -rs 'T?Token: ' && printf 'API_TOKEN=%s\n' "$T" >> .env; unset T
```
T
