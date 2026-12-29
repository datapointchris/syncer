"""Console pair and shared presentation for every command.

stdout is data, stderr is everything else: the report itself, and anything else a caller might
pipe into jq, goes to `console`; errors, hints, diagnostics and confirmations go to `err_console`.
A single warning line on stdout turns a JSON parse into a failure that does not even name itself
as a warning.

Every module renders through this pair. A module with a Console of its own bypasses the helpers
below and writes its errors to stdout, against the contract above. The icons and line helpers
live here rather than beside the git layer for the same reason: they are presentation, and
repos.py has no business importing rich to run a subprocess.
"""

from __future__ import annotations

import datetime as dt
import inspect
import json
import re
from collections.abc import Callable
from enum import StrEnum
from typing import TYPE_CHECKING
from typing import Any
from typing import NamedTuple

import typer
from rich.console import Console
from rich.markup import escape
from rich.text import Text

if TYPE_CHECKING:
    from syncer.tracking import RunSummary

# highlight=False globally: Rich's automatic highlighting colors anything that looks like a
# number or a path, which turns a report of branch names and commit counts into confetti.
console = Console(highlight=False)
err_console = Console(stderr=True, highlight=False)

# OSC up to its BEL or ST, CSI to its final byte, any other ESC sequence, then each C0 or C1 byte
# but newline and tab. Rich drops only BEL, BS, VT, FF and CR, so git's stderr, a branch name or a
# remote's message printed as it arrived could set the clipboard, retitle the window or hide the
# lines around it.
CONTROL_SEQUENCE = re.compile(
    r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]'
)


def strip_control_sequences(text: str) -> str:
    """Text syncer did not write, with nothing left in it that a terminal would act on."""
    return CONTROL_SEQUENCE.sub('', text)


def literal_markup(value: object) -> str:
    """Git's or a remote's text as Rich markup that prints it as plain characters."""
    return escape(strip_control_sequences(str(value)))


# Nerd font icons
ICON_OK = '\uf00c'
ICON_WARN = '\uf071'
ICON_ERR = '\uf00d'
ICON_DOWNLOAD = '\uf0ed'
ICON_PULL = '\uf019'
ICON_PUSH = '\uf093'
ICON_MOVE = '\uf0ec'
ICON_DOT = '\uf444'

LINE_WIDTH = 80


def clock_time(moment: dt.datetime) -> str:
    """A recorded instant as a person reads it: in this machine's zone, with its abbreviation.

    syncer records every instant in UTC, and a bare UTC clock time reads as the reader's own,
    hours off. The one formatter for a clock time on screen, so every view reads the same way.
    """
    return moment.astimezone().strftime('%b %d %H:%M %Z')


class Tally(StrEnum):
    """The attention counters, keyed rather than spelled at each site.

    The live display and the summary line count the same run seconds apart, so a counter that
    changes its name between them reads as a different measurement. Keying them is the same move
    `Refusal`/`REFUSAL_TEXT` makes for refusals, and for the same reason: a test joining two
    surfaces on an English sentence fails whenever someone rewrites the sentence, which teaches
    you to loosen the assertion instead of trusting it.
    """

    TO_SYNC = 'to_sync'
    NEEDS_YOU = 'needs_you'
    UNVERIFIED = 'unverified'


TALLY_TEXT = {
    Tally.TO_SYNC: 'to sync',
    Tally.NEEDS_YOU: 'need you',
    Tally.UNVERIFIED: 'unverified',
}

# Cyan is syncer's own work, yellow is yours, red is what could not be found out at all.
TALLY_COLOR = {
    Tally.TO_SYNC: 'cyan',
    Tally.NEEDS_YOU: 'yellow',
    Tally.UNVERIFIED: 'red',
}


class RunCounter(NamedTuple):
    """One counter of a run's summary, worded and colored the same wherever a run is shown."""

    count: Callable[[RunSummary], int]
    text: str
    color: str
    icon: str
    # Printed at zero too, so a run that moved nothing still reads as a count rather than a blank.
    always_shown: bool = False


# Every RunSummary counter, in the order a run is read: what is settled, what syncer moved, then
# what is left. The summary line and `stats` both iterate this, so a counter shows on both or on
# neither, under one word.
RUN_COUNTERS = (
    RunCounter(lambda summary: summary.synced, 'synced', 'green', ICON_OK, always_shown=True),
    RunCounter(lambda summary: summary.cloned, 'cloned', 'green', ICON_DOWNLOAD),
    RunCounter(lambda summary: summary.pulled, 'pulled', 'green', ICON_PULL),
    RunCounter(lambda summary: summary.pushed, 'pushed', 'green', ICON_PUSH),
    RunCounter(lambda summary: summary.pull_pushed, 'pull+pushed', 'green', ICON_MOVE),
    # The repos `apply` clears without you, apart from "need you", so that number is only yours.
    RunCounter(lambda summary: summary.pending, TALLY_TEXT[Tally.TO_SYNC], TALLY_COLOR[Tally.TO_SYNC], ICON_MOVE),
    RunCounter(lambda summary: summary.issues, TALLY_TEXT[Tally.NEEDS_YOU], TALLY_COLOR[Tally.NEEDS_YOU], ICON_WARN),
    # Apart from "need you", because not finding out whether there is work is not the same as
    # finding that there is.
    RunCounter(lambda summary: summary.failed, TALLY_TEXT[Tally.UNVERIFIED], TALLY_COLOR[Tally.UNVERIFIED], ICON_ERR),
)

