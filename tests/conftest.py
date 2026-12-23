"""Shared fixtures.

Everything here runs offline. `StubSource` serves fixed releases the way
goselfupdate's `stubSource` does; the real HTTP path is exercised separately in
test_github.py against a local http.server.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path

import pytest

from pyselfupdate import state
from pyselfupdate.errors import NoReleaseError
from pyselfupdate.install import Installation
from pyselfupdate.install import Pins
from pyselfupdate.notifier import CI_VARIABLES
from pyselfupdate.source import Release

# The gate and token variables a developer's own shell may hold. Cleared before
# each test so CI=1 in a terminal, or an exported NO_AUTO_UPDATE, cannot make the
# suite pass or fail for the wrong reason. The gate also reads `DEMO_` forms,
# which are not cleared, because `demo` is the tool these tests invent.
GATE_VARIABLES = (
    'NO_AUTO_UPDATE',
    'AUTO_UPDATE_INTERVAL',
    *CI_VARIABLES,
    'GITHUB_TOKEN',
    'GH_TOKEN',
)

# The variables git exports into the processes it launches, GIT_DIR and
# GIT_INDEX_FILE among them. A hook or a `git rebase --exec` run from a linked
# worktree hands them to the suite, and GIT_DIR outranks `git -C`, so the
# repositories test_lock.py builds under tmp would be initialized, committed
# and tagged in the repository running the suite instead.
GIT_REPOSITORY_VARIABLES = subprocess.run(
    ['git', 'rev-parse', '--local-env-vars'], capture_output=True, text=True, check=True
).stdout.split()


@dataclass
class StubSource:
    """A source serving a fixed release, counting how often it was asked."""

    tag: str = 'v2.0.0'
    ref: str = ''
    error: Exception | None = None
    calls: int = 0
    subjects: list[str] = field(default_factory=list)

    def latest_release(self) -> Release:
        self.calls += 1
        if self.error is not None:
            raise self.error
        if not self.tag:
            raise NoReleaseError('stub publishes no release')
        return Release(tag=self.tag, ref=self.ref or self.tag, url=f'https://example.invalid/{self.tag}')

    def changelog(self, from_ref: str, to_ref: str) -> list[str]:
        return self.subjects.copy()


@dataclass
class StubLock:
    """Stands in for `read_lock`, which clones the release's repository.

    `test_lock.py` drives the real one against real git and real uv.
    """

    pins: Pins | None = field(default_factory=lambda: Pins(constraints=('click==8.1.7',)))
    error: Exception | None = None
    reads: list[tuple[str, str, tuple[str, ...]]] = field(default_factory=list)

    def __call__(self, url: str, ref: str, *, extras: tuple[str, ...] = (), package: str = '', subdirectory: str = '') -> Pins | None:
        self.reads.append((url, ref, tuple(extras)))
        if self.error is not None:
            raise self.error
        return self.pins


@dataclass
class StubIndex:
    """Stands in for `read_index_latest`, which runs uv against an index install's package index.

    `test_lock.py` drives the real one against an index on disk.
    """

    version: str = '2.0.0'

    def __call__(self, installation: Installation, *, timeout: float, allow_prerelease: bool = False) -> str:
        return self.version


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in GATE_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    # The token command defaults to `gh auth token`, so without this the suite
    # reads the developer's own credential: it passes or fails on whether they
    # happen to be logged in, and the token reaches assertion output on failure.
    # A test that wants the default asks for it, and one that wants a token sets
    # this to a command that prints one.
    monkeypatch.setenv('GITHUB_TOKEN_COMMAND', '')


@pytest.fixture(autouse=True)
def clear_git_repository_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in GIT_REPOSITORY_VARIABLES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / 'state'
    monkeypatch.setenv('XDG_STATE_HOME', str(home))
    return home


@pytest.fixture
def uv_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tools = tmp_path / 'uv-tools'
    tools.mkdir()
    monkeypatch.setenv('UV_TOOL_DIR', str(tools))
    return tools


@pytest.fixture
def make_receipt(uv_tools: Path):
    """Writes a uv receipt of a given shape and returns the tool directory."""

    def write(tool: str, requirement: str, recorded: str = '') -> Path:
        directory = uv_tools / tool
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'uv-receipt.toml').write_text(
            f'[tool]\nrequirements = [{requirement}]\nentrypoints = []\n{recorded}',
            encoding='utf-8',
        )
        return directory

    return write


class FakeStream:
    """A writable stream that records what was written and reports its own tty-ness.

    Terminal detection is injected rather than faked by reassigning sys.stdout:
    pytest's capture reinstalls its own streams between fixture setup and the
    test call, so a monkeypatched sys.stdout silently reverts and every gate
    test would pass for the wrong reason.
    """

    def __init__(self, *, tty: bool = True) -> None:
        self.lines: list[str] = []
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty

    def write(self, text: str) -> int:
        self.lines.append(text)
        return len(text)

    def flush(self) -> None:
        return

    @property
    def text(self) -> str:
        return ''.join(self.lines)


@pytest.fixture
def out() -> FakeStream:
    """The stream a notice is written to."""
    return FakeStream()


def written_state(state_home: Path, tool: str) -> dict:
    path = state_home / tool / state.filename(state.machine())
    return json.loads(path.read_text(encoding='utf-8'))


def environ_without(*names: str) -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in names}
