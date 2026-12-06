# Authenticated employee QA load

Each row combines three five-minute constant-arrival windows on one workstation. Latency includes the successful answer and receipt reopen. Each p95 column gives the median of the three per-window p95s in milliseconds. Failures and dropped arrivals are counted separately. Login and warm-up precede each window.

| Offered QA/min | Profile | Completed | Failed | Dropped | Follow-up attempts | Ordinary p95 ms | Compound p95 ms | Target gate |
|---:|---|---:|---:|---:|---:|---:|---:|---|
| 6 | baseline | 75 | 15 | 0 | 0 | 3,774 | 5,120 | fail |
| 6 | single | 91 | 0 | 0 | 0 | 3,248 | 6,470 | pass |
| 6 | targeted | 92 | 0 | 0 | 0 | 2,760 | 3,958 | pass |
| 15 | baseline | 184 | 36 | 8 | 0 | 45,569 | 48,448 | stress |
| 15 | single | 227 | 0 | 0 | 0 | 5,178 | 6,267 | stress |
| 15 | targeted | 226 | 0 | 0 | 0 | 2,718 | 3,839 | stress |
| 30 | baseline | 135 | 95 | 222 | 0 | 81,218 | 82,973 | stress |
| 30 | single | 299 | 13 | 140 | 0 | 54,451 | 53,862 | stress |
| 30 | targeted | 396 | 0 | 57 | 0 | 39,264 | 40,004 | stress |

The release target is 6 QA/min with zero failed tasks and zero dropped arrivals. Compared with the contemporaneous control at the same rate, ordinary p95 must be at most 1.2 times baseline and compound p95 at most 2 times baseline. 15 and 30 QA/min are stress measurements.

[Per-window records](load/) · [Aggregates and ratios](load-results.json)
