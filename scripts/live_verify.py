"""Live verification of a released codapact-jira against a real Jira Cloud site.

Run by hand by the account owner, never in CI. It runs the released CLI through uvx, does
the automatic checks itself and stops for the steps only a person can do (typing a token
or password, approving a second factor). It never reads, stores or types a secret: every
credential prompt is the CLI's own, in this terminal or in its browser window.

    python scripts/live_verify.py --site https://<team>.atlassian.net --project SAM1 \
        [--version X.Y.Z] [--only 1,4,5] [--issue-type Task] [--keep-profiles]

Writes to the project: creates two issues (pagination needs two), comments, logs work,
attaches a file, transitions one, then deletes both, each with the profile that created
it. Signs in to fresh profiles (verify-token-<time>, verify-session-<time>) and logs out
of them at the end unless --keep-profiles; a profile given with --token-profile or
--session-profile is used but never logged out. Jira settings in the environment
(JIRA_*) are ignored, and saved secrets go only to the OS keyring.

The checks (numbers match the verification list):

1. API token: auth login --scheme basic --save-secret, doctor, read, write.
2. Renewal without a password: auth renew --scheme session with no terminal input.
   Right after a window sign-in the session is still live, so this shows reuse. For a
   real renewal, run with --keep-profiles (cleanup then keeps the session), and run
   ``--only 2 --keep-profiles`` again once the site session has expired.
3. Window sign-in on the release build: auth login --scheme session, doctor.
4. Markdown on the live site: Markdown in, stored ADF equals what the release's adflux
   writes, Markdown back.
5. Command smoke: JQL pagination, transition, worklog, comment, attachment, HTTP 404 and
   401 with their exit codes.
6. Agent skill: skill install into a scratch directory, describe, doctor.
7. Release path: the version is on PyPI and uvx runs it.

The report (command names, exit codes and HTTP statuses only: no secrets, no error text,
no issue content) goes to .live/verify-<time>.md. Exit 0 if every selected check passed;
1 if one failed; 3 if none failed but one could not show its behaviour (a session reused
rather than renewed, issues not yet searchable); 130 if interrupted.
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
STAMP = time.strftime("%Y%m%d%H%M%S")
CHECKS = range(1, 8)
TIMEOUT = 300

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

# what the release's own adflux writes for MARKDOWN, and whether Jira's copy equals it
COMPARE = """
import json, sys
from importlib.metadata import version
import adflux
md, stored = json.load(sys.stdin)
wanted = adflux.to_adf(md, "jira")
same = stored is not None and adflux.canonical(stored) == adflux.canonical(wanted)
print(json.dumps({"same": same, "version": version("adflux")}))
"""


@dataclass
class Check:
    number: int
    title: str
    passed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    skipped: str = ""
    unproven: list[str] = field(default_factory=list)
    """What ran but could not show the behaviour (a live session reused, not renewed)."""

    @property
    def outcome(self) -> str:
        if self.skipped:
            return "skipped"
        if self.failed or not (self.passed or self.unproven):
            return "FAIL"
        return "not shown" if self.unproven else "pass"


class Failure(Exception):
    """A check cannot go on; the message is safe for the report."""


@dataclass
class Result:
    """What the report may keep of one CLI call: never its output text."""

    code: int
    stdout: str = ""
    status: int | None = None
    kind: str = ""

    def __str__(self) -> str:
        parts = [f"exit {self.code}"]
        if self.status is not None:
            parts.append(f"HTTP {self.status}")
        if self.kind:
            parts.append(self.kind)
        return ", ".join(parts)


@dataclass
class Run:
    cli: list[str]
    spec: str
    site: str
    project: str
    checks: dict[int, Check] = field(default_factory=dict)
    issue_type: str = "Task"
    issues: dict[str, str] = field(default_factory=dict)
    """Each issue this run created, with the profile that created it (for deletion)."""
    logged_in: set[str] = field(default_factory=set)
    token: str = f"verify-token-{STAMP}"
    session: str = f"verify-session-{STAMP}"
    saved: set[str] = field(default_factory=set)
    """Profiles holding a saved secret, usable or not (cleanup logs them out)."""
    owned: set[str] = field(default_factory=set)
    """Profile names this run made up (fresh, so logging out removes nothing older)."""
    interrupted: bool = False

    def signed_in(self) -> str:
        """The profile to write with: one this run signed in to, else the token profile."""
        return next(
            (p for p in (self.token, self.session) if p in self.logged_in), self.token
        )

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """No Jira settings from this environment; saved secrets go to the OS keyring only."""
        clean = {
            k: v for k, v in os.environ.items() if not k.upper().startswith("JIRA_")
        }
        return {**clean, "JIRA_CREDENTIAL_STORE": "keyring", **(extra or {})}

    def command(self, args: Sequence[str], profile: str) -> list[str]:
        base = [*self.cli, "--base-url", self.site, "--error-format", "json"]
        return base + (["--profile", profile] if profile else []) + list(args)

    def call(
        self,
        *args: str,
        profile: str = "",
        env: dict[str, str] | None = None,
    ) -> Result:
        """Run the CLI with no terminal input; keep only exit code, status and error type."""
        name = " ".join(a for a in args[:2] if not a.startswith("-"))
        try:
            done = subprocess.run(
                self.command(args, profile),
                input="",
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=self.env(env),
                check=False,
                timeout=TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            raise Failure(f"`{name}` took over {TIMEOUT} s") from None
        result = Result(done.returncode, done.stdout)
        for line in reversed(done.stderr.splitlines()):
            try:
                error = json.loads(line).get("error")
            except (ValueError, AttributeError):
                continue
            if isinstance(error, dict):
                result.status = error.get("status")
                result.kind = str(error.get("type") or "")
                break
        return result

    def interactive(self, *args: str, profile: str) -> int:
        """Run the CLI in this terminal, so its own prompts and window reach the person."""
        command = [*self.cli, "--base-url", self.site, "--profile", profile, *args]
        return subprocess.run(command, env=self.env(), check=False).returncode

    def json(self, *args: str, profile: str) -> Any:
        name = " ".join(a for a in args[:2] if not a.startswith("-"))
        result = self.call(*args, "--output", "json", profile=profile)
        if result.code != 0:
            raise Failure(f"`{name}`: {result}")
        try:
            return json.loads(result.stdout or "null")
        except ValueError:
            raise Failure(f"`{name}` exited 0 with output that is not JSON") from None


def pick(data: Any, *names: str) -> Any:
    """The first of ``names`` in ``data`` (the CLI may give wire or Python field names)."""
    if isinstance(data, dict):
        for name in names:
            if name in data:
                return data[name]
    return None


def expect(check: Check, label: str, ok: bool, detail: object = "") -> bool:
    text = label + (f" ({detail})" if detail != "" else "")
    (check.passed if ok else check.failed).append(text)
    print(f"  {'ok  ' if ok else 'FAIL'} {text}")
    return ok


def note(check: Check, text: str) -> None:
    check.notes.append(text)
    print(f"  note {text}")


def person(text: str) -> None:
    print(f"\n>>> {text}")
    input(">>> Press Enter to start (Ctrl-C to stop). ")


# ------------------------------------------------------------------------------- checks


def latest_version() -> str:
    try:
        with urllib.request.urlopen(
            f"https://pypi.org/pypi/{DIST}/json", timeout=30
        ) as reply:
            return str(json.load(reply)["info"]["version"])
    except Exception as error:  # noqa: BLE001 - reported by the caller
        raise Failure(f"cannot read PyPI ({type(error).__name__})") from None


def check_release(run: Run, check: Check, version: str) -> None:
    try:
        url = f"https://pypi.org/pypi/{DIST}/{version}/json"
        with urllib.request.urlopen(url, timeout=30) as reply:
            found = json.load(reply)["info"]["version"]
        expect(check, f"PyPI has {DIST} {version}", found == version)
    except Exception as error:  # noqa: BLE001 - reported, not raised
        expect(check, f"PyPI has {DIST} {version}", False, type(error).__name__)
    done = run.call("--version")
    expect(
        check,
        "uvx runs it and reports that version",
        done.code == 0 and version in done.stdout,
        done,
    )


def check_token(run: Run, check: Check) -> None:
    person(
        "The CLI asks for your Atlassian email and an API token (from"
        " https://id.atlassian.com/manage-profile/security/api-tokens). Type them at its"
        " prompts. --save-secret keeps the token in your keyring for this run's profile,"
        " so the checks that follow can use it without asking; it is removed at the end."
    )
    code = run.interactive(
        "auth", "login", "--scheme", "basic", "--save-secret", profile=run.token
    )
    if not expect(
        check, "auth login --scheme basic --save-secret", code == 0, f"exit {code}"
    ):
        return
    run.saved.add(
        run.token
    )  # a secret is saved: log it out at the end, whatever happens
    done = run.call("doctor", profile=run.token)
    if not expect(check, "doctor exits 0", done.code == 0, done):
        if done.status == 401:
            note(
                check,
                "HTTP 401: Jira refused the email and token. Use an API token (not your"
                ' password) made with "Create API token" (a token with scopes works only'
                " through api.atlassian.com, not the site URL).",
            )
        return  # later checks must not write as this profile: Jira treats it as anonymous
    run.logged_in.add(run.token)
    me = run.json("myself", "get-current-user", profile=run.token)
    expect(check, "read: myself", bool(pick(me, "accountId", "account_id")))
    create_issues(run, check, run.token)
    expect(check, "write: create issues", len(run.issues) == 2, len(run.issues))


def check_window(run: Run, check: Check) -> None:
    person(
        "A browser window opens. The CLI fills in your email; type your password and"
        " approve any second factor in the window. It closes by itself once you are in."
    )
    code = run.interactive("auth", "login", "--scheme", "session", profile=run.session)
    if not expect(
        check, "auth login --scheme session (window)", code == 0, f"exit {code}"
    ):
        return
    run.saved.add(run.session)
    run.logged_in.add(run.session)
    done = run.call("doctor", profile=run.session)
    expect(check, "doctor exits 0", done.code == 0, done)
    me = run.json("myself", "get-current-user", profile=run.session)
    expect(check, "read with the session", bool(pick(me, "accountId", "account_id")))


def check_renewal(run: Run, check: Check) -> None:
    # no terminal input: a password prompt would fail, so success means none was needed
    renewed = run.json("auth", "renew", "--scheme", "session", profile=run.session)
    outcome = str(pick(renewed, "renewal") or "")
    if outcome == "unchanged":
        check.unproven.append("auth renew reused the live session: renewal not shown")
        print("  ...  auth renew reused the live session: renewal not shown")
        note(
            check,
            "for a real renewal, run with --keep-profiles (cleanup then keeps the session), "
            "then --only 2 --session-profile <that profile> once the site session expired",
        )
    else:
        expect(
            check, "auth renew without a window or input", outcome == "renewed", outcome
        )
    rows = run.json("auth", "status", profile=run.session)
    session = [r for r in rows or [] if pick(r, "scheme") == "session"]
    no_password = bool(session) and all("renewal" not in r for r in session)
    expect(check, "no saved password (the person types it)", no_password)
    done = run.call("myself", "get-current-user", profile=run.session)
    expect(check, "read after renewal", done.code == 0, done)


def create_issues(run: Run, check: Check, profile: str) -> None:
    """Two issues: the first gets the rich Markdown, both make JQL paging possible."""
    with tempfile.TemporaryDirectory(prefix="live-verify-") as scratch:
        md = Path(scratch) / "description.md"
        md.write_text(MARKDOWN, encoding="utf-8")
        while len(run.issues) < 2:
            fields = {
                "project": {"key": run.project},
                "issuetype": {"name": run.issue_type},
                "summary": f"codapact-jira live verify {time.strftime('%Y-%m-%d %H:%M')}",
            }
            made = run.json(
                "issues",
                "create",
                "--fields",
                json.dumps(fields),
                "--markdown",
                f"@{md}",
                profile=profile,
            )
            key = str(pick(made, "key") or "")
            if not key:
                raise Failure("issues create returned no key")
            run.issues[key] = profile
    note(check, f"created {', '.join(run.issues)}")


def searchable(run: Run, profile: str) -> bool:
    """Whether search (the endpoint under test) sees every new issue; Jira indexes later."""
    jql = f"key in ({', '.join(run.issues)})"
    args = (
        "issue-search",
        "search-issues",
        "--jql",
        jql,
        "--fields",
        "key",
        "--max-results",
        "10",
    )
    for _ in range(20):
        found = run.json(*args, profile=profile)
        if {str(pick(i, "key")) for i in pick(found, "issues") or []} >= set(
            run.issues
        ):
            return True
        time.sleep(3)
    return False


def compare_adf(run: Run, stored: Any) -> dict[str, Any]:
    """Run COMPARE with the release's own dependencies (its adflux), not this machine's."""
    command = [
        "uv",
        "run",
        "--no-project",
        "--quiet",
        "--with",
        run.spec,
        "python",
        "-c",
        COMPARE,
    ]
    try:
        done = subprocess.run(
            command,
            input=json.dumps([MARKDOWN, stored]),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=run.env(),
            check=False,
            timeout=TIMEOUT,
        )
        return (
            json.loads(done.stdout.strip().splitlines()[-1])
            if done.returncode == 0
            else {}
        )
    except (subprocess.TimeoutExpired, ValueError, IndexError):
        return {}


def check_markdown(run: Run, check: Check, profile: str) -> None:
    # the reference environment first, so a missing one creates nothing in Jira
    probe = compare_adf(run, None)
    if not expect(
        check,
        "the release's adflux is available",
        "version" in probe,
        probe.get("version", ""),
    ):
        return
    if not run.issues:
        create_issues(run, check, profile)
    issue = next(iter(run.issues))
    stored = run.json(
        "issues",
        "get",
        "--issue-id-or-key",
        issue,
        "--doc-format",
        "adf",
        "--query",
        "fields.description",
        profile=profile,
    )
    expect(
        check,
        "Jira stored exactly the ADF adflux wrote",
        bool(compare_adf(run, stored).get("same")),
    )
    back = run.call(
        "issues",
        "get",
        "--issue-id-or-key",
        issue,
        "--query",
        "fields.description",
        "--output",
        "raw",
        profile=profile,
    )
    for piece in ("> [!NOTE]", ":status[DONE]", "```python", "- [x]", ":check_mark:"):
        expect(
            check,
            f"Markdown back keeps {piece}",
            back.code == 0 and piece in back.stdout,
        )


def check_paging(run: Run, check: Check, profile: str) -> None:
    jql = f"key in ({', '.join(run.issues)}) ORDER BY key"
    page = [
        "issue-search",
        "search-issues",
        "--jql",
        jql,
        "--max-results",
        "1",
        "--fields",
        "key",
    ]
    first = run.json(*page, profile=profile)
    token = pick(first, "nextPageToken", "next_page_token")
    if expect(check, "JQL page 1 of 2 has a next-page token", bool(token)):
        second = run.json(*page, "--next-page-token", str(token), profile=profile)
        items = (pick(first, "issues") or []) + (pick(second, "issues") or [])
        keys = sorted(str(pick(i, "key")) for i in items)
        expect(check, "JQL page 2 is the other issue", keys == sorted(run.issues))


def check_smoke(run: Run, check: Check, profile: str) -> None:
    if len(run.issues) < 2:
        create_issues(run, check, profile)
    issue = next(iter(run.issues))
    if searchable(run, profile):
        check_paging(run, check, profile)
    else:
        check.unproven.append("JQL paging: Jira did not index both issues within 60 s")
        print("  ...  Jira did not index both issues within 60 s: paging not shown")
    moves = run.json(
        "issues", "list-transitions", "--issue-id-or-key", issue, profile=profile
    )
    options = pick(moves, "transitions") or []
    if expect(check, "list transitions", bool(options), len(options)):
        go = json.dumps({"id": str(pick(options[0], "id"))})
        done = run.call(
            "issues",
            "do-transition",
            "--issue-id-or-key",
            issue,
            "--transition",
            go,
            profile=profile,
        )
        expect(check, "do a transition", done.code == 0, done)
    done = run.call(
        "issue-worklogs",
        "add-worklog",
        "--issue-id-or-key",
        issue,
        "--time-spent-seconds",
        "60",
        "--started",
        time.strftime("%Y-%m-%dT%H:%M:%S.000%z"),
        profile=profile,
    )
    expect(check, "add a worklog", done.code == 0, done)
    done = run.call(
        "issue-comments",
        "add-comment",
        "--issue-id-or-key",
        issue,
        "--markdown",
        "Comment :tick:",
        profile=profile,
    )
    expect(check, "add a Markdown comment", done.code == 0, done)
    with tempfile.TemporaryDirectory(prefix="live-verify-") as scratch:
        attachment = Path(scratch) / "live-verify.txt"
        attachment.write_text("attached by live_verify\n", encoding="utf-8")
        done = run.call(
            "issue-attachments",
            "add-attachment",
            "--issue-id-or-key",
            issue,
            "--body",
            f"@{attachment}",
            profile=profile,
        )
    expect(check, "add an attachment", done.code == 0, done)
    missing = run.call(
        "issues", "get", "--issue-id-or-key", f"{run.project}-99999999", profile=profile
    )
    expect(
        check, "HTTP 404 exits 1", missing.code == 1 and missing.status == 404, missing
    )
    bad = run.call(
        "myself",
        "get-current-user",
        env={
            "JIRA_BASIC_USERNAME": "nobody@example.invalid",
            "JIRA_BASIC_PASSWORD": "invalid",
        },
    )
    expect(check, "HTTP 401 exits 3", bad.code == 3 and bad.status == 401, bad)


def check_skill(run: Run, check: Check) -> None:
    with tempfile.TemporaryDirectory(prefix="codapact-skill-") as scratch:
        done = run.call("skill", "install", "--dir", scratch)
        skill = Path(scratch) / DIST / "SKILL.md"
        expect(
            check,
            "skill install writes SKILL.md",
            done.code == 0 and skill.is_file(),
            done,
        )
        again = run.call("skill", "install", "--dir", scratch)
        expect(check, "a second install refreshes it", again.code == 0, again)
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
    profile = next((p for p in (run.token, run.session) if p in run.logged_in), "")
    done = run.call("doctor", profile=profile)
    expect(
        check, f"doctor exits 0 ({profile or 'default profile'})", done.code == 0, done
    )


def cleanup(run: Run, keep: bool) -> Check:
    check = Check(0, "Cleanup")
    for issue, profile in list(run.issues.items()):
        args = ("issues", "delete", "--issue-id-or-key", issue, "--yes")
        try:
            done = run.call(*args, profile=profile)
        except Failure as problem:
            expect(check, f"delete {issue} (delete it by hand)", False, str(problem))
            continue
        if expect(
            check, f"delete {issue}", done.code == 0, "" if done.code == 0 else done
        ):
            del run.issues[issue]
    profiles = sorted(
        (run.logged_in | run.saved) & run.owned
    )  # never a profile this run did not make
    if not keep:
        for profile in profiles:
            try:
                done = run.call("auth", "logout", profile=profile)
                expect(check, f"logged out of {profile}", done.code == 0, done)
            except Failure as problem:
                expect(check, f"log out of {profile}", False, str(problem))
    if not check.passed and not check.failed:
        check.skipped = "nothing to clean up"
    return check


# ---------------------------------------------------------------------------------- main


def report(run: Run, version: str) -> Path:
    REPORT_DIR.mkdir(exist_ok=True)
    path = REPORT_DIR / f"verify-{time.strftime('%Y%m%d-%H%M%S')}.md"
    checks = list(run.checks.values())
    lines = [f"# codapact-jira {version} live verification", ""]
    if run.interrupted:
        lines += ["**Interrupted:** later checks did not run.", ""]
    lines += ["| # | Check | Outcome |", "| --- | --- | --- |"]
    lines += [f"| {c.number or '-'} | {c.title} | {c.outcome} |" for c in checks]
    for c in checks:
        lines += ["", f"## {c.number or '-'}. {c.title}: {c.outcome}"]
        if c.skipped:
            lines.append(f"- skipped: {c.skipped}")
        lines += [f"- ok: {p}" for p in c.passed] + [f"- FAIL: {f}" for f in c.failed]
        lines += [f"- note: {n}" for n in c.notes]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def checks_arg(text: str) -> set[int]:
    try:
        chosen = {int(n) for n in text.split(",") if n.strip()}
    except ValueError:
        raise argparse.ArgumentTypeError("a comma-separated list of 1-7") from None
    if not chosen or not chosen <= set(CHECKS):
        raise argparse.ArgumentTypeError("a comma-separated list of 1-7")
    return chosen


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--site", required=True, help="https://<team>.atlassian.net")
    parser.add_argument(
        "--project", required=True, help="a project key you may write to"
    )
    parser.add_argument(
        "--version", default="", help="the release to check (default: latest on PyPI)"
    )
    parser.add_argument(
        "--only", type=checks_arg, default=set(CHECKS), help="check numbers, e.g. 1,4,5"
    )
    parser.add_argument(
        "--issue-type",
        default="Task",
        help="a type the project can create (default Task)",
    )
    parser.add_argument(
        "--token-profile",
        help="reuse a saved token profile (never logged out by this run)",
    )
    parser.add_argument(
        "--session-profile",
        help="reuse a saved session profile, e.g. for a later --only 2",
    )
    parser.add_argument("--keep-profiles", action="store_true")
    args = parser.parse_args(argv)
    for tool in ("uv", "uvx"):
        if shutil.which(tool) is None:
            print(f"{tool} is not on PATH", file=sys.stderr)
            return 2
    try:
        version = args.version or latest_version()
    except Failure as problem:  # the release path failed: say so in a report too
        run = Run([], DIST, args.site, args.project)
        run.checks[7] = Check(7, "Release path", failed=[f"latest release: {problem}"])
        print(f"\nreport: {report(run, 'latest')}")
        return 1
    spec = f"{DIST}=={version}"
    run = Run(["uvx", "--from", spec, DIST], spec, args.site, args.project)
    run.issue_type = args.issue_type
    run.owned = {
        name
        for name, given in (
            (run.token, args.token_profile),
            (run.session, args.session_profile),
        )
        if not given
    }
    run.token = args.token_profile or run.token
    run.session = args.session_profile or run.session
    # refresh the cached copy once, as the skill does; later calls reuse it
    subprocess.run(
        ["uvx", "--refresh-package", DIST, "--from", spec, DIST, "--version"],
        check=False,
    )
    plan: list[tuple[int, str, Callable[[Check], None]]] = [
        (7, "Release path", lambda c: check_release(run, c, version)),
        (1, "API token", lambda c: check_token(run, c)),
        (3, "Window sign-in on the release build", lambda c: check_window(run, c)),
        (2, "Renewal without a password", lambda c: check_renewal(run, c)),
        (
            4,
            "Markdown on the live site",
            lambda c: check_markdown(run, c, run.signed_in()),
        ),
        (5, "Command smoke", lambda c: check_smoke(run, c, run.signed_in())),
        (6, "Agent skill, describe, doctor", lambda c: check_skill(run, c)),
    ]
    try:
        for number, title, step in plan:
            if number not in args.only:
                continue
            check = run.checks.setdefault(number, Check(number, title))
            print(f"\n[{number}] {title}")
            try:
                step(check)
            except Failure as problem:
                expect(check, "stopped", False, str(problem))
            except Exception as error:  # noqa: BLE001 - recorded by type only, run goes on
                expect(
                    check, "stopped by an unexpected error", False, type(error).__name__
                )
    except KeyboardInterrupt:
        run.interrupted = True
        print("\nstopped by you")
    finally:
        print("\n[cleanup]")
        try:
            run.checks[0] = cleanup(run, args.keep_profiles)
        except Exception as error:  # noqa: BLE001 - the report must still be written
            run.checks[0] = Check(
                0, "Cleanup", failed=[f"cleanup failed ({type(error).__name__})"]
            )
        path = report(run, version)
        print(f"\nreport: {path}")
    if run.interrupted:
        return 130
    outcomes = {c.outcome for c in run.checks.values()}
    return 1 if "FAIL" in outcomes else 3 if "not shown" in outcomes else 0


if __name__ == "__main__":
    sys.exit(main())
