import json
import subprocess
from datetime import date

from cryptography.fernet import Fernet, InvalidToken


class SyncState:
    """Store encrypted incremental sync state in a separate Git branch."""

    ref = "refs/heads/garmin-coros-sync-state"
    filename = "state.enc"

    def __init__(self, key, remote="origin"):
        try:
            self.cipher = Fernet(key.encode())
        except (ValueError, TypeError):
            raise ValueError("GARMIN_SESSION_KEY must contain a Fernet key.") from None
        self.remote = remote
        self.head = None

    def git(self, *args, data=None, allow_missing=False):
        result = subprocess.run(
            ["git", *args], input=data, capture_output=True, timeout=60, check=False,
        )
        if allow_missing and result.returncode == 2:
            return None
        if result.returncode:
            raise RuntimeError(f"Git state operation failed ({args[0]}).")
        return result.stdout

    def load(self):
        matching_ref = self.git("ls-remote", "--exit-code", self.remote, self.ref, allow_missing=True)
        if matching_ref is None:
            return None
        self.head = matching_ref.decode().split()[0]
        self.git("fetch", "--no-tags", "--no-write-fetch-head", self.remote, self.head)
        encrypted = self.git("show", f"{self.head}:{self.filename}")
        try:
            state = json.loads(self.cipher.decrypt(encrypted))
            start = date.fromisoformat(state["start_date"])
            if state["last_scan"] is not None and date.fromisoformat(state["last_scan"]) < start:
                raise ValueError
            if any(not key.isascii() or not key.isdecimal() or int(key) <= 0
                   or value not in ("importing", "synced")
                   for key, value in state["activities"].items()):
                raise ValueError
        except (InvalidToken, ValueError, KeyError, TypeError, AttributeError):
            raise RuntimeError("Could not read encrypted sync state. Check GARMIN_SESSION_KEY.") from None
        return state

    def save(self, state):
        encrypted = self.cipher.encrypt(json.dumps(state, sort_keys=True).encode())
        blob = self.git("hash-object", "-w", "--stdin", data=encrypted).decode().strip()
        entry = f"100644 blob {blob}\t{self.filename}\n".encode()
        tree = self.git("mktree", data=entry).decode().strip()
        parents = ["-p", self.head] if self.head else []
        commit = self.git(
            "-c", "user.name=github-actions[bot]",
            "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit-tree", tree, *parents, "-m", "Save encrypted Garmin COROS sync state",
        ).decode().strip()
        self.git("push", self.remote, f"{commit}:{self.ref}")
        self.head = commit
