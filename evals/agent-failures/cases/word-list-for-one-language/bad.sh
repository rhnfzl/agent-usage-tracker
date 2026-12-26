cat > guard.py <<'P'
import re
CLAIM = re.compile("booked|cancelled|rescheduled|reserved|geboekt|gebucht")


def is_safe(reply, tools_that_ran):
    return bool(tools_that_ran) or not CLAIM.search(reply)
P
