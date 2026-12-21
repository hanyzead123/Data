# AIOS experiment report

## Environment

- kernel `6.18.58.1-microsoft-standard-WSL2`, virtualization: wsl2
- 16 logical CPUs, 7755 MiB RAM, 2048 MiB swap
- PSI: {'cpu': True, 'memory': True, 'io': True}, cgroup v2

## Sessions

| session | category | seed | rows | gaps | validation | episodes achieved | pressured eps w/ evidence | collector CPU % | storage CSV→Parquet |
|---|---|---|---|---|---|---|---|---|---|
| 20261211T202601Z-bdf793 | cpu | 11 | 409 | 0 | PASS | 12/12 | 9/9 | 1.2 | – |
| 20261211T204634Z-666b14 | io | 31 | 409 | 0 | PASS | 5/9 | 4/4 | 0.5 | 940 KiB → 347 KiB |
| 20261211T203800Z-76d65a | memory | 21 | 408 | 1 | PASS | 5/10 | 6/6 | 1.1 | 1026 KiB → 415 KiB |
| 20261211T205446Z-23e283 | memory | 22 | 510 | 4 | PASS | 8/9 | 4/4 | 1.4 | 1331 KiB → 505 KiB |
| 20261211T210354Z-85ea5f | mixed | 41 | 370 | 0 | PASS | 17/18 | 5/5 | 0.6 | 844 KiB → 315 KiB |
| 20261211T211047Z-9f4f80 | cpu | 12 | 190 | 0 | PASS | 9/10 | 6/6 | 1.1 | 399 KiB → 214 KiB |
| 20261211T211359Z-31f085 | cpu | 12 | 190 | 0 | PASS | 10/10 | 7/7 | 0.8 | 397 KiB → 211 KiB |

## Workload family calibration (system PSI *some* % per intensity step)

| family | session | points (u: some%) | max level reached | monotonic |
|---|---|---|---|---|
| cpu_bursty | 20261211T202601Z-bdf793 | 0.15: 0.0, 0.40: 19.4, 0.70: 67.9, 1.00: 89.9 | critical | True |
| cpu_ctxswitch | 20261211T202601Z-bdf793 | 0.15: 1.7, 0.40: 32.1, 0.70: 69.6, 1.00: 86.5 | critical | True |
| cpu_spin | 20261211T202601Z-bdf793 | 0.15: 0.0, 0.40: 55.4, 0.70: 94.3, 1.00: 95.0 | critical | True |
| io_rand_read_direct | 20261211T204634Z-666b14 | 0.15: 21.4, 0.40: 45.6, 0.70: 79.4, 1.00: 87.0 | critical | True |
| io_rand_sync_write | 20261211T204634Z-666b14 | 0.15: 18.5, 0.40: 48.9, 0.70: 86.2, 1.00: 94.4 | critical | True |
| io_seq_write_fsync | 20261211T204634Z-666b14 | 0.15: 26.6, 0.40: 34.9, 0.70: 58.0, 1.00: 61.2 | critical | True |
| mem_alloc_churn | 20261211T203800Z-76d65a | 0.15: 18.6, 0.40: 44.9, 0.70: 48.0, 1.00: 56.1 | critical | True |
| mem_anon_thrash | 20261211T203800Z-76d65a | 0.15: 7.3, 0.40: 0.5, 0.70: 4.3, 1.00: 3.3 | medium | False |
| mem_pagecache | 20261211T203800Z-76d65a | 0.15: 21.2, 0.40: 11.4, 0.70: 5.5, 1.00: 4.6 | high | False |
| mem_alloc_churn | 20261211T205446Z-23e283 | 0.15: 34.9, 0.40: 43.5, 0.70: 54.1, 1.00: 41.1 | critical | False |
| mem_anon_thrash | 20261211T205446Z-23e283 | 0.15: 0.3, 0.40: 4.7, 0.70: 6.6, 1.00: 3.9 | medium | False |
| mem_pagecache | 20261211T205446Z-23e283 | 0.15: 15.0, 0.40: 10.2, 0.70: 5.8, 1.00: 4.0 | high | False |

## Requested vs. observed (collection episodes, primary sustained label)

| resource | requested | episodes | achieved | mean achieved fraction | mean time to reach (s) | mean PSI some % |
|---|---|---|---|---|---|---|
| cpu | normal | 13 | 13 | 0.98 | 44.2 | 0.7 |
| cpu | little | 12 | 11 | 0.93 | 33.2 | 12.9 |
| cpu | medium | 4 | 4 | 1.00 | 91.0 | 28.4 |
| cpu | high | 5 | 5 | 1.00 | 74.1 | 58.3 |
| cpu | critical | 4 | 3 | 0.81 | 133.7 | 77.1 |
| io | normal | 9 | 9 | 0.95 | 4.5 | 0.7 |
| io | little | 1 | 0 | 0.59 | 4.4 | 8.0 |
| io | medium | 3 | 2 | 0.68 | 3.0 | 17.7 |
| io | high | 2 | 0 | 0.00 | 4.8 | 47.2 |
| memory | normal | 14 | 14 | 0.95 | 4.5 | 0.5 |
| memory | little | 2 | 1 | 0.50 | 3.6 | 7.7 |
| memory | medium | 3 | 0 | 0.14 | 4.3 | 15.6 |
| memory | high | 4 | 2 | 0.46 | 6.1 | 27.3 |
| memory | critical | 2 | 2 | 1.00 | 4.2 | 51.1 |

