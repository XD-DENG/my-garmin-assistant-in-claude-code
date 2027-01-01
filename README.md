# My Garmin Assistant

A [Claude Code skill](https://docs.anthropic.com/en/docs/claude-code/skills) that gives Claude access to your Garmin Connect data — activities, wellness, sleep, training analysis, and fitness metrics.

Once installed, Claude can automatically fetch and analyze your Garmin data when you ask about your workouts, heart rate, HRV, stress, weight, training readiness, and more. Works from any project.

## Installation

**Option A: Clone from GitHub**

```bash
git clone https://github.com/XD-DENG/my-garmin-assistant-in-claude-code.git ~/.claude/skills/my-garmin-assistant
```

**Option B: Copy from a local checkout**

```bash
mkdir -p ~/.claude/skills
cp -r /path/to/my-garmin-assistant ~/.claude/skills/my-garmin-assistant
```

### Install Python dependencies

```bash
cd ~/.claude/skills/my-garmin-assistant/scripts
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

Or, if you have [uv](https://docs.astral.sh/uv/) installed, skip the venv entirely — the CLI will auto-install dependencies on first run.

### Authenticate with Garmin

```bash
cd ~/.claude/skills/my-garmin-assistant/scripts
source venv/bin/activate
python garmin_auth.py
```

This prompts for your Garmin email and password. Tokens are saved to `~/.garmin_tokens/`. The OAuth1 token lasts ~1 year; OAuth2 tokens refresh automatically.

Alternatively, if you have a Garmin personal API key, skip the login and set it as an environment variable. It takes priority over saved tokens, but only gives access to part of the data (for example, no sleep or training readiness):

```bash
export GARMIN_API_KEY='your-api-key'
```

For cloud or headless use, log in once locally and provide the OAuth1 token as an environment variable instead of files. Treat it like a password:

```bash
export GARMIN_OAUTH1_B64="$(base64 < ~/.garmin_tokens/oauth1_token.json | tr -d '\n')"
```

If you prefer manual cookie auth, see the [CLI reference](references/cli-reference.md#cookie-shell-escaping-cookie-auth-only).

### Share your profile between machines (optional)

The skill keeps notes about your training (race history, plans, heart rate zones) as Markdown files in `~/.claude/memory/garmin/`. To have the same notes on every machine, keep them in a **private** GitHub repo:

1. Create an empty private repo on GitHub, for example `garmin-profile`. Don't use this skill's repo or a fork of it.
2. Make sure `git` on this machine can read and write it, for example with an SSH key or `gh auth setup-git`.
3. Run this on each machine, or ask Claude to do it:

```bash
python3 ~/.claude/skills/my-garmin-assistant/scripts/profile_sync.py setup <owner>/garmin-profile
```

To skip this, run the same script with `off`; Claude then won't ask about it again. To use a different repo, run `setup` again with the new one: the notes and their git history go to the new repo, and the old repo is left as it is.

For cloud or headless use, set `GARMIN_PROFILE_REPO=<owner>/<name>` (or `off`) instead. It overrides the saved setting.

How it works:

- Claude pulls the notes before each use and pushes them after changing them. It never force-pushes.
- Before every pull and push, the script checks that the repo is private. If it isn't, syncing stops and Claude warns you. This check only happens when you use the skill.
- Only `.md` files are committed, never your Garmin login. Nothing is uploaded if the notes seem to contain passwords, tokens, email addresses or GPS coordinates. This check can't catch everything, so look through your notes before the first setup.
- If two machines changed the same lines, the version from GitHub stays in the note, the local version is saved in `conflicts/`, and Claude combines them.
- The notes are not encrypted: GitHub stores them, and everyone with access to the repo can read them, including deleted text in the history.

The setting is saved per machine in `~/.config/my-garmin-assistant/config.json`. macOS and Linux only.

## Usage

Once installed, you can:

**Let Claude invoke it automatically** — just ask about your Garmin data from any project:

```
How did my run go yesterday?
What's my HRV trend this month?
Show me my last 5 activities
```

**Or invoke it directly** with the skill name:

```
/my-garmin-assistant What's my training readiness today?
```

## What's included

| Directory | Contents |
|-----------|----------|
| `SKILL.md` | Skill definition — instructions Claude follows when accessing Garmin data |
| `scripts/` | Python CLI (`garmin_cli.py`), OAuth auth script (`garmin_auth.py`) and profile sync (`profile_sync.py`) |
| `references/` | CLI command reference, Garmin API specs (loaded on-demand by Claude) |
| `tests/` | Tests for the profile sync: `python3 -m unittest discover -s tests` |

## Available data

- **Activities**: search, detail, time-series data, FIT file download, linked gear
- **News feed**: activities from you and your connections
- **Wellness**: daily summary, heart rate, HRV, stress (daily/weekly), weight, training readiness, training status
- **Sleep**: daily summaries, single-night detail with time-series
- **Metrics**: hill score, endurance score
- **Calendar**: monthly view, note content
- **Gear**: list all gear, filter by type/status
- **Share images**: generate a fancy 9:16 social-media card for an activity (GPS route + key stats), with selectable accent palettes

See [references/cli-reference.md](references/cli-reference.md) for the full command reference.

## Share images

Turn an activity into a 1080×1920 share card — the GPS route as a glowing gradient line over a dark map (Strava-style), a big headline distance, and a stat grid (pace, time, avg HR, cadence, calories, elevation):

```
Make a share image for my run yesterday
```

Or run it directly:

```bash
cd ~/.claude/skills/my-garmin-assistant/scripts
python generate_share_image.py --activity-id <ID> --palette sunset --output-dir /tmp

# Preview the design with no Garmin account needed:
python generate_share_image.py --demo --output-dir /tmp
```

Palettes: `sunset` (default), `cool`, `strava`, `mono`. The route sits on a dark map basemap by default (needs internet); add `--no-map` for an offline stylized background, or `--units imperial` for miles.

## API Reference

- [references/garmin-api-spec.md](references/garmin-api-spec.md) — Primary API documentation (activities, sleep, scores, calendar, FIT file download)
- [references/garmin-api-from-garth.md](references/garmin-api-from-garth.md) — Supplementary wellness/health endpoints extracted from the [garth](https://github.com/matin/garth) Python package
