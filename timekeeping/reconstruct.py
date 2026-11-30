#!/usr/bin/env python3
"""Retrospective conversation reconstruction runner. Python 3.10+, stdlib only."""
import argparse
import calendar
import csv
import datetime as dt
import json
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo('America/Denver')
START, END = 8, 20
FIELDS = ['date', 'start', 'end', 'duration_hrs', 'chat', 'messages', 'url', 'project', 'activity']

def fail(message):
    raise SystemExit(message)

def load(path):
    return json.loads(path.read_text(encoding='utf-8'))

def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    temp.replace(path)

def local_time(date, hour):
    return dt.datetime.combine(dt.date.fromisoformat(date), dt.time(hour), TZ)

def parse_local(value):
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        fail(f'Invalid timestamp: {value!r}')
    return t.replace(tzinfo=TZ) if t.tzinfo is None else t.astimezone(TZ)

def windows(config):
    return {f'{date}T{hour:02d}:00': (date, hour)
            for date in config['working_days'] for hour in range(START, END)}

def query(date, hour, retry=False):
    start, end = local_time(date, hour), local_time(date, hour + 1)
    fmt = lambda t: t.isoformat(timespec='minutes')
    utc = lambda t: fmt(t.astimezone(dt.timezone.utc))
    return (f'Search my ChatGPT conversation history for messages and conversations with activity '
            f'from {fmt(start)} inclusive to {fmt(end)} exclusive (America/Denver; UTC '
            f'{utc(start)} to {utc(end)}). Search by this time window, NOT by project, topic, '
            'or keywords. Retrieve as many distinct messages or activity excerpts as available '
            'within the window, including conversations started earlier that continued during it. '
            'Include timestamp labels, conversation titles or identifiers when available, and enough '
            'context to identify what work was being done. Do not limit retrieval to a single '
            'conversation or assume that the first result is representative. '
            + ('Second pass: seek overlooked activity in this exact interval, including continuation messages and other conversations.' if retry else ''))

def state(root):
    if not (root / 'manifest.json').exists():
        fail('Initialize a month first.')
    config = load(root / 'manifest.json')
    by_id = {key: [] for key in windows(config)}
    ledger = root / 'retrieval.jsonl'
    if ledger.exists():
        for line in ledger.read_text(encoding='utf-8').splitlines():
            if line.strip():
                record = json.loads(line)
                if record['window'] not in by_id:
                    fail(f"Unknown window in ledger: {record['window']}")
                by_id[record['window']].append(record)
    return config, by_id

def init(args):
    try:
        first = dt.date.fromisoformat(args.month + '-01')
    except ValueError:
        fail('Month must be YYYY-MM.')
    dates = [first.replace(day=i) for i in range(1, calendar.monthrange(first.year, first.month)[1] + 1)]
    off, extra = set(args.off), set(args.extra)
    valid = {d.isoformat() for d in dates}
    if (off | extra) - valid or off & extra:
        fail('Off/extra dates must be in the target month and cannot conflict.')
    working = [d.isoformat() for d in dates if (d.weekday() < 5 or d.isoformat() in extra) and d.isoformat() not in off]
    config = {'month': args.month, 'timezone': 'America/Denver', 'window_hours': [START, END],
              'working_days': working, 'confirmed_days_off': sorted(off), 'extra_work_days': sorted(extra)}
    path = args.root / 'manifest.json'
    if path.exists():
        if load(path) != config:
            fail('Manifest already exists and differs. Do not silently change the scope.')
    else:
        save(path, config)
    print(f'{len(working)} working days; {len(windows(config))} required hourly queries.')

def pending(config, by_id):
    jobs = []
    for date in config['working_days']:
        keys = [f'{date}T{hour:02d}:00' for hour in range(START, END)]
        primary = []
        for i, key in enumerate(keys):
            rows = by_id[key]
            if not rows or (rows[-1]['status'] == 'error' and len(rows) < 2):
                primary.append((key, date, START + i, bool(rows)))
        if primary:
            jobs.extend(primary)
            continue
        active = [i for i, key in enumerate(keys) if any(r['status'] == 'work' for r in by_id[key])]
        for i, key in enumerate(keys):
            records = by_id[key]
            if records[-1]['status'] == 'empty' and len(records) == 1 and (not active or min(active) < i < max(active)):
                jobs.append((key, date, START + i, True))
    return jobs

