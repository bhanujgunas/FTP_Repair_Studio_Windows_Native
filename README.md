# FTP Repair Studio

FTP Repair Studio repairs supported FTP ASCII transfer damage in H.264 and HEVC videos. It runs locally on Windows and also includes a headless runner for Linux, virtual machines, and Google Colab.

## Windows quick start

1. Run `install.bat` once to install MSYS2, native Python, FFmpeg, and HEVC support.
2. Put `.mp4`, `.mov`, or `.m4v` files in `input`.
3. Run `START.cmd`.
4. Open <http://127.0.0.1:8766> manually when you want to use the UI.

The command window shows live progress, queue totals, elapsed time, and an ETA. The browser is not opened automatically. Finished files are written to `Queue/Exports` and the browser provides queue filtering and reports.

The UI and headless runner use a 95% go-enough recovery threshold by default. A result below the threshold automatically gets one slower full-history check of the affected repair path. Change it in the UI or with `--min-recovery 98`.

The UI also lets you tune distributed candidate batch size (1–24) and concurrent reference replays (1–4). The defaults are 4 and 2 to limit decoder memory use. Larger values can feed accelerators more work, while a failed native allocation automatically restarts the saved repair with fewer threads, a smaller batch, and fewer concurrent replays.

## Headless and Colab

On Linux or Google Colab, run `bash install.sh` once before the launcher. It installs the required system libraries and NumPy, tolerates the optional r2u source warning found in some Colab images, and validates the Python files.

For a folder-to-folder run without the web UI:

```bash
bash run.sh
```

The script asks for full input and output paths. On Windows, use `HEADLESS_REPAIR.cmd` instead. The headless runner persists queue state, resumes checkpoints, retries compatible accelerators, and writes HTML, CSV, JSON, Excel, PDF, and log files in the output folder. See [`docs/HEADLESS.md`](docs/HEADLESS.md).

## Reports and recovery percentage

Reports include per-file status, decoded frame coverage, warnings, selected acceleration, elapsed time, and recovery percentage. Recovery percentage is a coverage/validation indicator, not a guarantee that every damaged byte or visual artifact was restored. Always review repaired video before discarding the original.

Deep distributed mode uses conservative leader-first replay reduction. It validates a clearly dominant candidate before skipping redundant reference replays. Native decoder snapshots are not assumed because libde265 does not expose a safe snapshot/restore API.

Candidate replay first analyzes a 24-frame reference window. If the short replay cannot decode cleanly, it automatically retries with the complete GOP history. Set `REPAIR_REFERENCE_WINDOW` to change the window, or set it to `0` to always use full history.

## Hardware

CPU-only mode works everywhere. CUDA and OpenCL acceleration are optional. A stronger NVIDIA GPU can speed candidate scoring, but the workload remains constrained by video size, memory, codec support, and the repair search complexity. Automatic fallback keeps a job running when a selected accelerator is unavailable.

## Data and privacy

Processing is local. Originals remain in `input`; working data and reports are stored under the selected queue/output folder. The repository intentionally excludes videos, queue contents, reports, caches, and archives through `.gitignore`.

## Documentation

- [`docs/HEADLESS.md`](docs/HEADLESS.md) — CLI, Colab, persistent output, and GPU guidance
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — system model and workflow diagrams
- [`Read me.txt`](Read%20me.txt) — Windows user guide

