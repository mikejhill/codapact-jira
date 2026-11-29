"""Live verification of a released codapact-jira against a real Jira Cloud site.

Run by hand by the account owner, never in CI. It runs the released CLI through uvx, does
the automatic checks itself and stops for the steps only a person can do (typing a token
or password, approving a second factor). It never reads, stores or types a secret: every
credential prompt is the CLI's own, in this terminal or in its browser window.

    python scripts/live_verify.py --site https://<team>.atlassian.net --project SAM1 \
        [--version X.Y.Z] [--only 1,4,5]

Writes to a project: creates one issue, comments, logs work, attaches a file, transitions
it, then deletes the issue. Uses its own saved-login profiles (verify-token,
verify-session) and removes them at the end unless --keep-profiles.

The checks (numbers match the verification list):

1. API token: auth login --scheme basic, doctor, read, write.
2. Renewal without a password: auth renew with no terminal input and no saved password.
3. Window sign-in on the release build: auth login --scheme session, doctor.
4. Markdown on the live site: rich Markdown in, stored ADF matches adflux, Markdown back.
5. Command smoke: JQL pagination, transition, worklog, attachment, 404 and 401 exit codes.
6. Agent skill: skill install into a scratch directory, describe, doctor.
7. Release path: the version is on PyPI and uvx runs it.

The report (no secrets, no issue content) goes to .live/verify-<time>.md.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / ".live"
DIST = "codapact-jira"
TOKEN = "verify-token"
SESSION = "verify-session"

MARKDOWN = """\
Live check from `scripts/live_verify.py`.

> [!NOTE]
> A panel with **bold**, *italic*, ~~struck~~ and `code`.

- [ ] a task
- [x] a done task

| Column | Status |
| --- | --- |
| one | :status[DONE]{color=green} |

```python
print("hello")
```

Emoji :tick: and :smile:, a link to [Atlassian](https://www.atlassian.com).
"""


@dataclass
class Check:
    number: int
    title: str
    passed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    skipped: str = ""

    @property
    def outcome(self) -> str:
        if self.skipped:
            return "skipped"
        return "FAIL" if self.failed or not self.passed else "pass"


@dataclass
class Run:
    cli: list[str]
    site: str
    project: str
    checks: dict[int, Check] = field(default_factory=dict)
    issue: str = ""

    def call(
        self,
        *args: str,
        profile: str = "",
        interactive: bool = False,
        stdin: str | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run the CLI; an interactive call shares this terminal (its own prompts)."""
        command = [*self.cli, "--base-url", self.site]
        if profile:
            command += ["--profile", profile]
        command += list(args)
        full_env = {**os.environ, **(env or {})}
        if interactive:
            done = subprocess.run(command, env=full_env, check=False)
            return subprocess.CompletedProcess(command, done.returncode, "", "")
        return subprocess.run(
            command,
            input=stdin if stdin is not None else "",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=full_env,
            check=False,
            timeout=300,
        )

    def json(self, *args: str, profile: str) -> Any:
        done = self.call(*args, "--output", "json", profile=profile)
        if done.returncode != 0:
            raise Failure(
                f"`{' '.join(args[:2])}` exit {done.returncode}: {_first(done.stderr)}"
            )
        return json.loads(done.stdout or "null")


class Failure(Exception):
    pass


def _first(text: str) -> str:
    """The first line of an error, cut short (it may name the site, never a secret)."""
    line = (text or "").strip().splitlines()
    return line[0][:200] if line else ""


def expect(check: Check, label: str, ok: bool, detail: str = "") -> bool:
    (check.passed if ok else check.failed).append(
        label + (f" ({detail})" if detail else "")
    )
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f": {detail}" if detail else ""))
    return ok


def person(text: str) -> None:
    print(f"\n>>> {text}")
    input(">>> Press Enter when done (Ctrl-C to stop). ")


# ------------------------------------------------------------------------------- checks


