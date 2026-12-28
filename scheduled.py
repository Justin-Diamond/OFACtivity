"""Run one serialized check using an independent Git branch for checkpoints."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

import app


class GitStore:
    branch = "tracker-state"
    files = {"previous_state": "baseline.json", app.PENDING: "pending.json"}

    def __init__(self, path):
        self.path = Path(path)
        ref = f"refs/heads/{self.branch}"
        exists = subprocess.check_output(["git", "ls-remote", "origin", ref])
        if exists:
            subprocess.run(["git", "fetch", "--depth=1", "origin", ref], check=True)
        subprocess.run(["git", "worktree", "add", "--detach", str(path),
                        "FETCH_HEAD" if exists else "HEAD"], check=True)
        if not exists:
            self.git("switch", "--orphan", self.branch)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.path, check=True)

    def get(self, key):
        file = self.path / self.files[key]
        return file.read_text() if file.exists() else None

    def set(self, key, value):
        if self.get(key) == value:
            return
        (self.path / self.files[key]).write_text(value)
        self.save(key)

    def delete(self, key):
        (self.path / self.files[key]).unlink()
        self.save(key)

    def save(self, key):
        self.git("add", "--", self.files[key])
        self.git("-c", "user.name=github-actions[bot]", "-c",
                 "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                 "commit", "-m", f"Checkpoint {self.files[key]}")
        self.git("push", "origin", f"HEAD:refs/heads/{self.branch}")


def monitor(store):
    missing = [key for key in ("CONSUMER_KEY", "CONSUMER_SECRET", "ACCESS_TOKEN",
                               "ACCESS_TOKEN_SECRET") if not os.getenv(key)]
    if not app.OPENAI_API_KEY:
        print("::warning::Context replies disabled until OPENAI_API_KEY is set")
    if missing:
        print("::warning::Publishing paused. Missing repository secrets: " + ", ".join(missing))
        current = app.get_current_list()
        print(f"Checked {len(current)} records")
        previous = store.get("previous_state")
        if previous:
            added, removed = app.compare_lists(json.loads(previous), current)
            print(f"Since baseline: {sum(map(len, added.values()))} additions, "
                  f"{sum(map(len, removed.values()))} removals")
        elif not store.get(app.PENDING):
            store.set("previous_state", json.dumps(current))
        return

    # Confirm the tokens belong to the intended account before posting.
    response = app.x_session().get("https://api.x.com/2/users/me", timeout=30)
    response.raise_for_status()
    if response.json()["data"]["username"].lower() != "ofac_tracker":
        raise RuntimeError("X tokens belong to another account")
    print("Verified @OFAC_Tracker")
    app.redis_client = store
    app.check_for_updates(store)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        monitor(GitStore(Path(root) / "checkpoints"))
