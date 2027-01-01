#!/usr/bin/env python3
"""Keep the Garmin profile notes in step across machines, using a private GitHub repo.

Commands (each prints one JSON object):
  status        show the configuration; no network access
  setup <repo>  use this private GitHub repo (owner/name or URL), then sync
  off           turn syncing off and remember it; local notes and the repo are kept
  sync          commit local changes, pull, merge, push; run before reading and after changing notes

Only .md files are committed. Nothing is uploaded unless the repo was confirmed to be private
and the notes contain nothing that looks like a secret, an email address or GPS coordinates.
Standard library only; needs git and curl.
"""

import argparse
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

NOTES_DIR = Path.home() / ".claude" / "memory" / "garmin"
CONFIG_FILE = Path.home() / ".config" / "my-garmin-assistant" / "config.json"
REPO_ENV = "GARMIN_PROFILE_REPO"  # overrides the config file; "off" disables syncing

REMOTE_REF = "refs/remotes/origin/profile-sync"
CONFLICT_DIR = "conflicts"
NETWORK_TIMEOUT = 60
# Files other than .md that a notes repo may contain.
EXTRA_FILES = {".gitignore", ".gitattributes", "LICENSE", "LICENSE.txt"}

SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("access token", re.compile(r"\b(?:gh[pousr]_\w{20,}|github_pat_\w{20,}|sk-[\w-]{20,}|AKIA[0-9A-Z]{16})")),
    ("access token", re.compile(r"\beyJ[\w-]{10,}\.[\w-]{10,}")),
    ("access token", re.compile(r"\bbearer\s+[\w.~+/-]{16,}", re.I)),
    (
        "password, key or token",
        re.compile(
            r"(?:password|passwd|passcode|secret|api[ _-]?key|token|cookie)\w*[\"'`*]*\s*[:=]\s*[\"'`*]*[^\s\"'`*]{6,}",
            re.I,
        ),
    ),
    (
        "long random string",
        re.compile(r"(?<![\w+=-])(?=[\w+=-]*[a-z])(?=[\w+=-]*[A-Z])(?=[\w+=-]*\d)[\w+=-]{40,}"),
    ),
    ("email address", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b")),
    (
        "GPS coordinates",
        re.compile(r"(?<![\d.])-?\d{1,2}\.\d{3,}\s*°?\s*[NS]?\s*[,;/ ]\s*-?\d{1,3}\.\d{3,}(?!\d)"),
    ),
    ("GPS coordinates", re.compile(r"\b(?:lat|lon|lng)(?:itude|gitude)?\b[\"'`*]*\s*[:=]?\s*-?\d{1,3}\.\d{3,}", re.I)),
]


class SyncStop(Exception):
    """Syncing can't continue. The local notes stay usable."""

    def __init__(self, state, message, **details):
        super().__init__(message)
        self.result = {"state": state, "message": message, **details}


# --- configuration ---------------------------------------------------------


def parse_repo(text):
    """Return (owner/name, git URL) for a GitHub repo given as owner/name, HTTPS URL or SSH URL."""
    text = text.strip()
    if re.match(r"https?://[^/]*@", text):
        raise SyncStop("error", "The repo URL contains a login or token. Use it without one; git handles the login.")
    name = r"([A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?"
    if m := re.fullmatch(r"(?:git@github\.com:|ssh://git@github\.com/)" + name, text):
        return m[1], f"git@github.com:{m[1]}.git"
    if m := re.fullmatch(r"(?:https://(?:www\.)?github\.com/)?" + name, text):
        return m[1], f"https://github.com/{m[1]}.git"
    raise SyncStop("error", "Not a GitHub repo. Use owner/name, https://github.com/owner/name or git@github.com:owner/name.")


def load_config():
    """Return {"sync": "on" | "off" | None, "repo": ...}; None means the user has not decided yet."""
    if env := os.environ.get(REPO_ENV, "").strip():
        return {"sync": "off", "repo": None} if env.lower() == "off" else {"sync": "on", "repo": env}
    try:
        config = json.loads(CONFIG_FILE.read_text())
    except FileNotFoundError:
        return {"sync": None, "repo": None}
    except (OSError, ValueError) as e:
        raise SyncStop("error", f"Can't read {CONFIG_FILE}: {e}")
    if not isinstance(config, dict) or config.get("sync") not in ("on", "off"):
        raise SyncStop("error", f"{CONFIG_FILE} is not valid. Run setup again.")
    return {"sync": config["sync"], "repo": config.get("repo")}


def save_config(sync, repo):
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = CONFIG_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps({"sync": sync, "repo": repo}, indent=2) + "\n")
    temp.replace(CONFIG_FILE)


