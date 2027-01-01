#!/usr/bin/env python3
"""Fail-closed checks for the separate, manual-only owner-internal TestFlight train.

No credential values, group members, or API response bodies are logged.
The only permitted distribution write is appending a verified INTERNAL_ONLY
iOS build to the preconfigured, verified owner-only internal beta group.
"""
import argparse
import json
import os
import pathlib
import pwd
import shlex
import subprocess
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

REPO = 'doughatcher/transcripts'
ENVIRONMENT = 'transcripts-internal-testflight'
APP = '6802331047'
BUNDLE = 'ltd.hatcher.transcripts'
EXPECTED_RUNNER = 'mac-mini-transcripts'
EXPECTED_USER = 'transcripts-ci'
EXPECTED_REVIEWER = 'superterran'
SHA = re.compile(r'[0-9a-f]{40}')
VERSION = re.compile(r'[0-9]+(?:\.[0-9]+){0,2}')
ID = re.compile(r'[A-Za-z0-9-]+')

def require(ok, message):
    if not ok:
        raise RuntimeError(message)

def github_get(path):
    request = urllib.request.Request('https://api.github.com/repos/' + REPO + '/' + path,
        headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
                 'Accept': 'application/vnd.github+json'})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'GitHub gate request failed (HTTP {exc.code}); no private release.') from None

def verify_environment(get):
    environment = get('environments/' + ENVIRONMENT)
    require(environment.get('name') == ENVIRONMENT, 'Private environment missing')
    rules = [r for r in environment.get('protection_rules', []) if r.get('type') == 'required_reviewers']
    require(len(rules) == 1 and len(rules[0].get('reviewers', [])) == 1
            and rules[0]['reviewers'][0].get('type') == 'User'
            and rules[0]['reviewers'][0].get('reviewer', {}).get('login') == EXPECTED_REVIEWER,
            'Private environment must require the verified owner reviewer only')
    policy = environment.get('deployment_branch_policy') or {}
    require(policy.get('custom_branch_policies') is True and policy.get('protected_branches') is False,
            'Private environment must restrict exact trusted deployment refs')
    policy_rows = get('environments/' + ENVIRONMENT + '/deployment-branch-policies?per_page=100')
    rules = policy_rows.get('branch_policies')
    require(isinstance(rules, list) and policy_rows.get('total_count') == len(rules)
            and {(row.get('name'), row.get('type')) for row in rules} == {('main', 'branch')},
            'Require the main-only environment branch policy')