ALL_ICONS = {ICON_OK, ICON_WARN, ICON_ERR, ICON_DOWNLOAD, ICON_PULL, ICON_PUSH, ICON_MOVE}


def display_width(text: str) -> int:
    """Calculate display width accounting for double-width nerd font icons."""
    return sum(2 if ch in ALL_ICONS else 1 for ch in text)


def status_line(icon: str, name: str, msg: str, color: str, branch: str | None = None) -> str:
    """One row padded to LINE_WIDTH: `{icon}  {name} ____ ({branch}) {msg}`.

    A name too long to leave room for the padding puts the message on an indented line of its
    own. Run on past the width, the terminal would wrap the row mid-phrase.
    """
    prefix = f'{icon}  {name} '
    if branch:
        tail = f'[blue]({branch})[/blue] [{color}]{msg}[/{color}]'
        tail_w = len(f'({branch}) {msg}')
    else:
        tail = f'[{color}]{msg}[/{color}]'
        tail_w = len(msg)
    room = LINE_WIDTH - display_width(prefix) - 1 - tail_w
    if room < 1:
        return f'[{color}]{prefix.rstrip()}[/{color}]\n    {tail}'
    return f'[{color}]{prefix}{"_" * room}[/{color}] {tail}'


SUMMARY_SEPARATOR = '  │  '


def summary_bar_lines(counters: list[str], width: int) -> list[str]:
    """Pack a summary bar's counters into lines no wider than `width`.

    A line breaks only between two counters, and the separator sits only between counters on one
    line. Left to the terminal, the bar wraps wherever the width runs out: mid-counter, or after a
    separator that then dangles at the line's end.
    """
    separator_width = display_width(SUMMARY_SEPARATOR)
    lines: list[list[str]] = []
    used = 0
    for counter in counters:
        counter_width = display_width(Text.from_markup(counter).plain)
        if lines and used + separator_width + counter_width <= width:
            lines[-1].append(counter)
            used += separator_width + counter_width
        else:
            lines.append([counter])
            used = counter_width
    return [SUMMARY_SEPARATOR.join(line) for line in lines]


def print_summary_bar(counters: list[str]) -> None:
    """Print the counters at the width the terminal reports, which Rich takes as 80 where none does."""
    for line in summary_bar_lines(counters, console.width):
        console.print(line)


def examples_epilog(*examples: tuple[str, str]) -> str:
    """A help screen's Examples block: each command beside the situation it answers.

    The commonest invocation goes first. Each pair is (command, what it is for), and every command
    must run as written, because an example is copied rather than read.
    """
    lines = [f'[cyan]{escape(command)}[/cyan] — {purpose}' for command, purpose in examples]
    return '[bold]Examples[/bold]\n\n' + '\n\n'.join(lines)


def unwrap_paragraphs(text: str) -> str:
    """Join the lines of each blank-line-separated paragraph into one line.

    Typer's rich mode joins the first paragraph's lines and keeps every line break after it, so a
    docstring wrapped to the source file's width wraps a second time on a narrower terminal and
    leaves one-word lines. One line per paragraph lets rich wrap each once, to the terminal.
    """
    paragraphs = inspect.cleandoc(text).split('\n\n')
    return '\n\n'.join(' '.join(line.strip() for line in paragraph.splitlines()) for paragraph in paragraphs)


def unwrap_help(app: typer.Typer) -> None:
    """Unwrap the help of `app`'s callback and commands, and of every sub-app under it."""
    root = app.registered_callback
    if root is not None and root.callback is not None:
        text = root.help if isinstance(root.help, str) else inspect.getdoc(root.callback)
        if text:
            root.help = unwrap_paragraphs(text)
    if isinstance(app.info.help, str):
        app.info.help = unwrap_paragraphs(app.info.help)
    for command in app.registered_commands:
        if command.callback is None:
            continue
        text = command.help if command.help is not None else inspect.getdoc(command.callback)
        if text:
            command.help = unwrap_paragraphs(text)
    for group in app.registered_groups:
        if group.typer_instance is not None:
            unwrap_help(group.typer_instance)


def emit_json(data: Any) -> None:
    """Print JSON to stdout with no markup or ANSI escapes, so it survives a pipe into jq."""
    print(json.dumps(data, indent=2, default=str))


# soft_wrap leaves wrapping to the terminal. Rich's own wrapping breaks mid-path, and these
# messages exist to hand the user a path to copy.


def error(message: str) -> None:
    err_console.print(f'[red]{message}[/red]', soft_wrap=True)


def success(message: str) -> None:
    err_console.print(f'[green]{message}[/green]', soft_wrap=True)


def hint(message: str) -> None:
    err_console.print(message, soft_wrap=True)