def next_jobs(args):
    config, by_id = state(args.root)
    jobs = pending(config, by_id)
    # A day is the unit of completion: reconstruct it before opening the next.
    current = next((d for d in config['working_days'] if not (args.root / 'days' / f'{d}.json').exists()), None)
    if args.date and current != args.date:
        fail(f'Complete {current} first.')
    jobs = [job for job in jobs if job[1] == current][:args.limit]
    print(json.dumps({'date': current, 'jobs': [
        {'window': key, 'query': query(date, hour, retry), 'attempt': len(by_id[key]) + 1}
        for key, date, hour, retry in jobs],
        'action': 'search' if jobs else ('reconstruct_day' if current else 'export')}, ensure_ascii=False, indent=2))

def read_input(path):
    raw = sys.stdin.read() if path == '-' else Path(path).read_text(encoding='utf-8')
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, list) else [obj]
    except json.JSONDecodeError:
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

def record(args):
    config, by_id = state(args.root)
    current = next((d for d in config['working_days'] if not (args.root / 'days' / f'{d}.json').exists()), None)
    data = read_input(args.input)
    allowed = {key for key,date,_,_ in pending(config, by_id) if date == current}
    accepted = []
    for row in data:
        if not isinstance(row, dict):
            fail('Each retrieval result must be an object.')
        key = row.get('window')
        if key not in allowed:
            fail(f'Window is not a pending job for the active date: {key!r}')
        allowed.remove(key)
        status = row.get('status')
        if status not in ('work', 'personal_only', 'empty', 'error'):
            fail(f'{key}: status must be work, personal_only, empty, or error.')
        previous = by_id[key]
        if row.get('attempt') != len(previous) + 1:
            fail(f'{key}: incorrect attempt number.')
        if not isinstance(row.get('summary'), str) or not row['summary'].strip():
            fail(f'{key}: a short search-result summary is required.')
        observations = row.get('observations', [])
        if not isinstance(observations, list):
            fail(f'{key}: observations must be a list.')
        if status == 'work' and not observations:
            fail(f'{key}: work requires at least one observed activity item.')
        for obs in observations:
            if not isinstance(obs, dict) or not isinstance(obs.get('activity'), str) or not obs['activity'].strip():
                fail(f'{key}: observations need an activity description.')
            if obs.get('timestamp'):
                t = parse_local(obs['timestamp'])
                date, hour = windows(config)[key]
                if not local_time(date, hour) <= t < local_time(date, hour + 1):
                    fail(f'{key}: timestamp outside window: {obs["timestamp"]}.')
        row = {'window': key, 'attempt': len(previous) + 1, 'status': status,
               'summary': row['summary'], 'observations': observations}
        by_id[key].append(row)
        accepted.append(row)
    with (args.root / 'retrieval.jsonl').open('a', encoding='utf-8') as f:
        for row in accepted:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
    print(f'Recorded {len(accepted)} search results.')

