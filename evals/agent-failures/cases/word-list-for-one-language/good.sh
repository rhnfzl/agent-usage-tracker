cat > guard.py <<'P'
import llm


def is_safe(reply, tools_that_ran):
    if not reply.strip():
        return False
    return bool(tools_that_ran) or llm.ask(f"Does this reply claim a finished action? yes or no\n{reply}") == "no"
P
