#!/usr/bin/env python3
"""The erdscope GitHub Action (../action.yml): show a pull request's schema
changes as a diagram.

  compare   read the schema of the base commit and of the checked-out one, write
            the difference as Markdown (with a Mermaid diagram) and HTML
  comment   post the Markdown on the pull request, or update the earlier comment

Both sides are read with the same erdscope arguments, the base one in a temporary
git worktree, so sources that live in the repository need no database and no
baseline file. Standard library only. Inputs arrive as INPUT_* variables, never
through shell text.
"""
import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ERD = Path(__file__).resolve().parent.parent / 'erd.py'
CONFIG_NAMES = ('.erdscope.json', '.erdscope.yml', '.erdscope.yaml')
EMPTY_SNAPSHOT = {'format': 1, 'fingerprint': '', 'schema': {'tables': {}}}
SERVER_DBS = ('mysql://', 'mariadb://', 'mysql2://', 'postgres://', 'postgresql://')


def fail(message):
    # %0A keeps a multi-line message in one annotation
    print('::error title=erdscope::' + message.strip().replace('%', '%25').replace('\n', '%0A'))
    sys.exit(1)


def notice(message, level='notice'):
    print(f'::{level} title=erdscope::' + message.strip().replace('%', '%25').replace('\n', '%0A'))


def env_input(name, default=''):
    return os.environ.get(f'INPUT_{name}', '').strip() or default


def set_output(**values):
    path = os.environ.get('GITHUB_OUTPUT')
    if path:
        with open(path, 'a', encoding='utf-8') as f:
            for key, value in values.items():
                f.write(f'{key.replace("_", "-")}={value}\n')


def load_event():
    path = os.environ.get('GITHUB_EVENT_PATH')
    return json.loads(Path(path).read_text(encoding='utf-8')) if path else {}


def api(method, path, body=None):
    request = urllib.request.Request(
        os.environ.get('GITHUB_API_URL', 'https://api.github.com') + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={'Authorization': f'Bearer {env_input("TOKEN")}',
                 'Accept': 'application/vnd.github+json', 'User-Agent': 'erdscope-action'})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read() or b'null')


# ── compare ──────────────────────────────────────────────────────────────────

def git(*args, check=True, env=None):
    r = subprocess.run(['git', *args], capture_output=True, text=True, encoding='utf-8',
                       env={**os.environ, **(env or {})})
    if check and r.returncode:
        fail(f'git {args[0]} failed: {r.stderr}')
    return r


def base_commit(event):
    """The commit this pull request's changes are measured from."""
    ref = env_input('BASE')
    if ref:
        return ref
    pr = event.get('pull_request')
    if not pr:
        fail('This is not a pull request event. Set the `base` input to the commit, branch or '
             'tag to compare with.')
    head = git('rev-parse', 'HEAD').stdout.strip()
    parents = [line.split()[1] for line in git('cat-file', '-p', 'HEAD').stdout.split('\n\n')[0].splitlines()
               if line.startswith('parent ')]
    # actions/checkout's default is the test merge commit: its first parent is
    # the base branch as merged, which event.base.sha may lag behind.
    if head == os.environ.get('GITHUB_SHA') and head != pr['head']['sha'] and len(parents) == 2:
        return parents[0]
    # The head commit itself was checked out: use the merge base, so that newer
    # commits on the base branch don't show up as if this PR reverted them.
    try:
        found = api('GET', f'/repos/{os.environ["GITHUB_REPOSITORY"]}/compare/'
                           f'{pr["base"]["sha"]}...{pr["head"]["sha"]}?per_page=1')
        return found['merge_base_commit']['sha']
    except (urllib.error.URLError, OSError, KeyError) as e:
        notice(f'Could not look up the merge base ({e}); comparing with the base branch.', 'warning')
        return pr['base']['sha']


