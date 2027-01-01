"""Tests for scripts/profile_sync.py. They use local fake repos and no network.

Run: python3 -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import profile_sync as ps  # noqa: E402


def sh(*cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


class SyncTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.seen = "private"
        self.before_push = None
        self.repos = {}
        for name in ("me/notes", "me/other"):
            self.repos[name] = self.root / (name.replace("/", "_") + ".git")
            sh("git", "init", "-q", "--bare", "-b", "main", str(self.repos[name]), cwd=self.root)

        real_git = ps.git

        def fake_git(*args, **kwargs):
            if args[0] == "push" and self.before_push:
                hook, self.before_push = self.before_push, None
                hook()
            return real_git(*args, **kwargs)

        def fake_parse(text):
            slug = text.replace("https://github.com/", "")
            return slug, str(self.repos.get(slug, self.root / "missing.git"))

        env = {k: v for k, v in os.environ.items() if k != ps.REPO_ENV}
        for p in (
            mock.patch.object(ps, "git", fake_git),
            mock.patch.object(ps, "parse_repo", fake_parse),
            mock.patch.object(ps, "visibility", lambda slug: self.seen),
            mock.patch.dict(os.environ, env, clear=True),
        ):
            p.start()
            self.addCleanup(p.stop)

    def run_on(self, machine, *argv):
        out = io.StringIO()
        with mock.patch.object(ps, "NOTES_DIR", self.notes(machine)), mock.patch.object(
            ps, "CONFIG_FILE", self.root / machine / "config" / "config.json"
        ), contextlib.redirect_stdout(out):
            code = ps.main(list(argv))
        result = json.loads(out.getvalue())
        self.assertEqual(code, 1 if result["state"] in ("public", "blocked", "error") else 0)
        return result

    def notes(self, machine):
        return self.root / machine / "garmin"

    def write(self, machine, name, text):
        path = self.notes(machine) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def read(self, machine, name):
        return (self.notes(machine) / name).read_text()

    def remote_files(self, repo="me/notes"):
        return sh("git", "ls-tree", "-r", "--name-only", "main", cwd=self.repos[repo]).split()

    def commits(self):
        return int(sh("git", "rev-list", "--all", "--count", cwd=self.repos["me/notes"]))

    def two_machines(self, text="one\ntwo\nthree\nfour\nfive\n"):
        self.write("a", "profile.md", text)
        self.assertEqual(self.run_on("a", "setup", "me/notes")["state"], "ok")
        self.assertEqual(self.run_on("b", "setup", "me/notes")["state"], "ok")

    # configuration

    def test_not_configured_then_skipped_then_on(self):
        self.assertEqual(self.run_on("a", "sync")["state"], "not_configured")
        self.assertEqual(self.run_on("a", "off")["state"], "off")
        self.assertEqual(self.run_on("a", "sync")["state"], "off")
        self.assertEqual(self.run_on("a", "setup", "me/notes")["state"], "ok")
        self.assertEqual(self.run_on("a", "status")["state"], "on")

    def test_off_remembers_the_repo(self):
        self.two_machines()
        self.run_on("a", "off")
        self.write("a", "profile.md", "changed\n")
        result = self.run_on("a", "sync")
        self.assertEqual((result["state"], result["repo"]), ("off", "me/notes"))
        self.assertEqual(self.commits(), 1)

    def test_switch_repo_keeps_notes(self):
        self.two_machines()
        self.assertEqual(self.run_on("a", "setup", "me/other")["state"], "ok")
        self.assertEqual(self.remote_files("me/other"), ["profile.md"])
        self.assertEqual(self.run_on("a", "status")["repo"], "me/other")

    def test_failed_setup_keeps_the_old_repo(self):
        self.two_machines()
        self.assertEqual(self.run_on("a", "setup", "me/missing")["state"], "error")
        self.assertEqual(self.run_on("a", "status")["repo"], "me/notes")

    def test_environment_variable_overrides(self):
        self.two_machines()
        with mock.patch.dict(os.environ, {ps.REPO_ENV: "me/notes"}):
            self.assertEqual(self.run_on("c", "sync")["state"], "ok")
            self.assertEqual(self.run_on("c", "off")["state"], "error")
        self.assertTrue((self.notes("c") / "profile.md").exists())
        with mock.patch.dict(os.environ, {ps.REPO_ENV: "off"}):
            self.assertEqual(self.run_on("a", "sync")["state"], "off")

    def test_repo_with_code_is_refused(self):
        work = self.root / "work"
        sh("git", "clone", "-q", str(self.repos["me/other"]), str(work), cwd=self.root)
        (work / "main.py").write_text("x")
        sh("git", "add", ".", cwd=work)
        sh("git", "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "x", cwd=work)
        sh("git", "push", "-q", "origin", "HEAD:main", cwd=work)
        self.write("a", "profile.md", "x\n")
        self.assertEqual(self.run_on("a", "setup", "me/other")["state"], "error")
        self.assertEqual(self.run_on("a", "status")["state"], "not_configured")
        self.assertFalse((self.notes("a") / ".git").exists())

    # privacy

    def test_public_repo_is_refused_at_setup(self):
        self.seen = "public"
        self.write("a", "profile.md", "x\n")
        self.assertEqual(self.run_on("a", "setup", "me/notes")["state"], "public")
        self.assertEqual(self.commits(), 0)
        self.assertEqual(self.run_on("a", "status")["state"], "not_configured")

    def test_repo_that_became_public_stops_everything(self):
        self.two_machines()
        self.write("a", "profile.md", "new\n")
        self.seen = "public"
        result = self.run_on("a", "sync")
        self.assertEqual(result["state"], "public")
        self.assertIn("NOT private", result["message"])
        self.assertEqual(self.commits(), 1)

    def test_unknown_visibility_uploads_nothing_and_later_sync_catches_up(self):
        self.two_machines()
        self.write("a", "profile.md", "new\n")
        self.seen = "unknown"
        self.assertEqual(self.run_on("a", "sync")["state"], "offline")
        self.assertEqual(self.commits(), 1)
        self.seen = "private"
        self.assertTrue(self.run_on("a", "sync")["uploaded"])
        self.run_on("b", "sync")
        self.assertEqual(self.read("b", "profile.md"), "new\n")

    def test_secrets_block_without_being_shown(self):
        self.two_machines()
        self.write("a", "profile.md", "fine\npassword: hunter22222\n")
        result = self.run_on("a", "sync")
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["findings"], [{"file": "profile.md", "line": 2, "kind": "password, key or token"}])
        self.assertNotIn("hunter", json.dumps(result))
        self.write("a", "profile.md", "fine\n")
        self.assertEqual(self.run_on("a", "sync")["state"], "ok")
        self.assertNotIn("hunter", sh("git", "log", "-p", "--all", cwd=self.repos["me/notes"]))

    def test_secret_in_a_commit_made_by_hand_is_blocked(self):
        self.two_machines()
        notes = self.notes("a")
        ident = ("-c", "user.name=x", "-c", "user.email=x@x")
        for text in ("someone@example.com\n", "clean\n"):
            self.write("a", "profile.md", text)
            sh("git", *ident, "commit", "-qam", "by hand", cwd=notes)
        self.assertEqual(self.run_on("a", "sync")["state"], "blocked")
        self.assertEqual(self.commits(), 1)

    def test_only_markdown_is_uploaded(self):
        self.write("a", "profile.md", "x\n")
        self.write("a", "sub/more.md", "x\n")
        self.write("a", "oauth1_token.json", "{}")
        (self.root / "secret").write_text("x")
        (self.notes("a") / "link.md").symlink_to(self.root / "secret")
        (self.notes("a")).joinpath("oauth1_token.json").chmod(0o600)
        result = self.run_on("a", "setup", "me/notes")
        self.assertEqual(sorted(self.remote_files()), ["profile.md", "sub/more.md"])
        self.assertEqual(sorted(result["not_synced"]), ["link.md", "oauth1_token.json"])

    def test_staged_file_is_not_uploaded(self):
        self.two_machines()
        self.write("a", "token.json", "{}")
        sh("git", "add", "token.json", cwd=self.notes("a"))
        self.write("a", "profile.md", "new\n")
        self.assertEqual(self.run_on("a", "sync")["state"], "ok")
        self.assertEqual(self.remote_files(), ["profile.md"])

    # syncing

    def test_round_trip_and_no_empty_commits(self):
        self.two_machines()
        self.write("a", "profile.md", "new\n")
        self.write("a", "with space é.md", "x\n")
        self.run_on("a", "sync")
        result = self.run_on("b", "sync")
        self.assertEqual(sorted(result["updated_here"]), ["profile.md", "with space é.md"])
        self.assertEqual(self.read("b", "profile.md"), "new\n")
        count = self.commits()
        self.assertFalse(self.run_on("b", "sync")["uploaded"])
        self.assertEqual(self.commits(), count)

    def test_changes_in_different_places_are_merged(self):
        self.two_machines()
        self.write("a", "profile.md", "ONE\ntwo\nthree\nfour\nfive\n")
        self.write("b", "profile.md", "one\ntwo\nthree\nfour\nFIVE\n")
        self.run_on("a", "sync")
        result = self.run_on("b", "sync")
        self.assertNotIn("conflicts", result)
        self.assertEqual(self.read("b", "profile.md"), "ONE\ntwo\nthree\nfour\nFIVE\n")

    def test_conflict_keeps_both_versions(self):
        self.two_machines()
        self.write("a", "profile.md", "from a\ntwo\nthree\nfour\nfive\n")
        self.write("b", "profile.md", "from b\ntwo\nthree\nfour\nFIVE\n")
        self.run_on("a", "sync")
        result = self.run_on("b", "sync")
        self.assertEqual(len(result["conflicts"]), 1)
        self.assertEqual(self.read("b", "profile.md"), "from a\ntwo\nthree\nfour\nFIVE\n")
        self.assertEqual(self.read("b", result["conflicts"][0]), "from b\ntwo\nthree\nfour\nFIVE\n")
        # The other machine sees it too, and resolving it there clears it everywhere.
        self.assertEqual(self.run_on("a", "sync")["conflicts"], result["conflicts"])
        (self.notes("a") / result["conflicts"][0]).unlink()
        self.assertNotIn("conflicts", self.run_on("a", "sync"))
        self.assertNotIn("conflicts", self.run_on("b", "sync"))

    def test_second_machine_with_its_own_notes(self):
        self.write("a", "profile.md", "from a\n")
        self.write("b", "profile.md", "from b\n")
        self.write("b", "only-b.md", "x\n")
        self.run_on("a", "setup", "me/notes")
        result = self.run_on("b", "setup", "me/notes")
        self.assertEqual(self.read("b", "profile.md"), "from a\n")
        self.assertEqual(self.read("b", result["conflicts"][0]), "from b\n")
        self.assertIn("only-b.md", self.remote_files())

    def test_changed_here_and_deleted_there_is_kept(self):
        for first, second in (("a", "b"), ("b", "a")):
            with self.subTest(deleted_by=first):
                self.write("a", "extra.md", "x\n")
                if first == "a":
                    self.two_machines()
                else:
                    self.run_on("a", "sync"), self.run_on("b", "sync")
                (self.notes(first) / "extra.md").unlink()
                self.write(second, "extra.md", f"changed by {second}\n")
                self.run_on(first, "sync")
                self.assertEqual(self.run_on(second, "sync")["state"], "ok")
                self.assertEqual(self.read(second, "extra.md"), f"changed by {second}\n")

    def test_push_race_is_retried(self):
        self.two_machines()
        self.write("a", "a.md", "x\n")
        self.write("b", "b.md", "x\n")

        def other_machine_pushes():
            self.run_on_nested("b")

        self.before_push = other_machine_pushes
        result = self.run_on("a", "sync")
        self.assertTrue(result["uploaded"])
        self.assertEqual(sorted(self.remote_files()), ["a.md", "b.md", "profile.md"])

    def run_on_nested(self, machine):
        self.assertEqual(self.run_on(machine, "sync")["state"], "ok")

    def test_lost_folder_is_restored(self):
        self.two_machines()
        sh("rm", "-rf", str(self.notes("a")), cwd=self.root)
        self.assertEqual(self.run_on("a", "sync")["state"], "ok")
        self.assertTrue((self.notes("a") / "profile.md").exists())
        self.assertEqual(self.remote_files(), ["profile.md"])

    def test_losing_most_notes_is_blocked(self):
        for i in range(4):
            self.write("a", f"n{i}.md", "x\n")
        self.two_machines()
        for i in range(4):
            (self.notes("a") / f"n{i}.md").unlink()
        self.assertEqual(self.run_on("a", "sync")["state"], "blocked")
        self.assertEqual(len(self.remote_files()), 5)
        self.assertEqual(self.run_on("a", "sync", "--allow-deletes")["state"], "ok")
        self.assertEqual(self.remote_files(), ["profile.md"])

    def test_commits_do_not_contain_the_users_email(self):
        self.two_machines()
        self.assertEqual(
            sh("git", "log", "--format=%ae %ce", "main", cwd=self.repos["me/notes"]).split(),
            ["my-garmin-assistant@localhost"] * 2,
        )


class ParseRepoTest(unittest.TestCase):
    def test_accepted(self):
        https, ssh = "https://github.com/me/my.notes.git", "git@github.com:me/my.notes.git"
        for text, url in {
            "me/my.notes": https,
            "https://github.com/me/my.notes": https,
            "https://github.com/me/my.notes.git": https,
            " https://github.com/me/my.notes/ ": https,
            "git@github.com:me/my.notes.git": ssh,
            "ssh://git@github.com/me/my.notes": ssh,
        }.items():
            with self.subTest(text):
                self.assertEqual(ps.parse_repo(text), ("me/my.notes", url))

    def test_refused(self):
        for text in ("", "notes", "https://gitlab.com/me/notes", "--upload-pack=x", "https://u:tok@github.com/me/notes", "/tmp/x", "a/b/c"):
            with self.subTest(text), self.assertRaises(ps.SyncStop) as e:
                ps.parse_repo(text)
            self.assertNotIn("tok@", str(e.exception))


class VisibilityTest(unittest.TestCase):
    def check(self, *answers):
        with mock.patch.object(ps, "http_get", side_effect=answers):
            return ps.visibility("me/notes")

    def test_visibility(self):
        self.assertEqual(self.check((404, "")), "private")
        self.assertEqual(self.check((200, '{"visibility": "public"}')), "public")
        self.assertEqual(self.check((200, '{"visibility": "internal"}')), "public")
        self.assertEqual(self.check((200, '{"visibility": "private"}')), "private")
        self.assertEqual(self.check((200, "<html>login</html>")), "unknown")
        self.assertEqual(self.check((403, ""), (200, "")), "public")
        self.assertEqual(self.check((403, ""), (401, "")), "private")
        self.assertEqual(self.check((0, ""), (0, "")), "unknown")


class ScanTest(unittest.TestCase):
    def test_sensitive(self):
        for text in (
            "password: abcdef123",
            '"oauth_token_secret": "abcdefgh"',
            "**API key**: abcdefgh",
            "GARMIN_COOKIE=abcdefgh",
            "Authorization: Bearer abcdefghijklmnopqrst",
            "ghp_" + "a1B2" * 9,
            "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abc",
            "aB3" * 15,
            "mail me at someone.else+run@mail.example.org",
            "start at 12.34567, -123.45678",
            "start at 12.3456 N, 123.4567 W",
            "lat: 12.3456",
        ):
            with self.subTest(text):
                self.assertTrue(ps.scan("x.md", text))

    def test_ordinary_notes(self):
        for text in (
            '"OAuth2 token expired, refreshing..." is normal.',
            "4x1000 at 5:00/5:01/5:02, max HR 150/151/152, HRV 50, VO2 max 50.5",
            "Year: 1,234.5 km, 12,345 m; ratio 1.25, 0.875",
            "GAP cost: 155.4, 30.4, 43.3, 46.3, 19.5, 3.6",
            "Running ability: latest lactate threshold 5:00/km, long run 20.5 km",
            "https://github.com/me/my-garmin-assistant-in-claude-code/blob/main/references/cli-reference.md",
        ):
            with self.subTest(text):
                self.assertEqual(ps.scan("x.md", text), [])


if __name__ == "__main__":
    unittest.main()