def check_release(run: Run, check: Check, version: str) -> None:
    if not version:
        check.skipped = "no --version given (running the latest release)"
        return
    try:
        with urllib.request.urlopen(
            f"https://pypi.org/pypi/{DIST}/{version}/json"
        ) as reply:
            info = json.load(reply)
        expect(check, f"PyPI has {DIST} {version}", info["info"]["version"] == version)
    except Exception as error:  # noqa: BLE001 - reported, not raised
        expect(check, f"PyPI has {DIST} {version}", False, type(error).__name__)
    done = run.call("--version")
    expect(
        check,
        "uvx runs it",
        done.returncode == 0 and version in done.stdout,
        _first(done.stdout),
    )


def check_token(run: Run, check: Check) -> None:
    person(
        "Next, the CLI asks for your Atlassian email and an API token (from"
        " https://id.atlassian.com/manage-profile/security/api-tokens). Type them at its prompts."
    )
    done = run.call(
        "auth", "login", "--scheme", "basic", profile=TOKEN, interactive=True
    )
    if not expect(check, "auth login --scheme basic", done.returncode == 0):
        return
    expect(check, "doctor exits 0", run.call("doctor", profile=TOKEN).returncode == 0)
    me = run.json("myself", "get-current-user", profile=TOKEN)
    expect(check, "read: myself", bool(isinstance(me, dict) and me.get("accountId")))
    create_issue(run, check, TOKEN, "write: create issue")


def check_window(run: Run, check: Check) -> None:
    person(
        "Next, a browser window opens. The CLI fills in your email; type your password and"
        " approve any second factor in the window. It closes by itself once you are in."
    )
    done = run.call(
        "auth", "login", "--scheme", "session", profile=SESSION, interactive=True
    )
    if not expect(check, "auth login --scheme session (window)", done.returncode == 0):
        return
    expect(check, "doctor exits 0", run.call("doctor", profile=SESSION).returncode == 0)
    me = run.json("myself", "get-current-user", profile=SESSION)
    expect(
        check,
        "read with the session",
        bool(isinstance(me, dict) and me.get("accountId")),
    )


def check_renewal(run: Run, check: Check) -> None:
    status = run.call("auth", "status", "--output", "json", profile=SESSION)
    expect(check, "auth status", status.returncode == 0)
    # no terminal input: a password prompt would fail, so success proves none was needed
    done = run.call("auth", "renew", profile=SESSION, stdin="")
    trace = done.stdout + done.stderr
    expect(
        check,
        "auth renew without a window or input",
        done.returncode == 0,
        _first(trace),
    )
    expect(check, "no password typed", "typed the password" not in trace)
    me = run.call("myself", "get-current-user", profile=SESSION)
    expect(check, "read after renewal", me.returncode == 0)


def create_issue(run: Run, check: Check, profile: str, label: str) -> None:
    if run.issue:
        return
    fields = {
        "project": {"key": run.project},
        "issuetype": {"name": "Task"},
        "summary": f"codapact-jira live verify {time.strftime('%Y-%m-%d %H:%M')}",
    }
    with tempfile.NamedTemporaryFile(
        "w", suffix=".md", delete=False, encoding="utf-8"
    ) as md:
        md.write(MARKDOWN)
    try:
        made = run.json(
            "issues",
            "create",
            "--fields",
            json.dumps(fields),
            "--markdown",
            f"@{md.name}",
            profile=profile,
        )
    finally:
        Path(md.name).unlink(missing_ok=True)
    run.issue = str(made.get("key") or "") if isinstance(made, dict) else ""
    expect(check, label, bool(run.issue), run.issue)


def check_markdown(run: Run, check: Check, profile: str) -> None:
    create_issue(run, check, profile, "create an issue from Markdown")
    if not run.issue:
        return
    import adflux  # the repo's own adflux, the one the CLI ships with

    stored = run.json(
        "issues",
        "get",
        "--issue-id-or-key",
        run.issue,
        "--doc-format",
        "adf",
        "--query",
        "fields.description",
        profile=profile,
    )
    wanted = adflux.to_adf(MARKDOWN, "jira")
    same = adflux.canonical(stored) == adflux.canonical(wanted)
    expect(check, "Jira stored exactly the ADF adflux wrote", same)
    back = run.call(
        "issues",
        "get",
        "--issue-id-or-key",
        run.issue,
        "--query",
        "fields.description",
        "--output",
        "raw",
        profile=profile,
    )
    text = back.stdout
    for piece in ("> [!NOTE]", ":status[DONE]", "```python", "- [x]", ":check_mark:"):
        expect(check, f"Markdown back keeps {piece}", piece in text)


