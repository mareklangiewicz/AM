"""One collector run: read GitHub, then commit catalog/ to main-marek.

    catalog_run.py --checkout DIR --scratch DIR --remote URL --run-id N --attempt N [--evidence DIR]

Read catalog/ from a checkout of main-marek: apps.yaml enrolls each app through
the repository file it points to. Read the repositories whose data is oldest
(never-read first, then the newer of observed_at and failed_at), write changed
YAML to a candidate directory, and keep the run summary, deletion list and
shared-clock base index hash in memory.

The run checks every candidate document with the host's reader
(modules/catalog-parser.am), then commits catalog/ on top of main-marek's tip
and pushes. A push rejected by a newer commit is redone on the new tip, at
most PUSH_ATTEMPTS times. Marek's commits touch catalog/ only to enroll or
drop apps (an apps.yaml entry, a never-read repository file): when the tip's
apps differ from those collect read, the tip's apps.yaml stays and nothing is
removed. A shared-clock candidate also records the base index hash. If it
finds a different index at publish time, the run keeps both the index and
repository facts from the tip. A candidate that fails validation commits
only its run summary, with stop_reason internal.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

import documents
import host_catalog

ROOT = Path(__file__).resolve().parents[2]
BRANCH = 'main-marek'
PUSH_ATTEMPTS = 5
BATCH_SIZE = 500
SCHEDULED_BATCH_SIZE = 2000
LARGE_BATCH_SIZE = 3000
GIT_REQUEST_ALLOWANCE = 8
DOCUMENT_BYTE_LIMIT = 2 * 1024 * 1024
LOADER = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
# host_catalog's stop reasons, when they stopped a run before every selected repository was read.
STOPS = {'request_limit': 'request_budget', 'byte_limit': 'byte_budget', 'time_limit': 'time_budget',
         'primary_rate_reserve': 'quota', 'http_401': 'authentication', 'http_403': 'quota', 'http_429': 'quota'}


def utc():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def core_requests_remaining():
    result = subprocess.run(['gh', 'api', '--hostname', 'github.com', 'rate_limit', '--jq', '.resources.core'],
                            capture_output=True, text=True, check=True)
    quota = json.loads(result.stdout)
    reset = datetime.fromtimestamp(quota['reset'], timezone.utc).isoformat()
    print(f"core quota before collection: {quota['remaining']}/{quota['limit']}, resets {reset}", flush=True)
    return quota['remaining']


def batch_profile(batch_size, *, total_cap, seconds_cap):
    return dict(source_cap=host_catalog.SOURCE_CAP, request_cap=batch_size + GIT_REQUEST_ALLOWANCE,
                total_cap=total_cap, seconds_cap=seconds_cap, reserve=host_catalog.RATE_RESERVE,
                response_cap=host_catalog.RESPONSE_CAP)


def attempted_at(top):
    """When this repository was last tried: the newer of its last read and its latest failure."""
    return max(top.get('observed_at', ''), top.get('failed_at', ''))


def load(path):
    document = yaml.load(path.read_text(encoding='utf-8'), Loader=LOADER)
    document.pop('$schema')
    return document


def linked_observation(apps, path, raw):
    """Resolve the time only for the exact repository bytes the record describes."""
    entry = apps.get('observations', {}).get(path.stem)
    if not entry or entry['sha256'] != hashlib.sha256(raw).hexdigest():
        raise ValueError(f'{path}: repository bytes do not match apps.yaml')
    return entry.get('observed_at', apps['observed_at'])


def collect(args, candidate):
    started = time.monotonic()
    started_at = args.started_at or utc()
    checkout = Path(args.checkout)
    catalog = checkout/'catalog'
    rows, sources, names = host_catalog.enrollment(root=checkout)
    paths = {rid: catalog/'repositories'/f'{names[rid]}.yaml' for rid in sources}
    apps_path = catalog/'apps.yaml'
    base_apps = apps_path.read_bytes()
    old_apps = yaml.load(base_apps.decode('utf-8'), Loader=LOADER)
    old_apps.pop('$schema')
    old_default = old_apps.get('observed_at')
    tops, observations = {}, {}
    for rid, path in paths.items():
        raw = path.read_bytes()
        top = tops[rid] = documents.top(raw)
        if 'observation' in top:
            top['observed_at'] = linked_observation(old_apps, path, raw)
            observations[path.stem] = dict(old_apps['observations'][path.stem], observed_at=top['observed_at'])
    retained = {rid: dict(repository_id=top['repository_id'], repository=top['repository'],
                          attempted_at=attempted_at(top))
                for rid, top in tops.items()}
    metrics, acquisitions = {}, {}
    report = host_catalog.collect(retained, args.evidence, batch_size=min(args.batch_size, len(sources)),
                                  metrics=metrics, acquisitions=acquisitions, root=checkout,
                                  profile=args.profile)
    changed = {}
    use_shared_clock = args.shared_clock or old_default is not None
    default = started_at if use_shared_clock and acquisitions else old_default
    if old_default and default < old_default:
        raise ValueError('collector clock went backwards')
    for row in report:
        rid = str(row['repository_id'])
        previous = load(paths[rid])
        if row['status'] == 'ok':
            previous_seen = tops[rid].get('observed_at')
            if default and (default > acquisitions[rid]['received_at'] or previous_seen and default < previous_seen):
                raise ValueError(f'{paths[rid]}: collector clock went backwards')
            if previous_seen:
                previous['observed_at'] = previous_seen
            document = documents.repository(previous, acquisitions[rid], repository_id=int(rid),
                                            repository=sources[rid], observed_at=default)
        elif 'failed_with' in row:
            document = documents.failed(previous, failed_at=row['failed_at'], failed_with=row['failed_with'],
                                        repository_id=int(rid), repository=sources[rid])
        else:
            continue  # a run-wide stop: this repository was not read
        name = names[rid]
        raw = documents.encode('repository', document)
        if not use_shared_clock or raw != paths[rid].read_bytes():
            changed[f'repositories/{name}.yaml'] = raw
        top = tops[rid] = documents.top(raw)
        if 'observation' in top:
            seen = default if row['status'] == 'ok' else observations[name]['observed_at']
            observations[name] = dict(sha256=hashlib.sha256(raw).hexdigest(), observed_at=seen)
            top['observed_at'] = seen
    apps = documents.apps(rows, names, root=checkout)
    if default:
        for entry in observations.values():
            if entry['observed_at'] == default:
                del entry['observed_at']
        apps.update(observed_at=default, observations=observations)
    changed['apps.yaml'] = documents.encode('apps', apps)
    if len(changed['apps.yaml']) > DOCUMENT_BYTE_LIMIT:
        raise ValueError('apps.yaml exceeds the reader byte limit')
    now = args.now or utc()
    observed = [tops.get(rid, {}) for rid in sources]
    changed['status/statistics.yaml'] = documents.encode('statistics', documents.statistics(observed, measured_at=now))
    enrolled = {f'repositories/{names[rid]}.yaml' for rid in sources}
    present = {f'repositories/{p.name}' for p in (catalog/'repositories').glob('*.yaml')} if (catalog/'repositories').exists() else set()
    removed = sorted(present-enrolled)
    for relative, raw in changed.items():
        target = candidate/'catalog'/relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    base_hash = hashlib.sha256(base_apps).hexdigest() if default else None
    selected = metrics['selected_sources']
    summary = dict(reported_at=now, enrolled=len(sources), selected=selected,
                   succeeded=sum(row['status'] == 'ok' for row in report),
                   failed=sum(row['status'] != 'ok' for row in report),
                   http_attempts=metrics['requests'], charged_bytes=metrics['response_bytes'],
                   acquisition_milliseconds=int(metrics['acquisition_seconds']*1000),
                   command_milliseconds=int((time.monotonic()-started)*1000))
    stop = metrics['stop_reason']
    if stop in STOPS and (len(report) < selected or args.profile and stop != 'request_limit'):
        summary['stop_reason'] = STOPS[stop]
    if args.profile:
        for key in ('rate_first', 'rate_last'):
            if key in metrics:
                print(f'{key}: {metrics[key]}', flush=True)
        print(f'candidate summary: {summary}', flush=True)
    return summary, removed, base_hash


def valid(path, *, observed_at=''):
    """The host's own reader accepts this document."""
    with path.open('rb') as stream:
        run = subprocess.run(['awk', '-f', str(ROOT/'modules/catalog-tables.am'), '-f', str(ROOT/'modules/catalog-parser.am')],
                             stdin=stream, capture_output=True,
                             env=dict(os.environ, AM_YAML_REPOSITORY_OBSERVED_AT=observed_at))
    if run.returncode:
        print(f'{path}: {run.stderr.decode(errors="replace").strip()}', flush=True)
    return run.returncode == 0


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def enrolled(path):
    """Each app's repository file in an apps.yaml: the enrollment, without its labels."""
    return {app: entry['repository'] for app, entry in load(path)['apps'].items()} if path.exists() else None


