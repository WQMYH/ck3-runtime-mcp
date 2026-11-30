"""Isolated object/index fixtures; never commits or pushes the working repository."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / 'tools' / 'check_git_publication.py'
RULE_FILES = ('tools/check_git_publication.py', 'ci/check-git-publication.sh',
              '.github/workflows/publication.yml', '.githooks/pre-commit', '.githooks/pre-push')


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory(prefix='publication-gate-') as directory:
        repo = Path(directory)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith('GIT_')}
        env.update(GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                   GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid',
                   GIT_AUTHOR_DATE='2000-01-01T00:00:00+0000',
                   GIT_COMMITTER_DATE='2000-01-01T00:00:00+0000')

        def git(*args, data=None):
            result = subprocess.run(['git', *args], cwd=repo, env=env, input=data,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if result.returncode:
                raise AssertionError('fixture Git operation failed')
            return result.stdout.decode().strip()

        git('init', '--quiet')
        yield repo, env, git


def write(repo, path, value):
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(value, encoding='utf-8', newline='\n')


def check(repo, env, *args, data=None):
    return subprocess.run([sys.executable, '-B', str(CHECKER), *args], cwd=repo, env=env,
                          input=data, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def copy_rules(repo, git):
    for relative in RULE_FILES:
        destination = repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, destination)
    git('add', '--', *RULE_FILES)
    git('update-index', '--chmod=+x', '--', '.githooks/pre-commit', '.githooks/pre-push')


def commit_object(git, parent=None):
    tree = git('write-tree')
    arguments = ['commit-tree', tree]
    if parent:
        arguments += ['-p', parent]
    return git(*arguments, data=b'Fixture object only\n')


class PublicationGateTests(unittest.TestCase):
    def test_reads_staged_blob_not_clean_worktree(self):
        with fixture() as (repo, env, git):
            bad = 'D' + ':' + '/Operator/private.txt'
            write(repo, 'example.py', bad)
            git('add', 'example.py')
            write(repo, 'example.py', 'portable = True\n')
            result = check(repo, env, 'audit-index')
            self.assertEqual(result.returncode, 1)
            self.assertIn('example.py:1 [machine-path]', result.stdout)
            self.assertNotIn(bad, result.stdout + result.stderr)

    def test_tracked_local_file_is_not_exempted_by_ignore(self):
        with fixture() as (repo, env, git):
            write(repo, '.gitignore', '_local/\n')
            write(repo, '_local/receipt.json', '{}\n')
            git('add', '.gitignore')
            git('add', '-f', '_local/receipt.json')
            result = check(repo, env, 'audit-index')
            self.assertEqual(result.returncode, 1)
            self.assertIn('local-only-file', result.stdout)

    def test_review_unknown_and_pending_block_staged(self):
        with fixture() as (repo, env, git):
            write(repo, 'portable.py', 'value = 1\n')
            git('add', 'portable.py')
            unknown = check(repo, env, 'staged')
            self.assertEqual(unknown.returncode, 1)
            self.assertIn('human-review-unknown', unknown.stdout)
            candidate = next(line.split('=', 1)[1] for line in unknown.stdout.splitlines()
                             if line.startswith('candidate_tree_sha256='))
            write(repo, '.git/publication-state.json', json.dumps({
                'schema': 1, 'reviews': {candidate: {'status': 'pending'}}}))
            pending = check(repo, env, 'staged')
            self.assertEqual(pending.returncode, 1)
            self.assertIn('human-review-pending', pending.stdout)

    def test_content_tree_does_not_require_private_review(self):
        with fixture() as (repo, env, git):
            write(repo, 'portable.py', 'value = 1\n')
            git('add', 'portable.py')
            tree = git('write-tree')
            result = check(repo, env, 'tree', tree)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('findings=0', result.stdout)

    def test_new_remote_scans_leak_deleted_in_later_history(self):
        with fixture() as (repo, env, git):
            copy_rules(repo, git)
            write(repo, 'removed.txt', 'D' + ':' + '/Operator/private.txt')
            git('add', 'removed.txt')
            first = commit_object(git)
            git('update-index', '--force-remove', '--', 'removed.txt')
            tip = commit_object(git, first)
            git('update-ref', 'refs/remotes/origin/main', tip)
            data = f'refs/heads/main {tip} refs/heads/main {"0" * 40}\n'
            result = check(repo, env, 'outgoing', 'origin', 'fixture.invalid', data=data)
            self.assertEqual(result.returncode, 1)
            self.assertIn('removed.txt:1 [machine-path]', result.stdout)
            self.assertIn('outgoing_commits=2', result.stdout)
            self.assertIn('human-review-unknown', result.stdout)

    def test_advertised_baseline_controls_range(self):
        with fixture() as (repo, env, git):
            copy_rules(repo, git)
            write(repo, 'removed.txt', 'D' + ':' + '/Operator/private.txt')
            git('add', 'removed.txt')
            first = commit_object(git)
            git('update-index', '--force-remove', '--', 'removed.txt')
            tip = commit_object(git, first)
            data = f'refs/heads/main {tip} refs/heads/main {first}\n'
            result = check(repo, env, 'outgoing', 'origin', 'fixture.invalid', data=data)
            self.assertNotIn('removed.txt:1 [machine-path]', result.stdout)
            self.assertIn('outgoing_commits=1', result.stdout)
            self.assertIn('human-review-unknown', result.stdout)

    def test_candidate_hook_change_is_detected(self):
        with fixture() as (repo, env, git):
            copy_rules(repo, git)
            write(repo, '.githooks/pre-push', '#!/bin/sh\nexit 0\n')
            git('add', '.githooks/pre-push')
            git('update-index', '--chmod=+x', '.githooks/pre-push')
            tip = commit_object(git)
            # The local checked gate stays the trusted rule source for this fixture.
            shutil.copyfile(ROOT / '.githooks/pre-push', repo / '.githooks/pre-push')
            result = check(repo, env, 'outgoing', 'origin', 'fixture.invalid',
                           data=f'refs/heads/main {tip} refs/heads/main {"0" * 40}\n')
            self.assertEqual(result.returncode, 1)
            self.assertIn('candidate-ci-rules-mismatch', result.stdout)


if __name__ == '__main__':
    unittest.main()
