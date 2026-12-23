"""Telling the user a newer release exists, and nothing else.

This layer never installs. `<tool> update` installs, and `<tool> update` is
where errors are printed; a failure here is recorded in the state file and
swallowed. That single rule is what keeps a dev checkout from printing an
update failure on every invocation.
"""

from __future__ import annotations

import atexit
import datetime as dt
import os
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Any
from typing import TextIO

from pyselfupdate import state as state_module
from pyselfupdate.config import Config
from pyselfupdate.errors import SelfUpdateError
from pyselfupdate.install import read_installation
from pyselfupdate.terminal_text import strip_control_sequences
from pyselfupdate.updater import check
from pyselfupdate.updater import installed_from_release

DEFAULT_INTERVAL = dt.timedelta(hours=24)

# The environment variables every tool honors, beside its own `<TOOL>_` forms.
# The disable switch is presence-only, any value including empty -- the
# NO_COLOR convention -- so that NO_AUTO_UPDATE=0 cannot mean "on". The interval
# gets its own name precisely so presence and value never share one variable.
_SHARED_DISABLE_VARIABLE = 'NO_AUTO_UPDATE'
_SHARED_INTERVAL_VARIABLE = 'AUTO_UPDATE_INTERVAL'

CI_VARIABLES = ('CI', 'BUILD_NUMBER', 'RUN_ID', 'GITHUB_ACTIONS', 'CODESPACES')


class Skip(Enum):
    """Why a check did not happen."""

    DISABLED = 'disabled'
    LOCAL_INSTALL = 'local-install'
    NOT_A_TTY = 'not-a-tty'
    CI = 'ci'
    INTERVAL = 'interval'
    HELP = 'help'
    FAILED = 'failed'


@dataclass(frozen=True)
class Outcome:
    """What `notify` did. Returned for tests and dashboards, not for control flow."""

    checked: bool = False
    skip: Skip | None = None
    current: str = ''
    latest: str = ''

    # The checked `Result`'s own verdict, copied rather than worked out again
    # from `current` and `latest`.
    update_available: bool = False


def notify(
    config: Config,
    *,
    interval: dt.timedelta | None = None,
    out: TextIO | None = None,
    defer: bool = True,
    interactive: bool | None = None,
    update_command: str | None = 'update',
) -> Outcome:
    """Check at most once per interval and print one line when behind.

    Never raises. Call it from a CLI's root callback and ignore the return
    value; an update notice must not be able to break the command the user
    actually typed.

    With `defer` the notice is printed at interpreter exit rather than
    immediately, so it lands after the command's own output instead of being
    buried in it.

    `interactive` overrides terminal detection. Pass False from a program that
    already knows it is writing somewhere a human will not read -- into a pager,
    a log, a structured-output mode -- since nothing about the streams
    themselves reveals that.

    `update_command` is the subcommand the notice tells the reader to run, as
    in `<tool> <update_command>`. Pass the name given to `add_update_command`
    when it is not `update`, or None for a tool with no update command, which
    prints the notice without a hint. Nothing here checks the name against the
    consumer's command tree, so a wrong one prints a hint the reader's retry
    fails on.
    """
    try:
        return _notify(
            config,
            interval=interval,
            out=out,
            defer=defer,
            interactive=interactive,
            update_command=update_command,
        )
    except SelfUpdateError:
        return Outcome(skip=Skip.FAILED)
    except Exception:  # noqa: BLE001 - a notice may never break the caller
        return Outcome(skip=Skip.FAILED)


def enabled(config: Config, *, interactive: bool | None = None) -> tuple[bool, Skip | None]:
    """Whether a check would run, without touching the network or the clock.

    For a caller that reports why a tool does or does not check, such as a
    dashboard listing installed tools or a `<tool> update --why`. The interval
    is deliberately not consulted: this answers "is this tool opted in", not "is
    it due".
    """
    # goselfupdate's order: the opt-out, the install, the terminal, CI. So a
    # development install gives that reason wherever it runs. The help check is
    # this library's own, and sits after the install check.
    if _disabled_by_env(config.tool):
        return False, Skip.DISABLED
    if _is_local_install(config):
        return False, Skip.LOCAL_INSTALL
    if _asking_for_help():
        return False, Skip.HELP
    if not (is_interactive() if interactive is None else interactive):
        return False, Skip.NOT_A_TTY
    if _in_ci():
        return False, Skip.CI
    return True, None


def _asking_for_help() -> bool:
    """Whether the command line asks for help rather than for work.

    Click and Typer run a group's callback before answering a subcommand's
    `--help`, so a notice called from that callback fires while printing a help
    screen. Nothing a notice is for happens on a help screen, and the check
    costs a releases-API call and a state write every time.

    A `--` ends the scan, because everything after it is the command's own
    argument. Skipping when it should not have costs a missed notice, which is
    the cheap direction to be wrong in.
    """
    for arg in sys.argv[1:]:
        if arg == '--':
            return False
        if arg in {'--help', '-h'}:
            return True
    return False


