"""Markdown in, Markdown out: Jira rich-text fields as Markdown instead of ADF JSON.

Jira stores descriptions, comments and other rich text as Atlassian Document Format
(ADF). With ``--doc-format markdown`` (the default; ``JIRA_DOC_FORMAT`` sets it too):

* a string in an issue's rich-text fields (``fields.description``, ``fields.environment``,
  their ``update`` ``set`` operations, a comment ``add`` body), a comment ``body`` or a
  worklog ``comment`` is converted from Markdown to ADF before it is sent; other strings
  (``historyMetadata.description``, property values, summaries) and ADF documents are not;
* every ADF document in a response is converted to Markdown.

``--doc-format adf`` sends and returns ADF unchanged. Conversion uses adflux with its Jira
profile (Jira emoji, panels as ``> [!NOTE]`` alerts, ``:status[...]``...); run
``uvx adflux syntax`` for the dialect.
"""

from __future__ import annotations

import argparse
import functools
import os
import sys
from typing import Any

from adflux import AdfluxError, to_markdown
from adflux import to_adf as _to_adf
from codapact.runtime.errors import ValidationError

PROFILE = "jira"
CHOICES = ("markdown", "adf")


def to_adf(markdown: str, profile: str) -> dict[str, Any]:
    """Markdown to ADF; Markdown adflux cannot read is a usage error, not a crash."""
    try:
        return _to_adf(markdown, profile)
    except AdfluxError as error:
        raise usage(f"cannot convert the Markdown: {error}") from None


def is_adf(value: Any) -> bool:
    """Whether ``value`` is an ADF document."""
    return (
        isinstance(value, dict)
        and value.get("type") == "doc"
        and isinstance(value.get("content"), list)
        and "version" in value
    )


def to_wire(value: Any, path: tuple[str, ...]) -> Any:
    """Convert the Markdown string at ``path`` (``*``: each list item) to ADF.

    Only that exact place changes; a value already ADF, or not a string, is left alone.
    """
    if not path:
        return to_adf(value, PROFILE) if isinstance(value, str) else value
    key, rest = path[0], path[1:]
    if key == "*":
        return [to_wire(v, rest) for v in value] if isinstance(value, list) else value
    if isinstance(value, dict) and key in value:
        return {**value, key: to_wire(value[key], rest)}
    return value