# --- safety checks ---------------------------------------------------------


def http_get(url):
    """Return (status, body) of a request without any login; status 0 means it failed."""
    # curl, because Python on macOS often lacks certificates. -q ignores ~/.curlrc.
    cmd = ["curl", "-q", "-sL", "-m", "20", "-A", "my-garmin-assistant", "-w", "\n%{http_code}", url]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, errors="replace").stdout
    except FileNotFoundError:
        raise SyncStop("error", "curl is not installed.")
    body, _, status = out.rpartition("\n")
    return (int(status) if status.isdigit() else 0), body


def visibility(slug):
    """Return "private", "public" or "unknown", judged by what someone without a login can see."""
    status, body = http_get(f"https://api.github.com/repos/{slug}")
    if status == 404:
        return "private"
    if status == 200:
        # Some cloud environments add a login to requests, so a 200 alone does not prove that it is public.
        try:
            return "private" if json.loads(body)["visibility"] == "private" else "public"
        except (ValueError, KeyError, TypeError):
            return "unknown"
    # For example rate limited: ask whether anyone could clone it.
    status, _ = http_get(f"https://github.com/{slug}.git/info/refs?service=git-upload-pack")
    return {200: "public", 401: "private", 404: "private"}.get(status, "unknown")


def require_private(slug):
    seen = visibility(slug)
    if seen == "public":
        raise SyncStop(
            "public",
            f"WARNING: {slug} is NOT private. Anyone can read the profile notes in it. Syncing has stopped. "
            "Make the repo private on GitHub (Settings > General > Danger Zone), or switch to another private repo. "
            "Notes uploaded earlier may already have been seen or copied.",
        )
    if seen != "private":
        raise SyncStop("offline", f"Could not check that {slug} is private, so nothing was synced. Using the local notes.")


def scan(name, text):
    """Return findings as file, line and kind. Never include the matching text."""
    findings = []
    for number, line in enumerate(text.splitlines(), 1):
        for kind in dict.fromkeys(kind for kind, pattern in SECRET_PATTERNS if pattern.search(line)):
            findings.append({"file": name, "line": number, "kind": kind})
    return findings


# --- git -------------------------------------------------------------------


def git(*args, check=True, cwd=None):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=20")
    # A neutral identity keeps the user's email address out of the repo; the user's own hooks don't apply here.
    options = ["user.name=my-garmin-assistant", "user.email=my-garmin-assistant@localhost"]
    options += ["commit.gpgsign=false", "core.hooksPath=/dev/null", "core.quotePath=false", "core.autocrlf=false"]
    cmd = ["git", *(part for option in options for part in ("-c", option)), *args]
    try:
        done = subprocess.run(
            cmd,
            cwd=cwd or NOTES_DIR,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=NETWORK_TIMEOUT,
        )
    except FileNotFoundError:
        raise SyncStop("error", "git is not installed.")
    except subprocess.TimeoutExpired:
        raise SyncStop("offline", f"git {args[0]} took too long. Using the local notes.")
    if check and done.returncode:
        raise SyncStop("error", f"git {args[0]} failed: {done.stderr.strip()[-400:]}")
    return done


def git_lines(*args):
    return [x for x in git(*args).stdout.split("\0") if x]


def head():
    return git("rev-parse", "-q", "--verify", "HEAD", check=False).stdout.strip()


def remote_branch(url, slug):
    """Return the default branch of the repo, or None if the repo is empty."""
    done = git("ls-remote", "--symref", url, "HEAD", "refs/heads/*", check=False, cwd=Path.home())
    if done.returncode:
        error = done.stderr.strip()
        if re.search(r"could not resolve|timed out|failed to connect|couldn't connect|network is", error, re.I):
            raise SyncStop("offline", "GitHub can't be reached. Using the local notes.")
        raise SyncStop(
            "error",
            f"Can't open {slug}: it doesn't exist, or git on this machine has no access to it. ({error[-200:]})",
        )
    branches = re.findall(r"\trefs/heads/(\S+)$", done.stdout, re.M)
    default = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", done.stdout, re.M)
    if default and default[1] in branches:
        return default[1]
    return branches[0] if branches else None


def require_notes_repo(url, slug):
    """Refuse a repo that holds something else, such as code, before mixing it with the notes."""
    branch = remote_branch(url, slug)
    if branch is None:
        return
    with tempfile.TemporaryDirectory() as temp:
        git("clone", "-q", "--bare", "--depth", "1", "--branch", branch, url, temp, cwd=temp)
        files = git("ls-tree", "-rz", "--name-only", "HEAD", cwd=temp).stdout.split("\0")
    other = [f for f in files if f and not f.endswith(".md") and f not in EXTRA_FILES]
    if other:
        raise SyncStop(
            "error",
            f"{slug} contains files that are not notes (for example {other[0]}). Use an empty or dedicated private repo.",
        )


