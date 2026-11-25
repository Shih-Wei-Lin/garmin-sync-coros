"""Dispatch an encrypted running workout or process it in GitHub Actions."""

import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .planned_workouts import prepare, send


REPO = "Shih-Wei-Lin/garmin-sync-coros"
WORKFLOW = "garmin-planned-workouts.yml"
PUBLIC_KEY = Path(__file__).with_name("workout_public_key.pem")
TAIWAN = timezone(timedelta(hours=8))
MAX_DOCUMENT_BYTES = 43_000
RSA_PADDING = padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def associated_data(request_id, preview):
    if re.fullmatch(r"[a-f0-9]{16}", request_id) is None:
        raise ValueError("invalid request ID")
    return f"{REPO}:{WORKFLOW}:{request_id}:{preview}".encode()


def seal(document, public_key, request_id, preview):
    raw = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise ValueError("split the workouts into smaller batches")
    key = AESGCM.generate_key(bit_length=256)
    nonce = secrets.token_bytes(12)
    encrypted = AESGCM(key).encrypt(nonce, raw, associated_data(request_id, preview))
    envelope = public_key.encrypt(key, RSA_PADDING) + nonce + encrypted
    return base64.urlsafe_b64encode(envelope).decode("ascii")


def unseal(envelope, private_key, request_id, preview):
    if len(envelope) > 59_000:
        raise ValueError("encrypted request is too large")
    raw = base64.b64decode(envelope, altchars=b"-_", validate=True)
    key_length = private_key.key_size // 8
    if len(raw) < key_length + 28:
        raise ValueError("encrypted request is incomplete")
    key = private_key.decrypt(raw[:key_length], RSA_PADDING)
    document = AESGCM(key).decrypt(raw[key_length:key_length + 12], raw[key_length + 12:],
                                  associated_data(request_id, preview))
    return json.loads(document)


def github_token():
    creds = subprocess.run(
        ["git", "credential", "fill"],
        input=f"protocol=https\nhost=github.com\nusername={REPO.split('/')[0]}\n\n",
        capture_output=True, text=True, timeout=15,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"},
    )
    response = dict(line.split("=", 1) for line in creds.stdout.splitlines() if "=" in line)
    if creds.returncode or not response.get("password"):
        raise RuntimeError("No GitHub sign-in available in Git Credential Manager.")
    return response["password"]


def github(method, route, token, payload=None, api_version="2026-03-10"):
    request = Request(
        "https://api.github.com" + route,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                 "Content-Type": "application/json", "X-GitHub-Api-Version": api_version,
                 "User-Agent": "garmin-workout-dispatch"},
        method=method,
    )
    with urlopen(request, timeout=20) as response:
        raw = response.read()
    return json.loads(raw) if raw else {}


def submit(path, preview):
    document = json.loads(path.read_text(encoding="utf-8-sig"))
    prepare(document, datetime.now(TAIWAN).date())
    request_id = secrets.token_hex(8)
    public_key = serialization.load_pem_public_key(PUBLIC_KEY.read_bytes())
    envelope = seal(document, public_key, request_id, preview)
    result = github("POST", f"/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches", github_token(), {
        "ref": "master",
        "inputs": {"sealed_request": envelope, "request_id": request_id, "preview": str(preview).lower()},
    })
    print(json.dumps({"request_id": request_id, "run_id": result.get("workflow_run_id"),
                      "url": result.get("html_url", f"https://github.com/{REPO}/actions/workflows/{WORKFLOW}")}))


def receive():
    value = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))["inputs"]
    preview = value.get("preview") in (True, "true")
    if value.get("preview") not in (True, False, "true", "false"):
        raise ValueError("preview flag is required")
    private_key = serialization.load_pem_private_key(os.environ["GARMIN_WORKOUT_REQUEST_KEY"].encode(), password=None)
    document = unseal(value["sealed_request"], private_key, value["request_id"], preview)
    jobs = prepare(document, datetime.now(TAIWAN).date())
    if preview:
        print("Workout format validated. Garmin was not contacted.")
        return

    from .garmin_client import GarminClient

    client = GarminClient(os.environ["GARMIN_EMAIL"], os.environ["GARMIN_PASSWORD"],
                          os.environ.get("GARMIN_AUTH_DOMAIN"), 0)
    client.api.login(client.tokenstore)
    try:
        print("Garmin authentication succeeded. Verifying planned workout and calendar.")
        send(client.api, jobs)
    finally:
        client.api.client.dump(client.tokenstore)
    print("Garmin Connect calendar read-back verified.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--preview", type=Path, help="Submit a format-only check to GitHub Actions.")
    modes.add_argument("--send", type=Path, help="Write a confirmed workout to Garmin Connect.")
    modes.add_argument("--receive", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.receive:
            receive()
        else:
            submit(args.preview or args.send, preview=args.preview is not None)
    except HTTPError as error:
        raise SystemExit(f"GitHub API request failed (HTTP {error.code}).") from None
    except Exception as error:
        if args.receive:
            print(f"Workout request failed ({type(error).__name__}).", file=sys.stderr)
            if isinstance(error, RuntimeError) and str(error).startswith((
                "Garmin changed the workout steps or targets", "Garmin calendar read-back could not confirm",
                "unexpected Garmin calendar response", "more than one Garmin workout matches",
            )):
                print(str(error), file=sys.stderr)
            raise SystemExit(1) from None
        raise SystemExit(f"Workout dispatch failed ({type(error).__name__}): {error}") from None


if __name__ == "__main__":
    main()