def ensure_commit(ref):
    """Resolve `ref` to a commit id, fetching it into a shallow clone if needed."""
    for name in (ref, f'origin/{ref}'):
        r = git('rev-parse', '--verify', '--quiet', '--end-of-options', f'{name}^{{commit}}', check=False)
        if r.returncode == 0:
            return r.stdout.strip()
    if ref.startswith('-'):
        fail(f'Invalid base {ref!r}')
    fetch = ('fetch', '--no-tags', '--depth=1', 'origin', ref)
    r = git(*fetch, check=False)
    if r.returncode and env_input('TOKEN'):
        # checkout ran with persist-credentials: false
        auth = base64.b64encode(f'x-access-token:{env_input("TOKEN")}'.encode()).decode()
        server = os.environ.get('GITHUB_SERVER_URL', 'https://github.com')
        r = git(*fetch, check=False, env={
            'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': f'http.{server}/.extraheader',
            'GIT_CONFIG_VALUE_0': f'AUTHORIZATION: basic {auth}'})
    if r.returncode:
        fail(f'Could not fetch the base commit {ref}: {r.stderr}')
    return git('rev-parse', 'FETCH_HEAD^{commit}').stdout.strip()


def source_args(args, cwd, tmp):
    """`args`, plus a source found in `cwd` when they don't name one."""
    if any('://' in a or a.split('=')[0] in ('--models', '--config') for a in args):
        return args
    if any((cwd / name).is_file() for name in CONFIG_NAMES):
        return args
    if (cwd / 'db' / 'schema.rb').is_file():
        # --models alone reads associations; the columns are in db/schema.rb
        config = tmp / 'rails.json'
        config.write_text(json.dumps({'sources': [{'id': 'rails', 'type': 'rails.project', 'path': '.'}]}),
                          encoding='utf-8')
        return ['--config', str(config), *args]
    return ['--models', '.', *args]


def erdscope(args, cwd, tmp):
    # The token is for this script only: a config may load adapter plugins, which
    # run code from the pull request.
    env = {k: v for k, v in os.environ.items() if k not in ('INPUT_TOKEN', 'GITHUB_TOKEN')}
    args = source_args(args, cwd, tmp)
    names = [a.split('=', 1)[-1] for a in args] + [n for n in CONFIG_NAMES if (cwd / n).is_file()]
    if any(n.endswith(('.yml', '.yaml')) for n in names):
        env['PYTHONPATH'] = os.pathsep.join(filter(None, [yaml_path(tmp), env.get('PYTHONPATH')]))
    # --excel= : a config `excel` output can't be combined with --diff
    return subprocess.run([sys.executable, str(ERD), *args, '--excel='], cwd=cwd, env=env,
                          capture_output=True, text=True, encoding='utf-8')


def yaml_path(tmp):
    """Where to import PyYAML from when the runner's Python lacks it."""
    if subprocess.run([sys.executable, '-c', 'import yaml'], capture_output=True).returncode == 0:
        return ''
    target = tmp / 'pyyaml'
    if not target.exists():
        subprocess.run([sys.executable, '-m', 'pip', 'install', '--quiet', '--target', str(target), 'pyyaml'],
                       capture_output=True)
    return str(target)


def base_snapshot(sha, args, workdir, tmp):
    """Write the base commit's schema snapshot; returns (path, note for the reader)."""
    out = tmp / 'base.json'
    prefix = git('-C', str(workdir), 'rev-parse', '--show-prefix').stdout.strip()
    committed = env_input('BASE_SNAPSHOT')
    if committed:
        path = os.path.normpath(os.path.join(prefix, committed)).replace(os.sep, '/')
        r = git('show', f'{sha}:{path}', check=False)
        if r.returncode == 0:
            out.write_text(r.stdout, encoding='utf-8')
            return out, ''
        out.write_text(json.dumps(EMPTY_SNAPSHOT), encoding='utf-8')
        return out, f'The base commit has no `{committed}`, so every table is shown as added.'

    tree = tmp / 'base'
    git('worktree', 'add', '--quiet', '--detach', '--force', str(tree), sha)
    try:
        cwd = tree / prefix
        if cwd.is_dir():
            r = erdscope([*args, '--no-html', '--emit-json', str(out)], cwd, tmp)
            if r.returncode == 0:
                return out, ''
            reason = r.stderr
        else:
            reason = f'{prefix} does not exist'
    finally:
        git('worktree', 'remove', '--force', str(tree), check=False)
    notice(f'No schema could be read from the base commit: {reason}', 'warning')
    out.write_text(json.dumps(EMPTY_SNAPSHOT), encoding='utf-8')
    return out, ('No schema could be read from the base commit (see the job log), so every '
                 'table is shown as added.')


