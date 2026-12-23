"""check() and update().

`run_install` and `read_lock` are patched throughout rather than exercised: one
rebuilds a real virtual environment and the other clones a repository. What is
asserted instead is what reaches the install: the requirement, the pins and the
`--with` lines. `test_lock.py` runs both for real.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from conftest import StubIndex
from conftest import StubLock
from conftest import StubSource

from pyselfupdate import Config
from pyselfupdate import updater as update_module
from pyselfupdate.errors import InstallFailedError
from pyselfupdate.errors import InvalidConfigError
from pyselfupdate.errors import LocalInstallError
from pyselfupdate.errors import LockUnreadableError
from pyselfupdate.errors import NoReleaseError
from pyselfupdate.errors import NotInstalledError
from pyselfupdate.install import Pins
from pyselfupdate.updater import changelog
from pyselfupdate.updater import check
from pyselfupdate.updater import update
from pyselfupdate.updater import update_and_reexec


@pytest.fixture(autouse=True)
def lock(monkeypatch: pytest.MonkeyPatch) -> StubLock:
    stub = StubLock()
    monkeypatch.setattr(update_module, 'read_lock', stub)
    return stub


@pytest.fixture(autouse=True)
def index(monkeypatch: pytest.MonkeyPatch) -> StubIndex:
    stub = StubIndex()
    monkeypatch.setattr(update_module, 'read_index_latest', stub)
    return stub


@pytest.fixture
def held() -> list[Pins | None]:
    """The pins each install was handed, in the order `installs` records them."""
    return []


@pytest.fixture
def beside() -> list[tuple[str, ...]]:
    """The `with_requirements` each install was handed, in the order `installs` records them."""
    return []


@pytest.fixture
def installs(monkeypatch: pytest.MonkeyPatch, held: list[Pins | None], beside: list[tuple[str, ...]]) -> list[str]:
    """Records the requirements that would have been installed."""
    recorded: list[str] = []

    def record(
        requirement: str,
        quiet: bool = True,
        pins: Pins | None = None,
        with_requirements: tuple[str, ...] = (),
        source_flags: tuple[str, ...] = (),
    ) -> None:
        recorded.append(requirement)
        held.append(pins)
        beside.append(tuple(with_requirements))

    monkeypatch.setattr(update_module, 'run_install', record)
    return recorded


@pytest.fixture
def pinned(make_receipt):
    make_receipt('demo', '{ name = "demo", git = "https://github.com/x/demo.git?rev=v1.0.0" }')


def config(source: StubSource, version: str = '1.0.0') -> Config:
    return Config(tool='demo', owner='x', version=version, source=source)


def test_check_reports_a_newer_release(pinned) -> None:
    result = check(config(StubSource(tag='v2.0.0')))

    assert result.current == 'v1.0.0'
    assert result.latest == 'v2.0.0'
    assert result.update_available
    assert not result.applied


def test_check_reports_no_update_when_current(pinned) -> None:
    result = check(config(StubSource(tag='v1.0.0')))

    assert not result.update_available
    assert result.latest == 'v1.0.0'


def test_check_treats_an_older_release_as_no_update(pinned) -> None:
    """Running ahead of the published release is not a downgrade prompt."""
    result = check(config(StubSource(tag='v0.9.0'), version='2.0.0'))

    assert not result.update_available


def test_a_non_semver_tag_is_rejected(pinned) -> None:
    with pytest.raises(NoReleaseError, match='not a semantic version'):
        check(config(StubSource(tag='release-2024')))


def test_a_version_that_is_not_a_release_is_rejected(pinned) -> None:
    with pytest.raises(LocalInstallError, match='not a release version'):
        check(config(StubSource(tag='v2.0.0'), version='unknown'))


def test_config_requires_a_tool() -> None:
    with pytest.raises(InvalidConfigError, match='tool is required'):
        Config(tool='').resolved()


def test_config_requires_an_owner_without_a_custom_source() -> None:
    with pytest.raises(InvalidConfigError, match='owner is required'):
        Config(tool='demo').resolved()


def test_update_installs_the_pinned_tag(pinned, installs: list[str]) -> None:
    result = update(config(StubSource(tag='v2.0.0')))

    assert result.applied
    assert installs == ['demo @ git+https://github.com/x/demo.git@v2.0.0']


def test_update_preserves_a_prefixed_tag(make_receipt, installs: list[str], lock: StubLock) -> None:
    make_receipt('democli', '{ name = "democli", git = "https://github.com/x/monorepo.git?rev=cli/v0.3.0" }')
    source = StubSource(tag='v0.3.3', ref='cli/v0.3.3')

    update(Config(tool='democli', owner='x', version='0.3.0', source=source, tag_prefix='cli/'))

    assert installs == ['democli @ git+https://github.com/x/monorepo.git@cli/v0.3.3']
    assert lock.reads == [('https://github.com/x/monorepo.git', 'cli/v0.3.3', ())]


def test_an_update_keeps_the_tools_extras_and_what_was_installed_beside_it(
    make_receipt, installs, beside, lock: StubLock, tmp_path: Path
) -> None:
    devplugin = tmp_path / 'devplugin'
    make_receipt(
        'demo',
        '{ name = "demo", extras = ["fast"], git = "https://github.com/x/demo.git?rev=v1.0.0" }, '
        f'{{ name = "plugin", specifier = ">=1" }}, {{ name = "devplugin", editable = "{devplugin.as_posix()}" }}',
    )

    update(config(StubSource(tag='v2.0.0')))

    assert installs == ['demo[fast] @ git+https://github.com/x/demo.git@v2.0.0']
    assert lock.reads == [('https://github.com/x/demo.git', 'v2.0.0', ('fast',))]
    assert beside == [('plugin>=1', f'-e {devplugin.as_uri()}')]


def test_a_requirement_an_update_cannot_pass_back_refuses_rather_than_dropping_it(make_receipt, installs: list[str]) -> None:
    make_receipt(
        'demo',
        '{ name = "demo", git = "https://github.com/x/demo.git?rev=v1.0.0" }, { name = "plugin", virtual = "/src/plugin" }',
    )

    with pytest.raises(NotInstalledError, match='installed with plugin'):
        update(config(StubSource(tag='v2.0.0')))
    assert not installs


def test_update_and_reexec_shows_the_lock_warning_before_replacing_the_process(
    pinned, installs, lock: StubLock, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock.pins = None
    monkeypatch.setattr(update_module, 'reexec', lambda: print('reexec', file=sys.stderr))

    update_and_reexec(config(StubSource(tag='v2.0.0')))

    assert capsys.readouterr().err.splitlines() == [
        '! demo: v2.0.0 has no uv.lock, so its dependencies were installed at their newest versions',
        'reexec',
    ]


def test_update_and_reexec_shows_the_index_warning_when_the_index_leaves_nothing_to_install(
    make_receipt, installs, index: StubIndex, capsys
) -> None:
    make_receipt('demo', '{ name = "demo" }')
    index.version = '1.0.0'

    result = update_and_reexec(config(StubSource(tag='v2.0.0')))

    assert not result.applied
    assert result.index_warning
    assert result.index_warning in capsys.readouterr().err


def test_a_tag_with_no_lock_installs_unlocked_and_says_so(pinned, installs, held, lock: StubLock) -> None:
    lock.pins = None

    result = update(config(StubSource(tag='v2.0.0')))

    assert result.applied
    assert held == [None]
    assert result.lock_missing


def test_an_index_install_reads_no_lock(make_receipt, installs, held, lock: StubLock) -> None:
    make_receipt('demo', '{ name = "demo" }')

    result = update(config(StubSource(tag='v2.0.0')))

    assert installs == ['demo>=2.0.0']
    assert lock.reads == []
    assert held == [None]
    assert not result.lock_missing


def test_an_unreadable_lock_installs_nothing(pinned, installs: list[str], lock: StubLock) -> None:
    lock.error = LockUnreadableError('uv export would not read the uv.lock at v2.0.0: unsupported lock version')

    with pytest.raises(LockUnreadableError, match='unsupported lock version'):
        update(config(StubSource(tag='v2.0.0')))
    assert not installs


def test_update_is_a_no_op_when_current(pinned, installs: list[str]) -> None:
    result = update(config(StubSource(tag='v1.0.0')))

    assert not result.applied
    assert not installs


def test_update_refuses_a_local_install(make_receipt, installs: list[str]) -> None:
    make_receipt('demo', '{ name = "demo", editable = "/src/demo" }')

    with pytest.raises(LocalInstallError, match='update the checkout'):
        update(config(StubSource(tag='v2.0.0')))
    assert not installs


@pytest.mark.parametrize(
    ('git', 'tracked'),
    [
        ('https://github.com/x/demo.git', 'its default branch'),
        # uv writes `@main` as `rev=main`, the field `@v1.0.0` fills.
        ('https://github.com/x/demo.git?rev=main', 'main'),
    ],
)
def test_update_refuses_a_branch_tracking_install(make_receipt, installs: list[str], git: str, tracked: str) -> None:
    """A branch ahead of v1.0.0 builds as 1.0.0-post.3, which ranks below the release it would be replaced by."""
    make_receipt('demo', f'{{ name = "demo", git = "{git}" }}')

    with pytest.raises(LocalInstallError, match=f'installed from {tracked} rather than a release tag'):
        update(config(StubSource(tag='v1.0.0'), version='1.0.0-post.3+1a2b3c4'))
    assert not installs


def test_update_refuses_before_checking_the_source(make_receipt) -> None:
    """The receipt is read first, so a refusal costs no network request."""
    make_receipt('demo', '{ name = "demo", editable = "/tmp/demo" }')
    source = StubSource(tag='v2.0.0')

    with pytest.raises(LocalInstallError):
        update(config(source))
    assert source.calls == 0


def test_an_install_failure_propagates(pinned, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_: object, **__: object) -> None:
        raise InstallFailedError('uv tool install failed: no such ref')

    monkeypatch.setattr(update_module, 'run_install', explode)

    with pytest.raises(InstallFailedError, match='no such ref'):
        update(config(StubSource(tag='v2.0.0')))


def test_changelog_passes_through_to_the_source(pinned) -> None:
    source = StubSource(tag='v2.0.0', subjects=['feat: one', 'fix: two'])

    assert changelog(config(source), 'v1.0.0', 'v2.0.0') == ['feat: one', 'fix: two']


def test_changelog_is_empty_for_a_source_that_cannot_produce_one(pinned) -> None:
    class Bare:
        def latest_release(self):
            raise AssertionError('should not be called')

    assert changelog(Config(tool='demo', owner='x', version='1.0.0', source=Bare()), 'v1.0.0', 'v2.0.0') == []