def prepare_folder(url, slug, checked=False):
    NOTES_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    new = not (NOTES_DIR / ".git").exists()
    if not new and git("config", "remote.origin.url", check=False).stdout.strip() == url:
        return
    if not checked:
        require_notes_repo(url, slug)
    if new:
        git("init", "-q")
    git("config", "remote.origin.url", url)


def commit_notes(allow_deletes):
    """Commit changed .md files. Return the names of other files, which stay on this machine."""
    if (NOTES_DIR / ".git" / "MERGE_HEAD").exists():
        git("merge", "--abort")  # an earlier run was interrupted
    git("reset", "-q")
    tracked = git_lines("ls-files", "-z")
    untracked = git_lines("ls-files", "-oz")
    is_note = lambda f: f.endswith(".md") and (NOTES_DIR / f).is_file() and not (NOTES_DIR / f).is_symlink()
    notes = [f for f in tracked + untracked if is_note(f)]
    gone = [f for f in tracked if f.endswith(".md") and not os.path.lexists(NOTES_DIR / f)]

    findings = [x for f in notes for x in scan(f, (NOTES_DIR / f).read_text(errors="replace"))]
    if findings:
        raise SyncStop(
            "blocked",
            "Nothing was synced: the notes may contain sensitive data. Remove or reword these lines, then sync again.",
            findings=findings,
        )
    lost = [f for f in gone if not f.startswith(CONFLICT_DIR + "/")]
    if len(lost) >= 3 and len(lost) * 2 > len(tracked) and not allow_deletes:
        raise SyncStop(
            "blocked",
            "Nothing was synced: most notes are missing on this machine. If the user deleted them on purpose, run "
            f"sync --allow-deletes. To get them back, run: git -C {NOTES_DIR} checkout -- .",
            missing=lost,
        )
    if notes or gone:
        git("add", "-Af", "--", *(f":(literal){f}" for f in notes + gone))
    if git("diff", "--cached", "--quiet", check=False).returncode:
        git("commit", "-qm", "Update profile notes")
    return [f for f in untracked if not is_note(f) and f != ".DS_Store"]


def merge_remote():
    """Merge the fetched notes. On a conflict keep the remote lines and save the local file under conflicts/."""
    if not head():
        git("reset", "-q", "--hard", REMOTE_REF)
        return
    merge = ["merge", "-q", "--no-edit", "--allow-unrelated-histories"]
    done = git(*merge, REMOTE_REF, check=False)
    if done.returncode == 0:
        return
    files = git_lines("diff", "--name-only", "--diff-filter=U", "-z")
    if not files:
        git("merge", "--abort", check=False)
        raise SyncStop("error", f"Could not merge the notes: {(done.stderr or done.stdout).strip()[-400:]}")
    git("merge", "--abort")

    local = {}
    for f in files:
        shown = git("show", f"HEAD:{f}", check=False)
        if shown.returncode == 0:
            local[f] = shown.stdout
    git(*merge, "--no-commit", "--no-ff", "-X", "theirs", REMOTE_REF, check=False)
    # What is left was changed on one machine and deleted on the other: keep the changed version.
    for f in git_lines("diff", "--name-only", "--diff-filter=U", "-z"):
        side = "--theirs" if git("cat-file", "-e", f"{REMOTE_REF}:{f}", check=False).returncode == 0 else "--ours"
        git("checkout", side, "--", f":(literal){f}")
        git("add", "--", f":(literal){f}")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for f, text in local.items():
        path = NOTES_DIR / f
        if f.endswith(".md") and not (path.exists() and path.read_text(errors="replace") == text):
            copy = NOTES_DIR / CONFLICT_DIR / f"{f[:-3].replace('/', '__')}--{stamp}.md"
            copy.parent.mkdir(exist_ok=True)
            copy.write_text(text)
            git("add", "-f", "--", f":(literal){copy.relative_to(NOTES_DIR)}")
    git("commit", "-qm", "Merge profile notes; local versions of conflicting files are in conflicts/")


def check_outgoing(has_remote):
    """Check every commit that would be uploaded, also ones made by hand, since history is uploaded too."""
    findings = []
    for commit in git("rev-list", "--no-merges", "HEAD", *([f"^{REMOTE_REF}"] if has_remote else [])).stdout.split():
        changed = git_lines("diff-tree", "--root", "--no-commit-id", "-r", "-z", "--name-only", "--diff-filter=d", commit)
        for f in changed:
            if f.endswith(".md"):
                findings += scan(f, git("show", f"{commit}:{f}").stdout)
            elif f not in EXTRA_FILES:
                findings.append({"file": f, "line": 0, "kind": "not a .md file"})
    if findings:
        raise SyncStop(
            "blocked",
            "Nothing was uploaded: commits that are not on GitHub yet contain possibly sensitive data. "
            "Remove it from those commits too, not only from the files.",
            findings=findings,
        )