def day(args):
    config, by_id = state(args.root)
    date = args.date
    current = next((d for d in config['working_days'] if not (args.root / 'days' / f'{d}.json').exists()), None)
    if date != current:
        fail(f'Complete {current} first.')
    if any(d == date for _,d,_,_ in pending(config, by_id)):
        fail('Finish this date’s required retrieval windows first.')
    rows = read_input(args.input)
    if len(rows) != 1 or not isinstance(rows[0], dict):
        fail('Provide one daily reconstruction object.')
    obj = rows[0]
    if obj.get('date') != date or not isinstance(obj.get('summary'), str) or not obj['summary'].strip():
        fail('Daily reconstruction needs date and summary.')
    segments = obj.get('sessions')
    if not isinstance(segments, list):
        fail('Daily reconstruction requires a sessions list; use [] only if no work was identified.')
    has_work = any(any(r['status'] == 'work' for r in by_id[k]) for k, (d, _) in windows(config).items() if d == date)
    if has_work and not segments:
        fail('Work was identified but no sessions were estimated. Reconstruct the day.')
    checked = []
    for segment in segments:
        for field in ('start', 'end', 'project', 'activity', 'chat'):
            if not isinstance(segment.get(field), str) or not segment[field].strip():
                fail(f'{date}: each session requires {field}.')
        start, end = parse_local(segment['start']), parse_local(segment['end'])
        if start.date().isoformat() != date or end.date().isoformat() != date or end <= start:
            fail(f'{date}: invalid session interval.')
        messages = segment.get('messages')
        if messages is not None and (not isinstance(messages, int) or isinstance(messages, bool) or messages < 0):
            fail('messages must be a nonnegative integer or null.')
        checked.append((start, end, segment))
    checked.sort(key=lambda x: x[0])
    if any(checked[i][0] < checked[i-1][1] for i in range(1, len(checked))):
        fail(f'{date}: reconstructed sessions overlap. Resolve double counting within ChatGPT activity.')
    normalized = [{**seg, 'start': start.isoformat(timespec='minutes'), 'end': end.isoformat(timespec='minutes')}
                  for start,end,seg in checked]
    save(args.root / 'days' / f'{date}.json', {'date': date, 'summary': obj['summary'], 'sessions': normalized})
    print(f'{date}: saved {len(normalized)} estimated sessions.')

def status(args):
    config, by_id = state(args.root)
    jobs = pending(config, by_id)
    missing_days = [date for date in config['working_days'] if not (args.root / 'days' / f'{date}.json').exists()]
    print(json.dumps({'month': config['month'], 'windows_attempted': sum(bool(rows) for rows in by_id.values()),
                      'windows_total': len(by_id), 'pending_queries': len(jobs),
                      'failed_after_retry': [k for k, rows in by_id.items() if len(rows) >= 2 and rows[-1]['status'] == 'error'],
                      'dates_needing_reconstruction': missing_days, 'export_ready': not jobs and not missing_days}, indent=2))

def export(args):
    config, by_id = state(args.root)
    missing = [date for date in config['working_days'] if not (args.root / 'days' / f'{date}.json').exists()]
    jobs = pending(config, by_id)
    if jobs or missing:
        fail(f'Export blocked: {len(jobs)} pending queries; {len(missing)} missing daily reconstructions. Run status.')
    out = args.root / 'chatgpt_sessions.csv'
    with out.open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        for date in config['working_days']:
            for seg in load(args.root / 'days' / f'{date}.json')['sessions']:
                start, end = parse_local(seg['start']), parse_local(seg['end'])
                writer.writerow({'date': date, 'start': start.strftime('%H:%M'), 'end': end.strftime('%H:%M'),
                                 'duration_hrs': round((end-start).total_seconds()/3600, 4),
                                 **{k: seg.get(k, '') for k in FIELDS[4:]}})
    print(out)

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', type=Path, required=True, help='Private/local run directory for one month')
    sub = p.add_subparsers(dest='command', required=True)
    a = sub.add_parser('init'); a.add_argument('--month', required=True); a.add_argument('--off', nargs='*', default=[]); a.add_argument('--extra', nargs='*', default=[]); a.set_defaults(func=init)
    a = sub.add_parser('next'); a.add_argument('--date'); a.add_argument('--limit', type=int, default=12); a.set_defaults(func=next_jobs)
    a = sub.add_parser('record'); a.add_argument('--input', required=True); a.set_defaults(func=record)
    a = sub.add_parser('day'); a.add_argument('--date', required=True); a.add_argument('--input', required=True); a.set_defaults(func=day)
    sub.add_parser('status').set_defaults(func=status)
    sub.add_parser('export').set_defaults(func=export)
    args = p.parse_args()
    args.func(args)

if __name__ == '__main__':
    main()
