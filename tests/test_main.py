import json
import re
import shutil
import subprocess
from itertools import chain
from pathlib import Path
from unittest.mock import patch

import click
import pytest
import typer
from typer.testing import CliRunner

from syncer.main import app
from tests.cloned_repos import make_cloned_repo

runner = CliRunner()


def option_names(command: click.Command) -> set[str]:
    options = [param for param in command.params if isinstance(param, click.Option)]
    return set(chain.from_iterable(option.opts for option in options))


REPO = Path(__file__).parent.parent

# A command printed for a person to run: in a code span, rich markup, an examples tuple or a
# print call, after a hint's colon, or chained after && or ;. A bare quote, and a tuple assigned
# to a keyword such as `notes=('...`, are left out, because a sentence about syncer opens those
# too. A word running into a `/` or a `.` is a path argument, not a subcommand.
WORDS = r'((?: [a-z][\w-]*(?![\w/.-]))+)'
PRINTED_IN_SOURCE = re.compile(rf"(?:`|(?<!=)\('|\[bold\]|\[cyan\]|: |&& |; )syncer{WORDS}")
SHELL_FENCE = re.compile(r'^```(?:bash|sh)\n(.*?)^```', re.MULTILINE | re.DOTALL)
PRINTED_IN_FENCE = re.compile(rf'^syncer{WORDS}', re.MULTILINE)


def printed_commands():
    for source in sorted((REPO / 'src' / 'syncer').rglob('*.py')):
        for match in PRINTED_IN_SOURCE.finditer(source.read_text()):
            yield source.name, match.group(1).split()
    readme = (REPO / 'README.md').read_text()
    for fence in SHELL_FENCE.finditer(readme):
        for match in PRINTED_IN_FENCE.finditer(fence.group(1)):
            yield 'README.md', match.group(1).split()
    for match in PRINTED_IN_SOURCE.finditer(readme):
        yield 'README.md', match.group(1).split()


def test_every_command_it_prints_is_in_the_command_tree():
    """A hint naming a command that was renamed sends its reader to an error."""
    tree = typer.main.get_command(app)
    missing = []
    walked = 0
    for source, words in printed_commands():
        walked += 1
        command = tree
        for word in words:
            subcommands = getattr(command, 'commands', None)
            if subcommands is None:
                break
            if word not in subcommands:
                missing.append(f'{source}: syncer {" ".join(words)}')
                break
            command = subcommands[word]

    assert walked > 50
    assert missing == []


class TestBareInvocation:
    """`syncer` alone shows help and acts on nothing; the sweep is a verb, `check` or `apply`."""

    def test_bare_invocation_shows_help(self, monkeypatch):
        monkeypatch.setattr('syncer.main.notify', lambda *_: None)
        result = runner.invoke(app, [])
        assert 'check' in result.output

    def test_the_sweep_flags_live_on_the_verbs_and_never_on_the_root(self):
        """The command surface, read from the built command tree rather than listed here.

        A flag on the root callback is the tell that a default is really a command: with the run
        hung off the root, `syncer` would sweep every repo and a write would be one flag away from
        the bare invocation. So the root declares none of the options a sweep reads.

        `check` is `apply`'s dry run, the same classification and decided actions without the
        writes. A flag one accepts and the other refuses would make the dry run answer a different
        question from the run it previews, so the two declare exactly the same options.
        """
        root = typer.main.get_command(app)
        assert isinstance(root, click.Group)
        check = root.commands['check']
        apply = root.commands['apply']

        assert option_names(check) == option_names(apply)
        assert option_names(root).isdisjoint(option_names(check))


class TestWritingIsAVerbNotAFlag:
    """`check --apply` put the write inside the read, and `--dry-run` existed only to cancel
    it — a flag whose whole job is undoing another flag. `check` is now the dry run."""

    @pytest.mark.parametrize('verb', ['check', 'apply'])
    @pytest.mark.parametrize('flag', ['--apply', '--dry-run'])
    def test_the_old_flags_are_gone(self, verb, flag, monkeypatch):
        monkeypatch.setattr('syncer.main.notify', lambda *_: None)
        assert runner.invoke(app, [verb, flag]).exit_code != 0

    def test_branches_is_no_longer_a_command(self, monkeypatch):
        monkeypatch.setattr('syncer.main.notify', lambda *_: None)
        assert runner.invoke(app, ['branches']).exit_code != 0


