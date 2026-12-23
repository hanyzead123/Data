from aios.sampler import SystemSampler, _rate
from aios.procfs import parse_schedstat
from aios.features import describe_columns


def test_cpu_delta():
    sampler = SystemSampler()
    row = {}
    sampler._psi(row, {'psi_cpu': {'some': {'total': 120000}}},
                 {'psi_cpu': {'some': {'total': 20000}}}, 0.5)
    assert row['psi_cpu_some_total_delta_us'] == 100000
    assert row['psi_cpu_some_pct'] == 20
    sampler._psi(row, {'psi_cpu': {'some': {'total': 1}}},
                 {'psi_cpu': {'some': {'total': 2}}}, 1)
    assert row['psi_cpu_some_total_delta_us'] is None
    assert _rate(2, 1, float('nan')) is None
    assert describe_columns(['psi_cpu_some_total_delta_us'])[0]['role'] == 'pressure'


def test_schedstat_identity():
    result = parse_schedstat('version 17\ncpu0 0 0 0 0 0 0 10 20 30\n')
    assert result['cpu_ids'] == ['cpu0']
    assert result['version'] == '17'
    assert result['wait_ns'] == 20
    assert parse_schedstat('version 17\n') is None
