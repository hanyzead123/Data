"""Prepare stable measured rows, with explicit disjoint session splits."""
import argparse
import json
from pathlib import Path
from .storage import read_table, CsvTableWriter
from .validation import validate_session
from .balance import BalanceTracker
from .features import describe_columns


def prepare(groups, output, resource):
    out = Path(output)
    if out.exists():
        raise ValueError('Output must be a new directory')
    seen = set()
    policies = set()
    splits = {}
    for name, dirs in groups.items():
        rows = []
        for d in dirs:
            meta = json.loads((Path(d)/'session.json').read_text())
            sid = meta['session_id']
            if sid in seen:
                raise ValueError(f'Duplicate session: {sid}')
            seen.add(sid)
            cfg = meta['config']
            policies.add((meta['schema_version'], meta['threshold_fingerprint'],
                          cfg['labeling']['primary_scope'], cfg['labeling']['sustained_window_s'],
                          cfg['sampling']['interval_s']))
            if not validate_session(d, write=False)['passed']:
                raise ValueError(f'Integrity validation failed: {d}')
            rows.extend(r for r in read_table(d, 'system_metrics')
                        if r['phase'] == 'collection' and not r['is_transient']
                        and r.get('label_'+resource) in range(5))
        if not rows:
            raise ValueError(f'No eligible rows in {name}')
        splits[name] = rows
    if len(policies) != 1:
        raise ValueError('Incompatible session policies or sampling intervals')
    report = {'target': 'label_'+resource, 'splits': {}}
    for name, rows in splits.items():
        tracker = BalanceTracker()
        for row in rows:
            tracker.observe(row)
        counts = tracker.counts[resource]
        if not all(counts):
            raise ValueError(f'{name} missing classes: {counts}; collect more sessions')
        report['splits'][name] = {'counts': counts, 'rows': len(rows),
                                  'sessions': sorted({r['session_id'] for r in rows})}
        if name == 'train':
            report['train_class_weights'] = {i: len(rows)/(5*n) for i,n in enumerate(counts)}
    # Current-pressure classification: exclude PSI, generator state and labels.
    schemas = [set(r) for rows in splits.values() for r in rows]
    common = set.intersection(*schemas)
    features = sorted(d['name'] for d in describe_columns(sorted(common))
                      if d['role'] == 'feature' and d['source']
                      and d['name'] != 'vm_oom_kill_total')
    # Select usable columns on training data only; leave other missing values
    # for a train-fitted imputer in the downstream model pipeline.
    features = [c for c in features if any(r.get(c) is not None for r in splits['train'])]
    if not features:
        raise ValueError('No usable predictive features')
    report['input_features'] = features
    report['missing_value_policy'] = 'Fit imputation on training split only'
    columns = ['session_id', 'sample_index', 'ts_monotonic', 'label_'+resource] + features
    out.mkdir(parents=True)
    for name, rows in splits.items():
        writer = CsvTableWriter(str(out/(name+'.csv')), columns)
        try:
            writer.write_many([{c: r.get(c) for c in columns} for r in rows])
        finally:
            writer.close()
    (out/'balance_report.json').write_text(json.dumps(report, indent=2))
    return report


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('train', 'validation', 'test'):
        p.add_argument('--'+name, nargs='+', required=True)
    p.add_argument('--output', required=True)
    p.add_argument('--resource', choices=['cpu','memory','io','overall'], required=True)
    a = p.parse_args()
    print(json.dumps(prepare({n: getattr(a,n) for n in ('train','validation','test')}, a.output, a.resource), indent=2))
