# Accelerator comparison

Platform: Windows-11-10.0.26300-SP0
Python: 3.14.11; threads: 10
Same input SHA-256: `3bd5a59935c1c381b8ec993422bdd6f2143ddb041021ed298bb00dcb7b035912`

| Mode | Status | Time (s) | Δ vs CPU (s) | Speedup vs CPU | Recovery | Frames | Candidates | Output SHA-256 | Matches CPU output | Retry note |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| CPU only | verified | 1011.52 | 0.0 | 0.0% | 100% | 403/403 | 136285 | `093fded1b5868d1df4d6e727fb26448ea3fb28cd1378b3821c38b83561e9d5d7` | True |  |
| GPU (CUDA) | verified | 988.9 | -22.62 | 2.24% | 100% | 403/403 | 136285 | `093fded1b5868d1df4d6e727fb26448ea3fb28cd1378b3821c38b83561e9d5d7` | True |  |
| Dual (CPU + GPUs) | verified | 1659.03 | 647.51 | -64.01% | 100% | 403/403 | 463617 | `093fded1b5868d1df4d6e727fb26448ea3fb28cd1378b3821c38b83561e9d5d7` | True | First process exited 3221226505; resumed from the saved search checkpoint. Total elapsed is folder creation to final report. |
| TPU | unavailable | n/a | n/a | n/a | n/a | None/None | None | `n/a` | False |  |

TPU: unavailable; this engine has no TPU backend.

Recovery percentage means decoded-frame coverage, not byte-level or visual recovery accuracy.