def check_smoke(run: Run, check: Check, profile: str) -> None:
    create_issue(run, check, profile, "create an issue")
    if not run.issue:
        return
    jql = f"project = {run.project} ORDER BY created DESC"
    first = run.json(
        "issue-search",
        "search-issues",
        "--jql",
        jql,
        "--max-results",
        "1",
        "--fields",
        "key",
        profile=profile,
    )
    token = first.get("nextPageToken") if isinstance(first, dict) else None
    if expect(check, "JQL page 1 has a next-page token", bool(token)):
        second = run.json(
            "issue-search",
            "search-issues",
            "--jql",
            jql,
            "--max-results",
            "1",
            "--fields",
            "key",
            "--next-page-token",
            str(token),
            profile=profile,
        )
        keys = [
            i.get("key")
            for i in (first.get("issues") or []) + (second.get("issues") or [])
        ]
        expect(
            check,
            "JQL page 2 is a different issue",
            len(set(keys)) == 2,
            ", ".join(map(str, keys)),
        )
    moves = run.json(
        "issues", "list-transitions", "--issue-id-or-key", run.issue, profile=profile
    )
    options = moves.get("transitions") or [] if isinstance(moves, dict) else []
    if expect(check, "list transitions", bool(options), str(len(options))):
        go = {"id": str(options[0]["id"])}
        done = run.call(
            "issues",
            "do-transition",
            "--issue-id-or-key",
            run.issue,
            "--transition",
            json.dumps(go),
            profile=profile,
        )
        expect(check, "do a transition", done.returncode == 0, _first(done.stderr))
    done = run.call(
        "issue-worklogs",
        "add-worklog",
        "--issue-id-or-key",
        run.issue,
        "--time-spent-seconds",
        "60",
        profile=profile,
    )
    expect(check, "add a worklog", done.returncode == 0, _first(done.stderr))
    done = run.call(
        "issue-comments",
        "add-comment",
        "--issue-id-or-key",
        run.issue,
        "--markdown",
        "Comment :tick:",
        profile=profile,
    )
    expect(check, "add a Markdown comment", done.returncode == 0, _first(done.stderr))
    with tempfile.NamedTemporaryFile(
        "w", suffix=".txt", delete=False, encoding="utf-8"
    ) as f:
        f.write("attached by live_verify\n")
    try:
        done = run.call(
            "issue-attachments",
            "add-attachment",
            "--issue-id-or-key",
            run.issue,
            "--body",
            f"@{f.name}",
            profile=profile,
        )
    finally:
        Path(f.name).unlink(missing_ok=True)
    expect(check, "add an attachment", done.returncode == 0, _first(done.stderr))
    missing = run.call(
        "issues", "get", "--issue-id-or-key", f"{run.project}-99999999", profile=profile
    )
    expect(check, "404 exits 1", missing.returncode == 1, f"exit {missing.returncode}")
    bad = run.call(
        "myself",
        "get-current-user",
        env={
            "JIRA_BASIC_USERNAME": "nobody@example.invalid",
            "JIRA_BASIC_PASSWORD": "invalid",
        },
    )
    expect(
        check,
        "rejected credentials exit 3",
        bad.returncode == 3,
        f"exit {bad.returncode}",
    )


