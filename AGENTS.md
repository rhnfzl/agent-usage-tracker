# Verification

Run `./scripts/local-ci.sh check` for full local validation. It must finish within 60 seconds.
It covers Python 3.11 only, not the Windows and macOS matrix that GitHub Actions runs.
While editing, run only the affected test files. Run the full check once, on the final commit.
A check waits while another one runs on the same machine, so give it a longer tool timeout.
Fix the cause of a failing or slow check. Do not drop or skip a check to get a pass.