def from_wire(value: Any) -> Any:
    """Convert every ADF document in ``value`` to Markdown, recursively."""
    if is_adf(value):
        try:
            return to_markdown(value, PROFILE)
        except AdfluxError:
            return value  # doc-shaped JSON that is not ADF (an entity property, say)
    if isinstance(value, dict):
        return {k: from_wire(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_wire(v) for v in value]
    return value


# Operations whose request bodies carry ADF. Elsewhere ``description`` and friends are
# plain strings (project, field and scheme descriptions), so they are left alone.
SLOTS: dict[str, tuple[str, ...]] = {
    "create_issue": ("fields", "description"),
    "edit_issue": ("fields", "description"),
    "add_comment": ("body",),
    "update_comment": ("body",),
    "add_worklog": ("comment",),
    "update_worklog": ("comment",),
}
# Where each operation's request body carries ADF (paths below ``body``; ``*`` is each
# item of a list). ``fields`` and ``update`` are free-form maps keyed by Jira field id.
ISSUE_PATHS: tuple[tuple[str, ...], ...] = (
    ("fields", "description"),
    ("fields", "environment"),
    ("update", "description", "*", "set"),
    ("update", "environment", "*", "set"),
    ("update", "comment", "*", "add", "body"),
    ("update", "worklog", "*", "add", "comment"),
)
RICH_TEXT: dict[str, tuple[tuple[str, ...], ...]] = {
    "create_issue": ISSUE_PATHS,
    "edit_issue": ISSUE_PATHS,
    "do_transition": ISSUE_PATHS,
    # the Python field name or Jira's own: the hook runs before the body is encoded
    "create_issues": tuple(
        (name, "*", *path) for name in ("issue_updates", "issueUpdates") for path in ISSUE_PATHS
    ),
    "add_comment": (("body",),),
    "update_comment": (("body",),),
    "add_worklog": (("comment",),),
    "update_worklog": (("comment",),),
    "link_issues": (("comment", "body"),),
}


def usage(message: str) -> ValidationError:
    """An input error the CLI reports as a usage error (exit 2, structured with JSON)."""
    return ValidationError("--markdown", message)


def _slot(operation: Any) -> tuple[str, ...]:
    """Where ``--markdown`` goes in this operation's request body."""
    try:
        return SLOTS[str(getattr(operation, "name", ""))]
    except KeyError:
        raise usage("is for creating or editing issues, comments and worklogs") from None


class MarkdownHook:
    """Call hook that converts rich text between Markdown and ADF."""

    def __init__(self, markdown: str | None = None) -> None:
        self.markdown = markdown

    def before(self, operation: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.markdown is not None:
            path = _slot(operation)
            body = arguments.get("body")
            if body is not None and not isinstance(body, dict):
                raise usage("needs a JSON object body")
            request = dict(body or {})
            target = request
            for key in path[:-1]:
                inner = target.get(key)
                if inner is not None and not isinstance(inner, dict):
                    raise usage(f"needs --{key.replace('_', '-')} to be a JSON object")
                target[key] = dict(inner or {})
                target = target[key]
            target[path[-1]] = self.markdown
            arguments = {**arguments, "body": request}
        paths = RICH_TEXT.get(str(getattr(operation, "name", "")), ())
        body = arguments.get("body")
        if not paths or not isinstance(body, dict):
            return arguments
        for path in paths:
            body = to_wire(body, path)
        return {**arguments, "body": body}

    def after(self, operation: Any, result: Any) -> Any:
        del operation
        return from_wire(result)


class Extension:
    """``cli.extensions`` entry: the ``--doc-format`` option."""

    def __init__(self, runtime: Any) -> None:
        self.prefix = getattr(runtime, "env_prefix", "JIRA")

    def add_options(self, group: argparse._ArgumentGroup, hidden: bool) -> None:
        group.add_argument(
            "--doc-format",
            choices=CHOICES,
            default=argparse.SUPPRESS,
            help=argparse.SUPPRESS
            if hidden
            else f"rich text as markdown (default) or raw adf JSON (env {self.prefix}_DOC_FORMAT)",
        )
        group.add_argument(
            "--markdown",
            metavar="TEXT|@FILE|@-",
            default=argparse.SUPPRESS,
            help=argparse.SUPPRESS
            if hidden
            else "issue description, comment or worklog text as Markdown (text, @file, @- for stdin)",
        )

    def format(self, args: argparse.Namespace) -> str:
        chosen = getattr(args, "doc_format", None) or os.environ.get(f"{self.prefix}_DOC_FORMAT") or "markdown"
        if chosen not in CHOICES:
            raise ValidationError("--doc-format", f"{self.prefix}_DOC_FORMAT must be markdown or adf")
        return chosen

    def hooks(self, args: argparse.Namespace) -> list[Any]:
        markdown = _read(getattr(args, "markdown", None))
        if self.format(args) != "markdown":
            if markdown is not None:
                raise usage("needs --doc-format markdown")
            return []
        return [MarkdownHook(markdown)]

    def notes(self) -> list[str]:
        return [
            (
                "Rich text (issue description and environment, comment body, worklog comment) "
                "is Markdown in and out; --markdown TEXT|@file|@- sets an issue description, "
                "comment or worklog; --doc-format adf sends and returns ADF JSON. "
                "Dialect: uvx adflux syntax."
            ),
        ]


def _read(value: str | None) -> str | None:
    if value is None:
        return None
    if value == "@-":
        import sys

        try:  # UTF-8 like @file, whatever the console's code page
            return sys.stdin.buffer.read().decode("utf-8")
        except UnicodeError as error:
            raise usage(f"stdin is not UTF-8: {error}") from None
    if value.startswith("@"):
        from pathlib import Path

        try:
            return Path(value[1:]).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise usage(f"cannot read {value[1:]}: {getattr(error, 'strerror', None) or error}") from None
    return value


DEPRECATION = (
    "warning: codapact-jira is deprecated and no longer maintained. "
    "Use codapact-atlassian instead: `uvx codapact-atlassian jira ...` "
    "(saved logins carry over). See https://github.com/mikejhill/codapact-atlassian"
)



@functools.cache
def _warn_deprecated() -> None:
    print(DEPRECATION, file=sys.stderr)


def extension(runtime: Any) -> Extension:
    """Factory named in ``cli.extensions``."""
    _warn_deprecated()
    return Extension(runtime)
