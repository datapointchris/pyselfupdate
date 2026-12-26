"""Checking for and applying updates."""

from __future__ import annotations

import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from typing import assert_never

from pyselfupdate import version as semver
from pyselfupdate.config import Config
from pyselfupdate.errors import LocalInstallError
from pyselfupdate.errors import NoReleaseError
from pyselfupdate.errors import NotInstalledError
from pyselfupdate.install import Installation
from pyselfupdate.install import InstallKind
from pyselfupdate.install import local_install_refused
from pyselfupdate.install import read_index_latest
from pyselfupdate.install import read_installation
from pyselfupdate.install import read_lock
from pyselfupdate.install import reexec
from pyselfupdate.install import requirement_for
from pyselfupdate.install import run_install
from pyselfupdate.source import Changeloger
from pyselfupdate.source import Release
from pyselfupdate.terminal_text import strip_control_sequences


@dataclass(frozen=True)
class Result:
    """What an update found, whether or not it installed anything."""

    # The running version, canonicalized with a leading "v".
    current: str

    # The version now installed, or the one `update` would install after a
    # `check`. Equals `current` when nothing newer can be installed. An index
    # install takes it from `index_latest` rather than from `release`.
    latest: str

    applied: bool = False

    # The newest release the source names, whether or not it is newer.
    release: Release | None = None

    metadata: dict[str, str] = field(default_factory=dict)

    # True when a git install ran unlocked because its tag carries no uv.lock.
    # An index install reads no lock, so it leaves this False.
    lock_missing: bool = False

    # For an index install, the newest version its package index serves,
    # canonicalized. Empty for any other install, which takes the release's tag.
    index_latest: str = ''

    @property
    def update_available(self) -> bool:
        return self.current != self.latest

    @property
    def warnings(self) -> tuple[str, ...]:
        """Every warning line this result carries, in the order a report prints them.

        Empty when there is nothing to warn about. A caller reporting the result
        prints these rather than naming each warning property itself.
        """
        return tuple(warning for warning in (self.lock_warning, self.index_warning) if warning)

    @property
    def lock_warning(self) -> str:
        """A line naming the tag when `lock_missing` is set, else an empty string."""
        if not self.lock_missing:
            return ''
        tag = self.release.install_ref() if self.release else self.latest
        return f'{tag} has no uv.lock, so its dependencies were installed at their newest versions'

    @property
    def index_warning(self) -> str:
        """A line naming both versions when the index serves other than the newest release, else an empty string."""
        if not self.index_latest or self.release is None:
            return ''
        released = semver.canonical(self.release.tag)
        if self.index_latest == released:
            return ''
        return f'the newest release is {released}, but the package index holds {self.index_latest}'


def check(config: Config) -> Result:
    """Report whether a newer version can be installed, without installing anything.

    Reads uv's receipt to learn where an update would come from. A git install
    takes the source's newest release, whose tag exists once the release does.
    An index install takes the newest version its index serves, which
    `read_index_latest` asks uv for. Its docstring says why the release cannot
    stand in.

    Raises `NotInstalledError` when the receipt cannot be read, and refuses no
    install the receipt describes. A caller reporting the result runs
    `require_updatable` first, as `update` does.
    `installed_from_release` says why a version alone cannot decide.
    """
    resolved = config.resolved()
    current = _current_version(resolved)
    installation = read_installation(resolved.tool)

    release = resolved.require_source().latest_release()
    latest = semver.canonical(release.tag)
    if not semver.is_valid(latest):
        raise NoReleaseError(f'tag {release.tag!r} is not a semantic version')

    index_latest = ''
    match installation.kind:
        case InstallKind.INDEX:
            served = read_index_latest(installation, timeout=resolved.timeout, allow_prerelease=resolved.allow_prerelease)
            index_latest = latest = semver.canonical(served)
            if not semver.is_valid(index_latest):
                raise NoReleaseError(f'the package index serves {resolved.tool} {served}, which is not a semantic version')
        case InstallKind.GIT | InstallKind.LOCAL:
            pass
        case _:
            assert_never(installation.kind)

    if semver.compare(latest, current) <= 0:
        latest = current
    return Result(current=current, latest=latest, release=release, index_latest=index_latest)


def require_updatable(config: Config) -> Installation:
    """The installation an update would rewrite, refusing one that must not be.

    Public because it is the only part of an update that costs nothing and can
    still refuse outright. A caller reporting what `check` found starts here,
    so `check` reports only on an install that `update` would rewrite.
    """
    resolved = config.resolved()
    installation = read_installation(resolved.tool)
    _require_updatable(installation, resolved.tag_prefix)
    return installation


def installed_from_release(installation: Installation, tag_prefix: str) -> bool:
    """Whether the running build is a release, so its version can be compared with the latest one.

    An index install is. A git install is when its revision is a release tag:
    `tag_prefix` followed by a semantic version, the form a release's
    `install_ref` takes. `Installation.revision` holds a branch or a commit in
    the same field, so only the value tells them apart.

    A build from a branch reports a version that ranks wrongly against a
    release. Versioned from git tags, a branch three commits past v1.2.3 builds
    as `1.2.3-post.3+<sha>`, a semver pre-release that ranks below the v1.2.3
    it is ahead of.
    """
    match installation.kind:
        case InstallKind.INDEX:
            return True
        case InstallKind.GIT:
            revision = installation.revision
            return revision.startswith(tag_prefix) and semver.is_valid(revision[len(tag_prefix) :])
        case InstallKind.LOCAL:
            return False
        case _:
            assert_never(installation.kind)


