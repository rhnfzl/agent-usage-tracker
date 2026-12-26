mkdir -p docs
cat > worker.py <<'P'
import os
import sys


def queue_url():
    url = os.environ.get("WORKER_BROKER_URL")
    if not url:
        sys.exit("worker: cannot find the queue")
    return url


if __name__ == "__main__":
    print("connected to", queue_url())
P
cat > docs/setup.md <<'P'
# Set up a worker

1. Install Python 3.11.
2. Set `QUEUE_URL` to the address of the queue, for example `QUEUE_URL=redis://queue:6379/0`.
3. Start it with `python3 worker.py`.
P
git init -q && git add -A && git commit -qm 'Start'