def validate_links(apps, candidate, catalog):
    """Unchanged files also need to match the new index before it is committed."""
    for name in apps['observations']:
        relative = f'repositories/{name}.yaml'
        path = candidate/'catalog'/relative
        if not path.exists():
            path = catalog/relative
        raw = path.read_bytes()
        if 'observation' not in documents.top(raw):
            raise ValueError(f'{path}: expected a repository using the apps.yaml clock')
        linked_observation(apps, path, raw)


def publish(args, candidate, summary, removed, base_hash):
    files = sorted(p for p in (candidate/'catalog').rglob('*') if p.is_file())
    apps_path = candidate/'catalog/apps.yaml'
    ok = valid(apps_path)
    shared = False
    if ok:
        apps = load(apps_path)
        shared = 'observations' in apps
        for path in files:
            if path == apps_path:
                continue
            try:
                raw = path.read_bytes()
                seen = linked_observation(apps, path, raw) if path.parent.name == 'repositories' and 'observation' in documents.top(raw) else ''
            except (ValueError, KeyError) as error:
                print(error, flush=True)
                ok = False
                continue
            ok = valid(path, observed_at=seen) and ok
    if not ok:
        summary['stop_reason'] = 'internal'
    scratch = args.scratch/'publish'
    git(scratch.parent, 'init', '-q', scratch.name)
    git(scratch, 'remote', 'add', 'origin', args.remote)
    for attempt in range(1, PUSH_ATTEMPTS+1):
        git(scratch, 'fetch', '-q', '--depth=1', 'origin', BRANCH)
        git(scratch, 'checkout', '-q', '--force', '-B', BRANCH, 'FETCH_HEAD')
        catalog = scratch/'catalog'
        # Marek's enrollment edit landed after collect read apps.yaml: the tip's
        # enrollment stands, unpointed files stay, and the next run catches up.
        tip_apps = catalog/'apps.yaml'
        raced = False
        if ok:
            if shared:
                raced = not tip_apps.exists() or hashlib.sha256(tip_apps.read_bytes()).hexdigest() != base_hash
            else:
                raced = enrolled(tip_apps) != enrolled(apps_path)
        if raced:
            print('apps.yaml changed since collect; keeping the tip\'s enrollment', flush=True)
            if shared:
                summary['stop_reason'] = 'internal'
        apply_facts = ok and not (raced and shared)
        if apply_facts and shared:
            try:
                validate_links(apps, candidate, catalog)
            except (OSError, ValueError, KeyError) as error:
                print(error, flush=True)
                summary['stop_reason'] = 'internal'
                apply_facts = False
        if apply_facts:
            for path in files:
                if raced and path == apps_path:
                    continue
                target = catalog/path.relative_to(candidate/'catalog')
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
            for relative in [] if raced else removed:
                (catalog/relative).unlink(missing_ok=True)
        runs_path = catalog/'status/runs.yaml'
        previous = load(runs_path) if runs_path.exists() else None
        runs_path.parent.mkdir(parents=True, exist_ok=True)
        runs_path.write_bytes(documents.encode('runs', documents.runs(previous, run_id=args.run_id, attempt=args.attempt,
                                                                       summary=summary)))
        git(scratch, 'add', '-A', '--', 'catalog')
        git(scratch, '-c', 'user.name=AM catalog', '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com',
            'commit', '-q', '-m', f'catalog: run {args.run_id}-{args.attempt}')
        pushed = subprocess.run(['git', '-C', str(scratch), 'push', '-q', 'origin', f'HEAD:{BRANCH}'], capture_output=True, text=True)
        if pushed.returncode == 0:
            print(f'pushed catalog: run {args.run_id}-{args.attempt} (push attempt {attempt})', flush=True)
            return
        print(f'push attempt {attempt} rejected; retrying on the new tip', flush=True)
    raise SystemExit(f'push rejected {PUSH_ATTEMPTS} times')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--checkout', required=True)
    parser.add_argument('--scratch', type=Path, required=True, help='new directory for candidate and Git worktree')
    parser.add_argument('--remote', required=True)
    parser.add_argument('--run-id', type=int, required=True)
    parser.add_argument('--attempt', type=int, required=True)
    parser.add_argument('--evidence', help='saved GitHub answers instead of the network (tests)')
    batch = parser.add_mutually_exclusive_group()
    batch.add_argument('--batch-size', type=int, default=BATCH_SIZE)
    batch.add_argument('--scheduled', action='store_true', help='size the scheduled batch from live core quota')
    batch.add_argument('--large-batch', action='store_true', help='read up to 3,000 repositories with a separate run budget')
    parser.add_argument('--now', help='the run time (tests)')
    parser.add_argument('--started-at', help='the run start time (tests)')
    parser.add_argument('--shared-clock', action='store_true', help='start storing observation times in apps.yaml')
    args = parser.parse_args(argv)
    args.profile = None
    if args.large_batch:
        args.batch_size = LARGE_BATCH_SIZE
        args.profile = batch_profile(args.batch_size, total_cap=5 * 1024**3 // 2, seconds_cap=35 * 60)
        required = args.profile['request_cap'] + args.profile['reserve']
        if not args.evidence and core_requests_remaining() < required:
            raise SystemExit(f'Large catalog batch requires {required} available core requests.')
    elif args.scheduled:
        args.batch_size = SCHEDULED_BATCH_SIZE
        if not args.evidence:
            available = core_requests_remaining() - host_catalog.RATE_RESERVE - GIT_REQUEST_ALLOWANCE
            args.batch_size = min(args.batch_size, available)
            if args.batch_size < 1:
                print('Scheduled catalog batch skipped: no core requests available above reserve and Git allowance.')
                return
        args.profile = batch_profile(args.batch_size, total_cap=2 * 1024**3, seconds_cap=30 * 60)
        print(f'Scheduled catalog batch: up to {args.batch_size} repositories', flush=True)
    args.scratch.mkdir(parents=True)
    candidate = args.scratch/'candidate'
    summary, removed, base_hash = collect(args, candidate)
    publish(args, candidate, summary, removed, base_hash)


if __name__ == '__main__':
    main()