def check_skill(run: Run, check: Check) -> None:
    with tempfile.TemporaryDirectory(prefix="codapact-skill-") as scratch:
        done = run.call("skill", "install", "--dir", scratch)
        skill = Path(scratch) / DIST / "SKILL.md"
        expect(
            check,
            "skill install writes SKILL.md",
            done.returncode == 0 and skill.is_file(),
        )
        again = run.call("skill", "install", "--dir", scratch)
        expect(check, "a second install refreshes it", again.returncode == 0)
    brief = run.call("describe", "--brief")
    try:
        keys = set(json.loads(brief.stdout))
    except ValueError:
        keys = set()
    expect(
        check,
        "describe --brief has start, auth, exit_codes",
        {"start", "auth", "exit_codes"} <= keys,
    )
    expect(check, "doctor exits 0", run.call("doctor", profile=TOKEN).returncode == 0)


def cleanup(run: Run, keep: bool) -> None:
    for profile in (TOKEN, SESSION):
        if run.issue:
            gone = run.call(
                "issues", "delete", "--issue-id-or-key", run.issue, profile=profile
            )
            if gone.returncode == 0:
                print(f"  deleted {run.issue}")
                run.issue = ""
    if run.issue:
        print(f"  could not delete {run.issue}: delete it by hand")
    if not keep:
        for profile in (TOKEN, SESSION):
            run.call("auth", "logout", profile=profile)


# ---------------------------------------------------------------------------------- main


def report(run: Run, version: str) -> Path:
    REPORT_DIR.mkdir(exist_ok=True)
    path = REPORT_DIR / f"verify-{time.strftime('%Y%m%d-%H%M%S')}.md"
    lines = [f"# codapact-jira live verification ({version or 'latest'})", ""]
    lines += ["| # | Check | Outcome |", "| --- | --- | --- |"]
    for c in run.checks.values():
        lines.append(f"| {c.number} | {c.title} | {c.outcome} |")
    for c in run.checks.values():
        lines += ["", f"## {c.number}. {c.title}: {c.outcome}"]
        if c.skipped:
            lines.append(f"- skipped: {c.skipped}")
        lines += [f"- ok: {p}" for p in c.passed] + [f"- FAIL: {f}" for f in c.failed]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site", required=True, help="https://<team>.atlassian.net")
    parser.add_argument(
        "--project", required=True, help="a project key you may write to"
    )
    parser.add_argument(
        "--version", default="", help="the release to check (default: latest)"
    )
    parser.add_argument("--only", default="", help="comma-separated check numbers")
    parser.add_argument("--keep-profiles", action="store_true")
    args = parser.parse_args(argv)
    if shutil.which("uvx") is None:
        print("uvx is not on PATH", file=sys.stderr)
        return 2
    spec = f"{DIST}=={args.version}" if args.version else DIST
    run = Run(["uvx", "--from", spec, DIST], args.site, args.project)
    # refresh the cached copy once, as the skill does; later calls reuse it
    subprocess.run(
        ["uvx", "--refresh-package", DIST, "--from", spec, DIST, "--version"],
        check=False,
    )
    only = {int(n) for n in args.only.split(",") if n.strip()} or set(range(1, 8))
    plan: list[tuple[int, str, Callable[[Check], None]]] = [
        (7, "Release path", lambda c: check_release(run, c, args.version)),
        (1, "API token", lambda c: check_token(run, c)),
        (3, "Window sign-in on the release build", lambda c: check_window(run, c)),
        (2, "Renewal without a password", lambda c: check_renewal(run, c)),
        (4, "Markdown on the live site", lambda c: check_markdown(run, c, TOKEN)),
        (5, "Command smoke", lambda c: check_smoke(run, c, TOKEN)),
        (6, "Agent skill, describe, doctor", lambda c: check_skill(run, c)),
    ]
    try:
        for number, title, step in plan:
            if number not in only:
                continue
            check = run.checks.setdefault(number, Check(number, title))
            print(f"\n[{number}] {title}")
            try:
                step(check)
            except Failure as problem:
                expect(check, "stopped", False, str(problem))
    except KeyboardInterrupt:
        print("\nstopped by you")
    finally:
        print("\n[cleanup]")
        cleanup(run, args.keep_profiles)
    path = report(run, args.version)
    print(f"\nreport: {path}")
    return 0 if all(c.outcome != "FAIL" for c in run.checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
