"""Best-effort guest-visible CPU metadata; never infer host topology."""
import os
from pathlib import Path
from .procfs import read_text


def collect_cpu_environment(proc, sys, cgroup_root):
    def read(path):
        value = read_text(str(path))
        return value.strip() if value is not None else None

    def number(path):
        try:
            return int(read(path))
        except (ValueError, TypeError):
            return None

    cpuinfo = read(Path(proc) / 'cpuinfo') or ''
    records = [dict((k.strip(), v.strip()) for line in block.splitlines()
                    if ':' in line for k, v in [line.split(':', 1)])
               for block in cpuinfo.split('\n\n') if block.strip()]
    cores = {(r['physical id'], r['core id']) for r in records
             if 'physical id' in r and 'core id' in r}
    policies = []
    for path in sorted((Path(sys) / 'devices/system/cpu/cpufreq').glob('policy*')):
        policies.append({'policy': path.name, **{key: number(path / key) for key in
                         ('base_frequency', 'cpuinfo_max_freq', 'cpuinfo_min_freq', 'scaling_cur_freq')}})
    thermal = []
    for path in sorted((Path(sys) / 'class/thermal').glob('thermal_zone*')):
        thermal.append({'type': read(path / 'type'), 'temperature_millicelsius': number(path / 'temp')})
    affinity = sorted(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else None
    quotas = []
    root = Path(cgroup_root).resolve()
    for line in (read(Path(proc) / 'self/cgroup') or '').splitlines():
        if line.startswith('0::'):
            path = (root / line[3:].lstrip('/')).resolve()
            if path == root or root in path.parents:
                while True:
                    quotas.append({'cpu_max': read(path / 'cpu.max'),
                                   'cpuset_cpus_effective': read(path / 'cpuset.cpus.effective')})
                    if path == root:
                        break
                    path = path.parent
    return {'scope': 'guest_or_os_visible_not_physical_host',
            'vendor': next((r['vendor_id'] for r in records if 'vendor_id' in r), None),
            'visible_physical_core_pairs': len(cores) if cores and all('physical id' in r and 'core id' in r for r in records) else None,
            'affinity_cpu_ids': affinity, 'frequency_policies_khz': policies,
            'thermal_zones_at_detection': thermal, 'cgroup_v2_ancestor_limits': quotas,
            'schedstats_enabled': number(Path(proc) / 'sys/kernel/sched_schedstats')}