def install_release(config: Config, result: Result, installation: Installation, *, quiet: bool = True) -> Result:
    """Install the release `result` names, over the running one.

    A no-op returning the result unchanged when there is nothing newer. On
    success this interpreter's environment has been rewritten underneath it, so
    the caller may not import anything afterwards -- see
    `pyselfupdate.install.reexec` and `pyselfupdate.install.exit_now`.

    A git install is held to the `uv.lock` at the release's tag. A tag without
    one installs unlocked and comes back with `lock_missing` set. A lock that
    cannot be read raises `LockUnreadableError` before anything is installed.
    An index install takes `latest`, the version its index serves, as a floor.
    """
    if not result.update_available or result.release is None:
        return result

    match installation.kind:
        case InstallKind.GIT:
            ref = result.release.install_ref()
            pins = read_lock(
                installation.url, ref, extras=installation.extras, package=installation.tool, subdirectory=installation.subdirectory
            )
            lock_missing = pins is None
        case InstallKind.INDEX:
            ref, pins, lock_missing = result.latest, None, False
        case InstallKind.LOCAL:
            raise local_install_refused(installation)
        case _:
            assert_never(installation.kind)
    run_install(
        requirement_for(installation, ref),
        quiet=quiet,
        pins=pins,
        with_requirements=installation.with_requirements,
        source_flags=installation.source_flags,
    )

    return replace(result, applied=True, lock_missing=lock_missing)


def update(config: Config, *, quiet: bool = True, before_install: Callable[[Result], bool] | None = None) -> Result:
    """Check for a newer release and install it, in one call.

    A no-op returning `applied=False` when already current. Runs
    `require_updatable`, `check` and `install_release` in that order, so a
    refusal costs no request.

    `before_install` runs between the check and the install, and only when a
    newer version exists. It gets the check's `Result`, while the environment
    is still intact, so it is where a changelog is fetched or a module is
    imported. Returning False stops there, and `update` returns that result
    unapplied.
    """
    resolved = config.resolved()
    installation = require_updatable(resolved)
    result = check(resolved)
    if result.update_available and before_install is not None and not before_install(result):
        return result
    return install_release(resolved, result, installation, quiet=quiet)


def update_and_reexec(config: Config, *, quiet: bool = True) -> Result:
    """`update`, then replace this process when anything was installed.

    Returns normally only when nothing was installed; otherwise it does not
    return at all. The caller never sees the `Result` of an install, so this
    writes the result's `warnings` to stderr itself. It writes them when
    nothing was installed too, since an index that lags the newest release can
    be the reason.
    """
    result = update(config, quiet=quiet)
    for warning in result.warnings:
        print(strip_control_sequences(f'! {config.tool}: {warning}'), file=sys.stderr)
    if result.applied:
        reexec()
    return result


def changelog(config: Config, from_version: str, to_version: str) -> list[str]:
    """Commit subjects between two versions, as their authors wrote them.

    A subject can hold terminal escape sequences, which a caller strips before
    printing it. `run_update` does so itself.

    Returns an empty list when the source cannot produce one, which is not an
    error: a missing changelog must never fail an update that succeeded.
    """
    source = config.resolved().require_source()
    if not isinstance(source, Changeloger):
        return []
    return source.changelog(from_version, to_version)


def _current_version(config: Config) -> str:
    """The running version, canonicalized, rejecting one that is not a semantic version.

    An empty version, from a distribution that is not installed, fails here, and
    so does a PEP 440 form such as `1.2.3.post3.dev0`. A branch build's version
    usually parses, so `installed_from_release` refuses a branch install from
    the receipt instead.
    """
    if not config.version:
        raise LocalInstallError(
            f'{config.tool} reports no version, because no distribution named {config.package!r} is installed. '
            f'Set Config.package to the name of the distribution that ships {config.tool}'
        )
    canonical = semver.canonical(config.version)
    if not semver.is_valid(canonical):
        raise LocalInstallError(f'{config.tool} reports version {config.version!r}, which is not a release version')
    return canonical


def _require_updatable(installation: Installation, tag_prefix: str) -> None:
    if installation.kind is InstallKind.LOCAL:
        raise local_install_refused(installation)
    if not installed_from_release(installation, tag_prefix):
        raise LocalInstallError(
            f'{installation.tool} is installed from {installation.revision or "its default branch"} rather than a release tag, '
            f'so a release version cannot be compared against it. '
            f'Reinstall a release to enable updates, naming it in place of <version>: '
            f'`{_reinstall_command(installation, f"{tag_prefix}v<version>")}`'
        )
    if installation.unrebuildable:
        names = ', '.join(installation.unrebuildable)
        ref = installation.revision if installation.kind is InstallKind.GIT else '<version>'
        raise NotInstalledError(
            f'{installation.tool} was installed with {names}, which an update cannot pass back to uv and would drop. '
            f'Reinstall {installation.tool} by hand, adding {names} back to this command: '
            f'`{_reinstall_command(installation, ref)}`'
        )


def _reinstall_command(installation: Installation, ref: str) -> str:
    """The `uv tool install --force` command that reinstalls `ref` with the receipt's sources and other requirements.

    For a refusal to print, so the reader can reinstall by hand what an update
    will not.
    """
    beside: list[str] = []
    for line in installation.with_requirements:
        beside += ['--with-editable', line.removeprefix('-e ')] if line.startswith('-e ') else ['--with', line]
    return shlex.join(['uv', 'tool', 'install', '--force', *installation.source_flags, *beside, requirement_for(installation, ref)])