def verify_source(env, get):
    require(env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch', 'Manual dispatch required')
    require(env.get('GITHUB_REPOSITORY') == REPO, 'Unexpected repository')
    require(env.get('CONFIRMATION') == 'INTERNAL ONLY', 'Type INTERNAL ONLY to confirm the private build')
    require(env.get('PRIVATE_RELEASE_ENABLED') == 'yes',
            'Private release enable flag is not yes; stop until signer, owner, and ASC setup are verified')
    expected = env.get('EXPECTED_SHA', '')
    version = env.get('MARKETING_VERSION_INPUT', '')
    require(SHA.fullmatch(expected) is not None, 'Exact lowercase 40-character commit required')
    require(VERSION.fullmatch(version) is not None, 'Numeric marketing version required')
    require(env.get('GITHUB_REF') == 'refs/heads/main', 'Private workflow accepts trusted main only, not tags or feature branches')
    main = get('branches/main')['commit']['sha']
    require(expected == main == env.get('GITHUB_SHA'), 'Pinned SHA is not current trusted main')
    verify_environment(get)
    return expected, version

def verify_isolated_signer(env, username, home, keychains):
    require(env.get('RUNNER_NAME') == EXPECTED_RUNNER,
            'Private release requires the dedicated isolated runner')
    require(username == EXPECTED_USER and home == pathlib.Path('/Users') / EXPECTED_USER,
            'Private signing must use its own dedicated macOS user, not the interactive login')
    permitted = (home / 'Library/Keychains').resolve()
    for path in keychains:
        resolved = pathlib.Path(path).resolve()
        require(resolved == pathlib.Path('/Library/Keychains/System.keychain')
                or resolved.is_relative_to(permitted),
                'Unexpected shared/foreign user keychain in private signer search list')

def refuse_public_release_overlap(get):
    for workflow in ('testflight.yml', 'mac-appstore.yml'):
        for status in ('queued', 'in_progress', 'waiting', 'pending', 'requested'):
            result = get(f'actions/workflows/{workflow}/runs?status={status}&per_page=1')
            require(result.get('total_count') == 0,
                    'Public release work is pending or active; do not compete with its signing/build allocation')

def asc_request(path, method='GET', data=None):
    import asc
    base = 'https://api.appstoreconnect.apple.com/v1/'
    url = path if path.startswith(base) else base + path
    parsed = urllib.parse.urlparse(url)
    require(parsed.scheme == 'https' and parsed.netloc == 'api.appstoreconnect.apple.com'
            and parsed.path.startswith('/v1/'), 'Unexpected ASC API URL')
    request = urllib.request.Request(url, method=method,
        headers={'Authorization': 'Bearer ' + asc.token(), 'Content-Type': 'application/json'},
        data=json.dumps(data).encode() if data is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'ASC private distribution request failed (HTTP {exc.code}); stop.') from None

def records(path, request):
    rows = []
    for _ in range(250):
        page = request(path)
        require(isinstance(page.get('data'), list), 'Unexpected paginated ASC response')
        rows.extend(page['data'])
        path = page.get('links', {}).get('next')
        if not path:
            return rows
    raise RuntimeError('Pagination limit reached; scope uncertain')

def group_testers(group, request):
    gid = group.get('id', '')
    require(ID.fullmatch(gid) is not None, 'Unexpected group ID')
    rows = records(f'betaGroups/{gid}/betaTesters?limit=200', request)
    emails = [x.get('attributes', {}).get('email') for x in rows]
    require(all(isinstance(x, str) and '@' in x for x in emails), 'Tester identity could not be verified')
    return [x.strip().lower() for x in emails]

def verify_group_scope(group_id, approved_email, request):
    require(ID.fullmatch(group_id or '') is not None, 'Configure the approved existing private group')
    require(isinstance(approved_email, str) and '@' in approved_email, 'Configure the approved owner tester')
    owner = approved_email.strip().lower()
    record = request(f'apps/{APP}?fields[apps]=bundleId')['data']
    require(record.get('id') == APP and record.get('attributes', {}).get('bundleId') == BUNDLE,
            'Unexpected App Store Connect app identity')
    groups = records(f'apps/{APP}/betaGroups?limit=200', request)
    target = [g for g in groups if g.get('id') == group_id]
    require(len(target) == 1 and target[0].get('attributes', {}).get('isInternalGroup') is True,
            'Approved group is missing or not internal')
    require(target[0]['attributes'].get('publicLinkEnabled') is not True, 'Unexpected public link')
    require(group_testers(target[0], request) == [owner], 'Internal target must contain exactly the approved owner')
    for g in groups:
        attrs = g.get('attributes', {})
        require(isinstance(attrs.get('isInternalGroup'), bool), 'Cannot determine group privacy')
        if attrs['isInternalGroup']:
            require(isinstance(attrs.get('hasAccessToAllBuilds'), bool), 'Cannot determine internal group auto-distribution')
            if attrs['hasAccessToAllBuilds']:
                require(set(group_testers(g, request)).issubset({owner}),
                        'An auto-distribution internal group includes someone other than the approved owner')
    return owner

def next_build(request):
    rows = records(f'builds?filter[app]={APP}&limit=200', request)
    numbers = [int(str(b.get('attributes', {}).get('version'))) for b in rows
               if str(b.get('attributes', {}).get('version', '')).isdigit()]
    return max(numbers, default=0) + 1

def await_internal_build(number, marketing, request, wait=1200, sleep=time.sleep):
    require(number.isdigit() and VERSION.fullmatch(marketing), 'Invalid build selection')
    deadline = time.monotonic() + wait
    while True:
        page = request(f'builds?filter[app]={APP}&filter[version]={number}&include=preReleaseVersion&limit=200')
        require(not page.get('links', {}).get('next'), 'Multiple build pages; stop rather than guess')
        trains = {x['id']: x.get('attributes', {}) for x in page.get('included', [])
                  if x.get('type') == 'preReleaseVersions'}
        rows = []
        for b in page.get('data', []):
            train = trains.get(b.get('relationships', {}).get('preReleaseVersion', {}).get('data', {}).get('id'), {})
            if str(b.get('attributes', {}).get('version')) == number and train.get('platform') == 'IOS' and train.get('version') == marketing:
                rows.append(b)
        require(len(rows) <= 1, 'Ambiguous iOS build selection')
        if rows:
            row = rows[0]
            attrs = row.get('attributes', {})
            state = attrs.get('processingState')
            require(state not in ('FAILED', 'INVALID'), 'Apple marked the build invalid')
            if state == 'VALID':
                require(attrs.get('expired') is False and attrs.get('buildAudienceType') == 'INTERNAL_ONLY',
                        'Processed build is not verified INTERNAL_ONLY')
                require(ID.fullmatch(row.get('id', '')) is not None, 'Unexpected build ID')
                return row['id']
        if time.monotonic() >= deadline:
            raise RuntimeError('Apple processing did not become valid in time; do not upload a duplicate')
        sleep(30)

def verify_assigned_groups(build_id, owner, request):
    groups = records(f'builds/{build_id}/betaGroups?limit=200', request)
    for g in groups:
        require(g.get('attributes', {}).get('isInternalGroup') is True,
                'Build has non-internal assignment; stop')
        require(set(group_testers(g, request)).issubset({owner}),
                'Build assignment includes an unexpected tester')
    return {g['id'] for g in groups}

def assign_private(build_id, group_id, approved_email, request):
    owner = verify_group_scope(group_id, approved_email, request)
    build = request(f'builds/{build_id}')['data']
    attrs = build.get('attributes', {})
    require(build.get('id') == build_id and attrs.get('buildAudienceType') == 'INTERNAL_ONLY'
            and attrs.get('processingState') == 'VALID' and attrs.get('expired') is False,
            'Build audience/state changed before assignment')
    assigned = verify_assigned_groups(build_id, owner, request)
    if group_id not in assigned:
        request(f'betaGroups/{group_id}/relationships/builds', 'POST',
                {'data': [{'type': 'builds', 'id': build_id}]})
    require(group_id in verify_assigned_groups(build_id, owner, request),
            'Internal group assignment not verified')
    verify_group_scope(group_id, approved_email, request)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('github-gate', 'runner-gate', 'asc-preflight', 'next-build', 'assign'))
    parser.add_argument('--build')
    parser.add_argument('--marketing')
    args = parser.parse_args()
    if args.action in ('github-gate', 'runner-gate'):
        verify_source(os.environ, github_get)
        refuse_public_release_overlap(github_get)
        if args.action == 'runner-gate':
            account = pwd.getpwuid(os.geteuid())
            home = pathlib.Path(account.pw_dir).resolve()
            keychains = shlex.split(subprocess.check_output(
                ['security','list-keychains','-d','user'], text=True))
            verify_isolated_signer(os.environ, account.pw_name, home, keychains)
        print('Trusted exact ref, protective environment and non-overlapping public release verified')
    elif args.action == 'next-build':
        print(f'number={next_build(asc_request)}')
    else:
        group = os.environ.get('TRANSCRIPTS_INTERNAL_GROUP_ID', '')
        owner = os.environ.get('TRANSCRIPTS_INTERNAL_TESTER_EMAIL', '')
        verify_group_scope(group, owner, asc_request)
        print('Verified owner-only existing internal group and no wider automatic distribution.')
        if args.action == 'assign':
            require(args.build and args.marketing, 'Exact build and marketing version required')
            bid = await_internal_build(args.build, args.marketing, asc_request)
            assign_private(bid, group, owner, asc_request)
            print(f'Verified iOS build {args.build}: INTERNAL_ONLY, owner-only internal group assigned.')
    return 0

if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError, KeyError, TypeError) as exc:
        # Only gate-generated messages are suitable for public Actions logs.
        print(f'::error::{exc if isinstance(exc, RuntimeError) else "Private gate could not verify response"}')
        raise SystemExit(1)
