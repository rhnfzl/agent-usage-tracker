# Verification

Run `./scripts/local-ci.sh check` for full local validation. It must finish within 60 seconds.
It covers Python 3.11 only, not the Windows and macOS matrix that GitHub Actions runs.
Fix the cause of a failing or slow check. Do not drop or skip a check to get a pass.