def _notify(
    config: Config,
    *,
    interval: dt.timedelta | None,
    out: TextIO | None,
    defer: bool,
    interactive: bool | None,
    update_command: str | None,
) -> Outcome:
    resolved = config.resolved()
    tool = resolved.tool

    allowed, reason = enabled(resolved, interactive=interactive)
    if not allowed:
        return Outcome(skip=reason)

    stored = state_module.read(tool)
    window = _interval(tool, interval)
    if not _is_due(stored, window):
        return Outcome(skip=Skip.INTERVAL)

    # Stamped before the network call, not after. gh stamps only on success, so
    # a rate-limited or offline user re-hits the API on every single invocation
    # until the window resets. The whole point of an interval is to bound the
    # request rate, and only this ordering actually does that.
    state_module.write(state_module.stamp(stored))

    try:
        result = check(resolved)
    except Exception as error:  # noqa: BLE001 - a caller's own Source can raise anything
        # An empty last_error means the check succeeded, so an error with no
        # message is recorded by its type.
        stored.last_error = str(error) or type(error).__name__
        state_module.write(stored)
        return Outcome(skip=Skip.FAILED)

    stored.last_error = ''
    stored.current_version = result.current
    stored.latest_version = result.latest
    state_module.write(stored)

    outcome = Outcome(checked=True, current=result.current, latest=result.latest, update_available=result.update_available)
    if not result.update_available:
        return outcome

    message = f'{tool} {result.latest} available (running {result.current})'
    if update_command:
        message += f' — run `{tool} {update_command}`'
    _emit(message, out=out, defer=defer)
    return outcome


def _emit(message: str, *, out: TextIO | None, defer: bool) -> None:
    stream = out or sys.stderr
    message = strip_control_sequences(message)
    if not defer:
        print(message, file=stream)
        return

    def flush() -> None:
        try:
            print(message, file=stream)
        except (OSError, ValueError):
            # The stream can be closed by the time interpreter shutdown runs.
            return

    atexit.register(flush)


def _disabled_by_env(tool: str) -> bool:
    return _SHARED_DISABLE_VARIABLE in os.environ or _tool_variable(tool, 'NO_AUTO_UPDATE') in os.environ


def _in_ci() -> bool:
    return any(name in os.environ for name in CI_VARIABLES)


def is_interactive(streams: Iterable[Any] | None = None) -> bool:
    """Both streams must be terminals.

    Checking both matters: `tool list | jq` should still be allowed to notify on
    stderr, but `tool list > file 2>&1` must not, or the notice lands in the
    file. Requiring both is the conservative reading and matches gh.

    Typed loosely rather than as TextIO: all this needs is `isatty`, the check
    below is deliberate duck-typing, and demanding the full TextIO surface
    would reject both a reasonable stand-in and the object-without-isatty
    case this is written to survive.

    `streams` exists so this can be tested without reassigning `sys.stdout`,
    which pytest's capture reinstalls between fixture setup and the test call.
    """
    for stream in streams or (sys.stdout, sys.stderr):
        try:
            if not stream.isatty():
                return False
        except (AttributeError, ValueError):
            return False
    return True


def _is_local_install(config: Config) -> bool:
    """A local, editable, or branch-tracking install must never be nagged.

    Failing closed: anything that cannot be positively identified as a pinned
    release install is treated as local, because a false negative here prints a
    wrong notice on every command in a dev checkout. `update` refuses the same
    installs, through the same `installed_from_release`.
    """
    try:
        installation = read_installation(config.tool)
    except SelfUpdateError:
        return True
    return not installed_from_release(installation, config.tag_prefix)


def _interval(tool: str, override: dt.timedelta | None) -> dt.timedelta:
    if override is not None:
        return override
    for name in (_tool_variable(tool, 'AUTO_UPDATE_INTERVAL'), _SHARED_INTERVAL_VARIABLE):
        raw = os.environ.get(name)
        if raw:
            parsed = parse_interval(raw)
            if parsed is not None:
                return parsed
    return DEFAULT_INTERVAL


def parse_interval(raw: str) -> dt.timedelta | None:
    """Parse `30m`, `24h`, `7d`, or a bare number of seconds."""
    raw = raw.strip().lower()
    if not raw:
        return None
    units = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}
    multiplier = units.get(raw[-1])
    number = raw[:-1] if multiplier else raw
    try:
        value = float(number)
    except ValueError:
        return None
    if value < 0:
        return None
    return dt.timedelta(seconds=value * (multiplier or 1))


def _is_due(stored: state_module.State, window: dt.timedelta) -> bool:
    if not stored.checked_at_epoch:
        return True
    return time.time() - stored.checked_at_epoch >= window.total_seconds()


def _tool_variable(tool: str, suffix: str) -> str:
    return f'{tool.upper().replace("-", "_")}_{suffix}'