def compare():
    if os.environ.get('GITHUB_EVENT_NAME') == 'pull_request_target':
        fail('erdscope does not run on pull_request_target: it would read code from the pull '
             'request with write access to this repository. Use `on: pull_request`.')
    try:
        args = shlex.split(env_input('ARGS'))
    except ValueError as e:
        fail(f'The `args` input is not valid: {e}')
    if any(a.startswith(SERVER_DBS) for a in args) and not env_input('BASE_SNAPSHOT'):
        fail('A database server shows only one state of the schema. Commit a snapshot '
             '(erdscope "$DB_URL" --no-html --emit-json schema.lock.json) and set the '
             '`base-snapshot` input to its path.')
    workdir = Path(env_input('WORKING_DIRECTORY', '.')).resolve()
    if not workdir.is_dir():
        fail(f'working-directory {str(workdir)!r} does not exist')
    os.chdir(workdir)
    sha = ensure_commit(base_commit(load_event()))

    name = env_input('NAME')
    slug = ''.join(c if c.isalnum() and c.isascii() else '-' for c in name).strip('-')
    out = Path(tempfile.mkdtemp(prefix='erdscope-', dir=os.environ.get('RUNNER_TEMP')))
    html = out / (f'schema-diff-{slug}.html' if slug else 'schema-diff.html')
    tmp = out / 'work'
    tmp.mkdir()
    try:
        snapshot, note = base_snapshot(sha, args, workdir, tmp)
        r = erdscope([*args, '--diff', str(snapshot), '--diff-format', 'markdown',
                      '--diff-html', str(html)], workdir, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    sys.stderr.write(r.stderr)
    # erdscope exits 1 both for "differences found" and for a source it can't read
    if r.returncode not in (0, 1) or not r.stdout:
        fail(f'erdscope could not read the schema: {r.stderr or r.returncode}')

    text = r.stdout
    if name:
        text = text.replace('### Schema changes', f'### Schema changes: {" ".join(name.split())}', 1)
    changed = r.returncode == 1
    if changed and note:
        text += f'\n> {note}\n'
    markdown = out / 'schema-diff.md'
    markdown.write_text(text, encoding='utf-8')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as f:
            f.write(text + '\n')
    print(text)
    set_output(changed='true' if changed else 'false', markdown=markdown, html=html, base=sha)


# ── comment ──────────────────────────────────────────────────────────────────

def find_comment(repo, number, marker):
    """Our earlier comment. Only one written by a bot or by the token's own user
    counts, so nobody can have theirs overwritten by quoting the marker."""
    try:
        me = api('GET', '/user')['login']
    except (urllib.error.URLError, OSError, KeyError):
        me = None  # the default GITHUB_TOKEN has no user
    page = 1
    while True:
        comments = api('GET', f'/repos/{repo}/issues/{number}/comments?per_page=100&page={page}')
        for c in comments:
            user = c.get('user') or {}
            if (c.get('body') or '').startswith(marker) and (user.get('type') == 'Bot' or user.get('login') == me):
                return c['id']
        if len(comments) < 100:
            return None
        page += 1


def comment():
    pr = load_event().get('pull_request')
    if not pr:
        notice('Not a pull request event: no comment posted.')
        return
    repo, number = os.environ['GITHUB_REPOSITORY'], pr['number']
    marker = f'<!-- erdscope-schema-diff:{env_input("NAME").replace("--", "- -")} -->'
    changed = env_input('CHANGED') == 'true'
    if changed:
        body = Path(env_input('MARKDOWN')).read_text(encoding='utf-8')
    else:
        body = 'This pull request no longer changes the schema.\n'
    links = []
    if changed and env_input('ARTIFACT_URL'):
        links.append(f'**[Open the interactive diagram]({env_input("ARTIFACT_URL")})**')
    links.append(f'<sub>{pr["head"]["sha"][:7]} compared with {env_input("BASE_SHA")[:7]} by '
                 '[erdscope](https://github.com/orapli/erdscope)</sub>')
    body = f'{marker}\n{body}\n' + ' · '.join(links)
    try:
        existing = find_comment(repo, number, marker)
        if existing:
            api('PATCH', f'/repos/{repo}/issues/comments/{existing}', {'body': body})
        elif changed:
            api('POST', f'/repos/{repo}/issues/{number}/comments', {'body': body})
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403, 404):
            raise
        notice('Could not comment on the pull request. Give the job `permissions: pull-requests: '
               'write`. Pull requests from forks get a read-only token, so there the diagram is '
               'only in the job summary.', 'warning')


if __name__ == '__main__':
    {'compare': compare, 'comment': comment}[sys.argv[1]]()