class TestIssuesMasterCheck:
    """A company's default-branch naming is not ours to change, so flagging master across
    thirty work repos is noise that can never be actioned."""

    def _registry(self, tmp_path, **extra):
        repo = tmp_path / 'work-repo'
        subprocess.run(['git', 'init', '-b', 'master', str(repo)], capture_output=True)
        subprocess.run(['git', 'config', 'user.email', 'test@test.com'], cwd=repo, capture_output=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, capture_output=True)
        (repo / 'README.md').write_text('# work\n')
        subprocess.run(['git', 'add', '.'], cwd=repo, capture_output=True)
        subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo, capture_output=True)
        registry_data = {
            'owner': 'myworkspace',
            'host': 'https://bitbucket.org',
            'search_paths': [],
            'repos': [{'name': 'work-repo', 'path': str(repo)}],
        }
        registry = tmp_path / 'work-repos.json'
        registry.write_text(json.dumps(registry_data | extra))
        return registry

    def _run_issues(self, registry, monkeypatch, tmp_path):
        monkeypatch.setattr('syncer.main.notify', lambda *_: None)
        monkeypatch.setattr('syncer.config.TOOL_CONFIG_PATH', tmp_path / 'absent.toml')
        return runner.invoke(app, ['issues', '--json', '-c', str(registry)])

    def test_flagged_when_branch_naming_is_ours(self, tmp_path, monkeypatch):
        result = self._run_issues(self._registry(tmp_path), monkeypatch, tmp_path)
        assert result.exit_code == 1
        assert [issue['kind'] for issue in json.loads(result.stdout)['issues']] == ['using_master']

    def test_silent_when_branch_naming_is_not_ours(self, tmp_path, monkeypatch):
        registry = self._registry(tmp_path, owns_branch_naming=False)
        result = self._run_issues(registry, monkeypatch, tmp_path)
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {'issues': []}

    def test_a_retired_clone_is_neither_checked_nor_untracked(self, tmp_path, monkeypatch):
        retired = [{'name': 'work-repo', 'path': str(tmp_path / 'work-repo'), 'status': 'retired'}]
        registry = self._registry(tmp_path, repos=retired, search_paths=[str(tmp_path)])
        assert json.loads(self._run_issues(registry, monkeypatch, tmp_path).stdout) == {'issues': []}

    def test_a_clone_under_an_excluded_path_is_not_untracked(self, tmp_path, monkeypatch):
        subprocess.run(['git', 'init', str(tmp_path / 'refs' / 'reading')], capture_output=True)
        paths = {'search_paths': [str(tmp_path)], 'exclude_paths': [str(tmp_path / 'refs')]}
        registry = self._registry(tmp_path, owns_branch_naming=False, **paths)
        assert json.loads(self._run_issues(registry, monkeypatch, tmp_path).stdout) == {'issues': []}

    def test_a_path_holding_no_repo_is_reported(self, tmp_path, monkeypatch):
        """Setting a machine up seeds gitignored files into repo paths before anything is cloned.
        Skipping those would give an all-clear to a box holding no repos."""
        seeded = tmp_path / 'seeded'
        seeded.mkdir()
        (seeded / 'local.env').write_text('SECRET\n')
        registry = tmp_path / 'seeded-repos.json'
        registry.write_text(
            json.dumps(
                {'owner': 'demo', 'host': 'https://github.com', 'search_paths': [], 'repos': [{'name': 'seeded', 'path': str(seeded)}]}
            )
        )

        result = self._run_issues(registry, monkeypatch, tmp_path)

        assert result.exit_code == 1
        [issue] = json.loads(result.stdout)['issues']
        assert (issue['kind'], issue['path']) == ('not_cloned', str(seeded))


