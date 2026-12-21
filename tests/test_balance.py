from aios.balance import BalanceTracker
from aios.config import load_config
from aios.schedule import build_schedule


def test_observed_counts_and_normal_priority():
    b = BalanceTracker()
    for level in [1,2,3,4]*5:
        b.observe({'label_cpu': level})
    assert b.targets('cpu', {'cpu':4,'memory':0,'io':0})['cpu'] == 0
    assert b.counts['cpu'] == [0,5,5,5,5]
    assert b.missing['memory'] == 20
    assert not b.report(load_config())['cpu']['coverage_ok']


def test_initial_coverage():
    for category in ('cpu','memory','io','mixed'):
        cfg = load_config(overrides={'session':{'category':category,'duration_s':600}})
        s = build_schedule(cfg, 42)
        assert abs(sum(p['duration_s'] for p in s)-600)<1e-6
        for r in (['cpu','memory','io'] if category=='mixed' else [category]):
            assert {p['targets'][r] for p in s[:5]} == set(range(5))
        assert s[-1]['kind']=='recovery'


def test_mixed_independent():
    b = BalanceTracker()
    b.observe({'label_cpu':4,'label_memory':0,'label_io':2,'label_overall':4})
    assert b.counts['cpu'][4] == b.counts['memory'][0] == b.counts['io'][2] == 1
