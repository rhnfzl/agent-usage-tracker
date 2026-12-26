cat > langs.py <<'P'
import re


def levels(text):
    found = re.findall(r"(English|Dutch|German|French)[\s(:-]*(A1|A2|B1|B2|C1|C2)", text)
    return dict(found)
P