@contextlib.contextmanager
def lock():
    """Two sessions on one machine must not sync at the same time."""
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE.parent / "sync.lock", "w") as f:
        for _ in range(60):
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(1)
        else:
            raise SyncStop("error", "Another sync is still running on this machine. Try again in a minute.")
        yield


def sync(repo, allow_deletes=False, checked=False):
    slug, url = parse_repo(repo)
    with lock():
        require_private(slug)
        prepare_folder(url, slug, checked)
        skipped = commit_notes(allow_deletes)
        before = head()
        for _ in range(3):
            branch = remote_branch(url, slug)
            if branch:
                git("fetch", "-q", "--no-tags", url, f"+refs/heads/{branch}:{REMOTE_REF}")
                merge_remote()
            else:
                git("update-ref", "-d", REMOTE_REF)
            pushed = False
            ahead = bool(head()) and (not branch or git("rev-list", "-n1", "HEAD", f"^{REMOTE_REF}").stdout.strip())
            if not ahead:
                break
            check_outgoing(bool(branch))
            require_private(slug)
            done = git("push", "-q", url, f"HEAD:refs/heads/{branch or 'main'}", check=False)
            if done.returncode == 0:
                git("update-ref", REMOTE_REF, "HEAD")
                pushed = True
                break
            if not re.search(r"fetch first|non-fast-forward|cannot lock ref", done.stderr):
                raise SyncStop("error", f"The notes were saved here but not uploaded: {done.stderr.strip()[-300:]}")
        else:
            raise SyncStop("error", "The notes were saved here but not uploaded: the repo kept changing. Sync again.")

        updated = git_lines("diff", "--name-only", "-z", before, "HEAD") if before and head() else []
        conflicts = sorted(str(p.relative_to(NOTES_DIR)) for p in (NOTES_DIR / CONFLICT_DIR).glob("*.md"))
        message = "The notes are in sync."
        if conflicts:
            message += (
                " Some notes were changed on two machines. Combine each file in conflicts/ with the current note, "
                "delete it, sync again, and tell the user what was combined."
            )
        result = {"state": "ok", "message": message, "repo": slug, "uploaded": pushed, "updated_here": updated}
        if conflicts:
            result["conflicts"] = conflicts
        if skipped:
            result["not_synced"] = skipped
        return result


# --- commands --------------------------------------------------------------


def require_no_env():
    if os.environ.get(REPO_ENV, "").strip():
        raise SyncStop("error", f"{REPO_ENV} is set and overrides the configuration. Change or unset it instead.")


def run(args):
    if args.command == "setup":
        require_no_env()
        slug, url = parse_repo(args.repo)
        require_private(slug)
        require_notes_repo(url, slug)
        save_config("on", args.repo.strip())
        return sync(args.repo, checked=True)

    if args.command == "off":
        require_no_env()
        try:
            repo = load_config()["repo"]
        except SyncStop:
            repo = None
        save_config("off", repo)
        return {"state": "off", "message": "Syncing is off. The notes on this machine and in the repo were not changed."}

    config = load_config()
    if config["sync"] is None:
        return {"state": "not_configured", "message": "The user has not chosen a repo for the profile notes, or skipped it."}
    if config["sync"] == "off":
        return {"state": "off", "message": "Syncing is off. Using the local notes.", "repo": config["repo"]}
    if not config["repo"]:
        raise SyncStop("error", f"No repo in {CONFIG_FILE}. Run setup again.")
    if args.command == "status":
        return {"state": "on", "message": "Syncing is on.", "repo": parse_repo(config["repo"])[0]}
    return sync(config["repo"], args.allow_deletes)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Sync the Garmin profile notes with a private GitHub repo.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show the configuration")
    commands.add_parser("setup", help="choose the repo and sync").add_argument("repo", help="owner/name or GitHub URL")
    commands.add_parser("off", help="turn syncing off")
    commands.add_parser("sync", help="pull, merge and push the notes").add_argument(
        "--allow-deletes", action="store_true", help="also sync when most notes were deleted"
    )
    try:
        result = run(parser.parse_args(argv))
    except SyncStop as e:
        result = e.result
    except OSError as e:
        result = {"state": "error", "message": str(e)}
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1 if result["state"] in ("public", "blocked", "error") else 0


if __name__ == "__main__":
    sys.exit(main())
