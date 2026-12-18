#!/home/ubuntu/apps/minti_studio/.venv/bin/python
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

try:
    from scripts.safe_to_deploy import _load_env_file, set_outreach_sends_paused
except ImportError:  # Direct execution from the scripts directory on production.
    from safe_to_deploy import _load_env_file, set_outreach_sends_paused


ROOT = Path(__file__).resolve().parents[1]
SERVICE_NAMES = {
    "web": "minti_studio.service",
    "worker": "minti_studio_worker.service",
    "discovery": "minti_studio_discovery_worker.service",
    "scheduler": "minti_studio_scheduler.service",
}


def _run(command: list[str], *, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=ROOT,
        check=False,
        text=True,
        capture_output=capture,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely deploy main while preventing outreach sends during restarts."
    )
    parser.add_argument(
        "--services",
        nargs="+",
        required=True,
        choices=sorted(SERVICE_NAMES),
        help="Services whose code changed and must be restarted.",
    )
    parser.add_argument(
        "--accept-caution",
        action="store_true",
        help="Proceed when safe_to_deploy reports CAUTION for recent web traffic.",
    )
    args = parser.parse_args(argv)

    safety = _run([sys.executable, str(ROOT / "scripts/safe_to_deploy.py")], capture=True)
    output = (safety.stdout or "") + (safety.stderr or "")
    print(output, end="")
    if safety.returncode != 0:
        return safety.returncode
    if "CAUTION" in output and not args.accept_caution:
        print("STOP — rerun with --accept-caution after the operator approves the brief outage.")
        return 3

    _load_env_file()
    set_outreach_sends_paused(True, actor="deploy_prod")
    print("SENDS PAUSED")

    services = [SERVICE_NAMES[name] for name in dict.fromkeys(args.services)]
    steps = [
        ["git", "pull", "--ff-only", "origin", "main"],
        [sys.executable, str(ROOT / "scripts/verify_imports.py")],
        [sys.executable, str(ROOT / "scripts/verify_js.py")],
        ["sudo", "systemctl", "restart", *services],
        ["systemctl", "is-active", *services],
    ]
    for command in steps:
        result = _run(command)
        if result.returncode != 0:
            print("DEPLOY FAILED — SENDS REMAIN PAUSED")
            print("After resolving the deploy, run: python3 scripts/safe_to_deploy.py --resume-sends")
            return result.returncode

    set_outreach_sends_paused(False, actor="deploy_prod")
    print("SENDS RESUMED")
    print("DEPLOY VERIFIED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
