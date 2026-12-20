"""Observed-label accounting; never modifies labels or safety settings."""
from .config import LEVEL_NAMES, RESOURCES

DEFAULT_BALANCE = {"enabled": True, "adaptive": True, "min_fraction": 0.10,
                   "tolerance": 0.05, "min_hold_s": 30}


def settings(cfg):
    return {**DEFAULT_BALANCE, **cfg['schedule'].get('balance', {})}


class BalanceTracker:
    def __init__(self):
        self.counts = {r: [0]*5 for r in RESOURCES + ['overall']}
        self.missing = dict.fromkeys(self.counts, 0)

    def observe(self, row):
        for r, counts in self.counts.items():
            v = row.get('label_' + r)
            if v in range(5):
                counts[int(v)] += 1
            else:
                self.missing[r] += 1

    def targets(self, category, planned):
        active = RESOURCES if category == 'mixed' else [category]
        # Keep mixed targets at or below the least-covered overall level.
        # This is a heuristic: overall is max(resource labels), not independent.
        overall = min(range(5), key=lambda l: (self.counts['overall'][l], l))
        out = dict(planned)
        for r in active:
            levels = range(overall + 1) if category == 'mixed' else range(5)
            out[r] = min(levels, key=lambda l: (self.counts[r][l], l != planned[r], l))
        # A low overall level is easier to sustain with one active resource.
        # Avoid memory reclaim spilling into I/O when seeking overall Little.
        if category == 'mixed' and overall == 1:
            r = min(('cpu', 'io'), key=lambda r: self.counts[r][1])
            return {k: int(k == r) for k in RESOURCES}
        if category == 'mixed' and max(out.values()) < overall:
            r = min(active, key=lambda r: self.counts[r][overall])
            out[r] = overall
        return out

    def report(self, cfg):
        b = settings(cfg)
        result = {}
        for r, c in self.counts.items():
            n = sum(c)
            f = [v/n if n else 0 for v in c]
            result[r] = {'counts': dict(zip(LEVEL_NAMES, c)),
                         'fractions': dict(zip(LEVEL_NAMES, f)), 'valid': n,
                         'missing_labels': self.missing[r],
                         'rare_classes': [l for l, v in zip(LEVEL_NAMES, f) if v < b['min_fraction']],
                         'imbalance_ratio': max(c)/min(c) if min(c) else None,
                         'within_target_band': all(abs(v-.2) <= b['tolerance']+1e-9 for v in f),
                         'coverage_ok': n > 0 and all(v >= b['min_fraction'] for v in f)}
        return result
