"""What to update, and how to reach it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from dataclasses import fields
from dataclasses import replace

from pyselfupdate.errors import InvalidConfigError
from pyselfupdate.github import DEFAULT_TIMEOUT
from pyselfupdate.github import GitHubSource
from pyselfupdate.install import current_version
from pyselfupdate.source import Source


@dataclass
class Config:
    """Describes one updatable tool.

    `tool` is required, and so is `owner` unless `source` is given. Everything
    else has a working default or is derived from those two, so the common case
    is `Config(tool='mytool', owner='you')`.
    """

    # The uv tool name. Names the receipt directory, the entry point, and the
    # state file, and is what appears in messages.
    tool: str

    # The GitHub owner of the repository that publishes releases. Required
    # unless `source` is given.
    owner: str = ''

    # The GitHub repository that publishes releases. Defaults to `tool`.
    repo: str = ''

    # The distribution name to read the running version from, when it differs
    # from the tool name. Defaults to `tool`.
    package: str = ''

    # The running version. Defaults to the installed distribution's metadata,
    # which is correct for anything installed as a uv tool.
    version: str = ''

    # A GitHub token set in code, tried before every other credential. Leave it
    # empty to take the environment's, as the README's Authentication section
    # describes.
    token: str = ''

    # Resolves a token when `token` is empty and neither $GITHUB_TOKEN nor
    # $GH_TOKEN is set. Called only when a request is about to be made, so a
    # credential that costs a `gh auth token` subprocess is not paid for on the
    # invocations where the notify gate declines to check.
    token_func: Callable[[], str] | None = None

    # Seconds that each read a check makes may take: the release source's
    # request, and for an index install uv's read of the package index.
    timeout: float = DEFAULT_TIMEOUT

    # Whether a release GitHub marks as a prerelease counts as the latest.
    # Configures the default GitHub source.
    allow_prerelease: bool = False

    # Selects one release stream in a repository publishing several, as in
    # "cli/" for tags of the form cli/v1.2.3. Configures the default GitHub
    # source. Whatever the source, a git install whose receipt `rev` is not
    # this prefix followed by a semantic version is refused as a branch install.
    tag_prefix: str = ''

    # The subcommand that installs an update, as in `<tool> update`.
    # `add_update_command` registers the command under this name, and the
    # notice tells the reader to run it. None for a tool with no update
    # command, whose notice then ends after the versions.
    update_command: str | None = 'update'

    # Locates releases. Defaults to a GitHubSource built from the fields above.
    source: Source | None = None

    # Values of the caller's own. `resolved()` copies them into the resolved
    # Config unchanged, and nothing in this package reads them.
    metadata: dict[str, str] = field(default_factory=dict)

    # The default source, kept while the fields it is built from are unchanged.
    # A check and the changelog after it then share one source, which resolves
    # the token once and spells the changelog's refs as the release it read.
    _github: GitHubSource | None = field(default=None, init=False, repr=False, compare=False)

    def require_source(self) -> Source:
        """The resolved source.

        `resolved()` always populates `source`, but the field stays optional so
        that constructing a Config does not require one. This is the accessor
        that expresses "past this point it is set", rather than each caller
        asserting it.
        """
        if self.source is None:
            raise InvalidConfigError('config was not resolved before use')
        return self.source

    def resolved(self) -> Config:
        """A copy with every default filled in, so callers can assume they are set."""
        if not self.tool:
            raise InvalidConfigError('tool is required')

        source = self.source
        owner = self.owner
        repo = self.repo or self.tool

        if source is None:
            if not owner:
                raise InvalidConfigError('owner is required without a custom source')
            settings = {name: getattr(self, name) for name in _GITHUB_SETTINGS}
            settings['repo'] = repo
            built = GitHubSource(**settings)
            if built != self._github:
                self._github = built
            source = self._github

        package = self.package or self.tool
        return replace(
            self,
            repo=repo,
            package=package,
            version=self.version or current_version(package),
            source=source,
            metadata=self.metadata.copy(),
        )


# The settings the default GitHubSource takes from a Config: every field the two
# declare alike, so a setting added to both reaches the source without being
# named again here.
_GITHUB_SETTINGS = frozenset(f.name for f in fields(GitHubSource) if f.init) & frozenset(f.name for f in fields(Config) if f.init)