class TestExitCodesAndJson:
    """Every run used to exit 0 however many repos failed, so nothing could be scripted around
    syncer without scraping its text."""

    def _registry(self, tmp_path, repos):
        registry = tmp_path / 'repos.json'
        registry.write_text(json.dumps({'owner': 'me', 'host': 'https://github.com', 'search_paths': [], 'repos': repos}))
        return registry

    def _healthy_repo(self, tmp_path, name='api'):
        return make_cloned_repo(tmp_path, name)

    def _run(self, registry, monkeypatch, tmp_path, *args):
        monkeypatch.setattr('syncer.main.notify', lambda *_: None)
        monkeypatch.setattr('syncer.config.TOOL_CONFIG_PATH', tmp_path / 'absent.toml')
        monkeypatch.setattr('syncer.tracking.STATE_DIR', tmp_path / 'state')
        return runner.invoke(app, [*args, '-c', str(registry)])

    def test_a_healthy_run_exits_zero(self, tmp_path, monkeypatch):
        repo = self._healthy_repo(tmp_path)
        registry = self._registry(tmp_path, [{'name': 'api', 'path': str(repo)}])
        assert self._run(registry, monkeypatch, tmp_path, 'check').exit_code == 0

    def test_an_unreadable_repo_exits_one(self, tmp_path, monkeypatch):
        repo = self._healthy_repo(tmp_path)
        shutil.rmtree(tmp_path / 'api.git')  # origin gone, so nothing can be verified
        registry = self._registry(tmp_path, [{'name': 'api', 'path': str(repo)}])
        assert self._run(registry, monkeypatch, tmp_path, 'check').exit_code == 1

    def test_a_repo_merely_needing_a_push_still_exits_zero(self, tmp_path, monkeypatch):
        """WARNING stays 0: 'ahead' is the normal state of a machine somebody works on, and an
        exit code that is non-zero every day is one nobody can automate against."""
        repo = self._healthy_repo(tmp_path)
        subprocess.run(['git', 'commit', '--allow-empty', '-m', 'local'], cwd=repo, capture_output=True)
        registry = self._registry(tmp_path, [{'name': 'api', 'path': str(repo)}])
        assert self._run(registry, monkeypatch, tmp_path, 'check').exit_code == 0

    def test_json_is_parseable_and_carries_the_failure_reason(self, tmp_path, monkeypatch):
        repo = self._healthy_repo(tmp_path)
        shutil.rmtree(tmp_path / 'api.git')
        registry = self._registry(tmp_path, [{'name': 'api', 'path': str(repo)}])
        result = self._run(registry, monkeypatch, tmp_path, 'check', '--json')
        payload = json.loads(result.stdout)  # nothing else may be on stdout
        assert payload['summary']['failed'] == 1
        assert payload['repos'][0]['status'] == 'unverified'
        assert payload['failures'][0]['stderr']
        per_branch = self._run(registry, monkeypatch, tmp_path, 'check', '--per-branch', '--json')
        assert json.loads(per_branch.stdout)['failures'] == payload['failures']

    def test_an_unknown_policy_flag_exits_two_and_records_no_run(self, tmp_path, monkeypatch):
        """A run under a policy that does not exist measured nothing, so it must not reach `stats`."""
        repo = self._healthy_repo(tmp_path)
        registry = self._registry(tmp_path, [{'name': 'api', 'path': str(repo)}])
        assert self._run(registry, monkeypatch, tmp_path, 'check', '-p', 'nosuch').exit_code == 2
        assert not list((tmp_path / 'state').glob('*.jsonl'))

    def test_branches_json_carries_per_branch_state(self, tmp_path, monkeypatch):
        repo = self._healthy_repo(tmp_path)
        registry = self._registry(tmp_path, [{'name': 'api', 'path': str(repo)}])
        result = self._run(registry, monkeypatch, tmp_path, 'check', '--per-branch', '--json')
        payload = json.loads(result.stdout)
        assert payload['repos'][0]['branches'][0]['branch'] == 'main'
        assert payload['repos'][0]['branches'][0]['state'] == 'synced'

    @pytest.mark.parametrize(
        ('args', 'retired'),
        [
            (('check',), False),
            (('check', '--per-branch'), False),
            (('fetch',), False),
            (('issues',), False),
            (('check',), True),
            (('issues',), True),
        ],
    )
    def test_a_run_that_covers_no_repo_reports_nothing_on_stdout(self, args, retired, tmp_path, monkeypatch):
        """A green count of 0 there would read as an all-clear for repos nobody looked at."""
        repos = [{'name': 'old', 'path': str(tmp_path / 'old'), 'status': 'retired'}] if retired else []
        result = self._run(self._registry(tmp_path, repos), monkeypatch, tmp_path, *args)
        assert (result.exit_code, result.stdout) == (0, '')
        assert result.stderr

    def test_stats_json_carries_each_clone_beside_what_the_last_run_recorded(self, tmp_path, monkeypatch):
        repo = self._healthy_repo(tmp_path)
        cloned = {'name': 'api', 'path': str(repo), 'clone_url': str(tmp_path / 'api.git')}
        registry = self._registry(tmp_path, [cloned, {'name': 'gone', 'path': str(tmp_path / 'gone')}])
        self._run(registry, monkeypatch, tmp_path, 'check')
        payload = json.loads(self._run(registry, monkeypatch, tmp_path, 'stats', '--json').stdout)
        api, gone = payload['repos']
        assert (api['cloned'], api['commits'], api['latest_run']['status']) == (True, 1, 'synced')
        assert (gone['cloned'], gone['commits'], gone['latest_run']['status']) == (False, None, 'missing')
        assert payload['summary']['runs'] == len(payload['recent_runs']) == 1
        assert payload['stale'] == payload['frequently_dirty'] == []


