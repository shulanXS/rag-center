"""Isolated English hotel service. Run from the repository root in Linux/WSL."""

import argparse
import os
import signal
from pathlib import Path

from scripts import policy_pilot as pilot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("up", "verify", "stop"))
    args = parser.parse_args()
    os.environ.setdefault("POLICY_COMPOSE_PROJECT", "rag-hotel-english")
    pilot.COMPOSE = pilot.ROOT / "ops/policy/hotel.compose.yml"
    pilot.STATE = Path(
        os.environ.get("POLICY_STATE_DIR", Path.home() / ".local/state/rag-hotel-english")
    )
    pilot.STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    pid = pilot.pilot_pid("hotel-api")
    if pid and b"app.policy.hotel_api:app" not in Path(f"/proc/{pid}/cmdline").read_bytes().split(
        b"\x00"
    ):
        raise RuntimeError("The saved PID belongs to a different service. Check POLICY_STATE_DIR.")
    if args.action == "stop":
        if pid:
            os.killpg(pid, signal.SIGTERM)
        pilot.compose("stop")
        return
    if args.action == "up":
        pilot.compose("up", "-d", "--wait", "--wait-timeout", "150")
        pilot.ready("http://127.0.0.1:18766/realms/policy-pilot/.well-known/openid-configuration")
        pilot.run("-m", "alembic", "upgrade", "head")
        pilot.run("-m", "app.policy.hotel_seed")
        pilot.start(
            "hotel-api",
            [
                "-m",
                "uvicorn",
                "app.policy.hotel_api:app",
                "--host",
                "127.0.0.1",
                "--port",
                "18765",
                "--no-access-log",
            ],
        )
        pilot.ready("http://127.0.0.1:18765/health/ready")
        print("Employee hotel portal: http://127.0.0.1:18765")
    else:
        pilot.run("-m", "scripts.hotel_evaluation")


if __name__ == "__main__":
    main()