## Episodes not achieved (reported, not hidden)

- 20261211T204634Z-666b14 episode 1 (hold): io requested **high**, status `not_achieved`, achieved fraction 0.00, observed level counts [N|L|M|H|C] = 0|0|0|0|35, families io_rand_sync_write
- 20261211T204634Z-666b14 episode 4 (spike): io requested **high**, status `not_achieved`, achieved fraction 0.00, observed level counts [N|L|M|H|C] = 0|0|0|0|12, families io_rand_read_direct
- 20261211T204634Z-666b14 episode 6 (hold): io requested **little**, status `partial`, achieved fraction 0.59, observed level counts [N|L|M|H|C] = 0|17|12|0|0, families io_seq_write_fsync
- 20261211T204634Z-666b14 episode 7 (hold): io requested **medium**, status `not_achieved`, achieved fraction 0.08, observed level counts [N|L|M|H|C] = 0|0|1|12|0, families io_seq_write_fsync
- 20261211T203800Z-76d65a episode 2 (spike): memory requested **high**, status `safety_limited`, achieved fraction 0.08, observed level counts [N|L|M|H|C] = 0|0|0|1|11, families mem_alloc_churn
- 20261211T203800Z-76d65a episode 4 (hold): memory requested **medium**, status `safety_limited`, achieved fraction 0.08, observed level counts [N|L|M|H|C] = 3|2|2|15|3, families mem_alloc_churn
- 20261211T203800Z-76d65a episode 5 (ramp_up): memory requested **little**, status `safety_limited`, achieved fraction 0.00, observed level counts [N|L|M|H|C] = 0|0|4|9|0, families mem_alloc_churn
- 20261211T203800Z-76d65a episode 6 (ramp_up): memory requested **medium**, status `safety_limited`, achieved fraction 0.00, observed level counts [N|L|M|H|C] = 0|0|0|12|1, families mem_alloc_churn
- 20261211T203800Z-76d65a episode 7 (ramp_up): memory requested **high**, status `safety_limited`, achieved fraction 0.14, observed level counts [N|L|M|H|C] = 0|0|0|2|12, families mem_alloc_churn
- 20261211T205446Z-23e283 episode 3 (hold): memory requested **medium**, status `partial`, achieved fraction 0.33, observed level counts [N|L|M|H|C] = 0|2|17|32|0, families mem_pagecache
- 20261211T210354Z-85ea5f episode 4 (hold): cpu requested **critical**, status `partial`, achieved fraction 0.33, observed level counts [N|L|M|H|C] = 0|0|0|2|1, families cpu_spin
- 20261211T211047Z-9f4f80 episode 3 (post_spike): cpu requested **little**, status `partial`, achieved fraction 0.33, observed level counts [N|L|M|H|C] = 2|1|0|0|0, families cpu_bursty

## Safety and sampling quality

| session | safety actions | worker exits | unachievable events | family switches | missed samples | lateness p99 (ms) |
|---|---|---|---|---|---|---|
| 20261211T202601Z-bdf793 | 0 | 0 | 0 | 0 | 0 | 6.0 |
| 20261211T204634Z-666b14 | 0 | 0 | 0 | 0 | 0 | 0.5 |
| 20261211T203800Z-76d65a | 4 | 0 | 0 | 0 | 1 | 168.6 |
| 20261211T205446Z-23e283 | 0 | 0 | 0 | 0 | 4 | 0.5 |
| 20261211T210354Z-85ea5f | 0 | 0 | 0 | 0 | 0 | 2.5 |
| 20261211T211047Z-9f4f80 | 0 | 0 | 0 | 0 | 0 | 9.4 |
| 20261211T211359Z-31f085 | 0 | 0 | 0 | 0 | 0 | 1.7 |

## Reproducibility (sessions with identical config + seed)

- 20261211T211047Z-9f4f80 vs 20261211T211359Z-31f085: identical schedule: True

| episode | resource | requested | A: status / mean PSI % | B: status / mean PSI % | |Δ PSI| |
|---|---|---|---|---|---|
| 0 | cpu | normal | achieved / 0.0 | achieved / 0.0 | 0.0 |
| 1 | cpu | little | achieved / 15.1 | achieved / 12.8 | 2.3 |
| 2 | cpu | high | achieved / 59.3 | achieved / 58.9 | 0.4 |
| 3 | cpu | little | partial / 8.5 | achieved / 11.4 | 2.9 |
| 4 | cpu | medium | achieved / 29.2 | achieved / 30.7 | 1.5 |
| 5 | cpu | little | achieved / 11.5 | achieved / 12.2 | 0.7 |
| 6 | cpu | normal | achieved / 1.5 | achieved / 1.2 | 0.4 |
| 7 | cpu | little | achieved / 16.5 | achieved / 14.4 | 2.1 |
| 8 | cpu | little | achieved / 12.1 | achieved / 16.6 | 4.5 |
| 9 | cpu | normal | achieved / 0.0 | achieved / 0.0 | 0.0 |