class TestCloneFailureReachesTheScreen:
    """End to end through the real CLI, because every layer already held the reason and the
    user still saw a bare 'clone failed': git's stderr was dropped in Repo.clone, the detail
    slot was hard-coded to None at the call site, and nothing asserted the rendered output.
    A unit test on any single layer would have passed throughout.

    Deliberately a nonexistent local path, not an unreachable host — no DNS, no network, and
    the same code path.
    """

    def _run(self, tmp_path, monkeypatch, clone_url):
        registry = tmp_path / 'work-repos.json'
        registry.write_text(
            json.dumps(
                {
                    'owner': 'someone',
                    'host': 'https://github.com',
                    'search_paths': [],
                    'repos': [{'name': 'ghost', 'path': str(tmp_path / 'ghost'), 'clone_url': clone_url}],
                }
            )
        )
        monkeypatch.setattr('syncer.main.notify', lambda *_: None)
        monkeypatch.setattr('syncer.config.TOOL_CONFIG_PATH', tmp_path / 'absent.toml')
        monkeypatch.setattr('syncer.tracking.STATE_DIR', tmp_path / 'state')
        return runner.invoke(app, ['apply', '-c', str(registry)])

    def test_a_failed_clone_prints_the_url(self, tmp_path, monkeypatch):
        bad_url = str(tmp_path / 'no-such-repo.git')
        result = self._run(tmp_path, monkeypatch, bad_url)
        assert 'clone failed' in result.stdout
        # The URL, because a wrong url_template or an empty registry owner is a likely cause
        # and git's message alone never names the setting that produced it. Contiguous in the
        # output is part of the assertion: Rich hard-wraps at 80 columns without soft_wrap,
        # which would break the URL mid-path and defeat a copy-paste.
        assert bad_url in result.stdout

    def test_a_successful_clone_says_where_it_landed(self, tmp_path, monkeypatch):
        source = tmp_path / 'source'
        subprocess.run(['git', 'init', str(source)], capture_output=True)
        subprocess.run(['git', 'config', 'user.email', 'test@test.com'], cwd=source, capture_output=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=source, capture_output=True)
        (source / 'README.md').write_text('# src\n')
        subprocess.run(['git', 'add', '.'], cwd=source, capture_output=True)
        subprocess.run(['git', 'commit', '-m', 'init'], cwd=source, capture_output=True)

        result = self._run(tmp_path, monkeypatch, str(source))
        assert 'cloned' in result.stdout
        assert 'clone failed' not in result.stdout
        assert (tmp_path / 'ghost' / '.git').is_dir()


class TestAnInterruptEndsTheRun:
    """A Ctrl-C used to look ignored: the pool's shutdown waits for running tasks, so an
    interrupt during a fetch storm sat there for the remainder of git_timeout_seconds with nothing on
    screen. Measured against a real signal afterwards: 0.2s to exit, code 130."""

    def _registry(self, tmp_path):
        registry = tmp_path / 'repos.json'
        registry.write_text(json.dumps({'owner': 'me', 'host': 'https://github.com', 'search_paths': [], 'repos': []}))
        return registry

    def _invoke(self, tmp_path, monkeypatch, *args):
        monkeypatch.setattr('syncer.main.notify', lambda *_: None)
        monkeypatch.setattr('syncer.config.TOOL_CONFIG_PATH', tmp_path / 'absent.toml')
        monkeypatch.setattr('syncer.tracking.STATE_DIR', tmp_path / 'state')
        # Both namespaces: sync.py binds gather_reports at import, so patching only report.py's
        # global leaves the default run — the one that writes history — calling the real thing.
        with (
            patch('syncer.report.gather_reports', side_effect=KeyboardInterrupt),
            patch('syncer.sync.gather_reports', side_effect=KeyboardInterrupt),
        ):
            return runner.invoke(app, [*args, '-c', str(self._registry(tmp_path))])

    @pytest.mark.parametrize('args', [('check',), ('apply',), ('check', '--per-branch')])
    def test_it_exits_130_and_says_so(self, args, tmp_path, monkeypatch):
        result = self._invoke(tmp_path, monkeypatch, *args)
        assert result.exit_code == 130
        assert 'interrupted' in result.output

    def test_no_run_is_recorded(self, tmp_path, monkeypatch):
        """A sweep that covered some unknown fraction of the registry is not a measurement, and
        `stats` would read one back as if it were."""
        self._invoke(tmp_path, monkeypatch, 'check')
        assert not list((tmp_path / 'state').glob('*.jsonl'))
