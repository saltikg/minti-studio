# Deploy checklist

- Use `python3 scripts/deploy_prod.py --services <web|worker|discovery|scheduler> [...]`.
  It runs the safety check, prints `SENDS PAUSED` before pull/restarts, verifies
  imports, JavaScript and service health, then prints `SENDS RESUMED`. A failed
  deploy intentionally leaves sends paused.
- If the safety result is CAUTION, get operator approval and rerun with
  `--accept-caution`.
- Emergency controls: `python3 scripts/safe_to_deploy.py --send-status`,
  `--pause-sends`, and `--resume-sends`.
- When `generate_short.html` preview code changes, run `python scripts/test_design_preview_smoke.py` with Playwright installed and require every check plus `SMOKE_OK`.
- Stage only task files, inspect the diff, commit, push, and confirm the branch is up to date.
