# Headless and Google Colab operation

The headless runner uses the same `app/engine.py` repair engine as the browser application. It does not start an HTTP server or open a browser.

## Windows command line

Run the bundled launcher from a command window:

```bat
HEADLESS_REPAIR.cmd "D:\\Videos\\input" "D:\\Videos\\repaired"
```

The launcher uses Deep mode, ten CPU workers, and Dual GPU Accuracy by default. Optional arguments are passed to the Python runner. For example:

```bat
HEADLESS_REPAIR.cmd "D:\\Videos\\input" "D:\\Videos\\repaired" --no-playback --no-fallback
```

## Google Colab or Linux VM

Install dependencies once:

```bash
bash install.sh
```

The installer checks FFmpeg, libde265, the OpenCL loader, NumPy, and (when exposed) the NVIDIA driver. It ignores the harmless r2u source-index warning present in some Colab images.

Then run:

Copy the project into the notebook or VM, then run:

```bash
bash run.sh
```

The script asks for the full input folder path and full output folder path. It installs or checks FFmpeg, libde265, OpenCL loader support, and NumPy when `INSTALL_DEPS=1`, which is the default.

Recovery acceptance defaults to 95%. A result below the threshold is automatically retried once with full-history replay. Override it with `--min-recovery 98`.

The script defaults to:

```text
mode       deep
GPU route  distributed-accurate
workers    available CPU count
```

Environment overrides are supported:

```bash
REPAIR_GPU=distributed-accurate REPAIR_WORKERS=16 bash run.sh
```

The runner scans input subfolders recursively. It writes persistent state and reports directly into the output folder:

```text
output/
  queue_state.json
  summary.json
  summary.csv
  summary.html
  headless.log
  queue_reports/<timestamp>/
    Recovery.html
    Recovery.xlsx
    Recovery.pdf (when a browser PDF renderer is available)
  recovered/
    video_recovered.mp4
    video_playback.mp4
  reports/
    video_recovery_report.json
  .work/<job id>/
    search checkpoints
    report.json
```

If the process stops, run the same command again with the same output folder. Completed jobs are retained. Queued or interrupted jobs resume from their saved engine checkpoints. Failed jobs remain failed unless `--retry-failed` is added.

## GPU support and expectations

A high-powered NVIDIA GPU can accelerate candidate scoring in `distributed` and `distributed-accurate` modes. The decoder and candidate generation remain CPU work, so total runtime depends on CPU threads, video resolution, the number of ambiguous byte positions, and the number of candidate replays.

The Windows build uses the installed NVIDIA driver and CUDA runtime. Linux support uses the CUDA driver library and NVRTC when they are discoverable as `libcuda.so.1` and `libnvrtc.so`. Intel OpenCL is optional. If a device cannot be initialized, the same job continues with the available device or CPU and records the fallback in the report.

Deep distributed replay uses a conservative leader-first optimization. When one candidate has a large score margin, the engine fully replays that candidate and skips the remaining shortlist only if syntax, temporal continuity, noise, and coherence checks all pass. `REPAIR_REPLAY_LIMIT` can lower the maximum replay shortlist for controlled experiments. The native libde265 API does not expose serializable decoder-state snapshots, so the engine does not fake snapshots by dropping reference pictures, which could reduce recovery accuracy.

Replay also uses a short reference window first. The default is 24 recent reference frames, controlled by `REPAIR_REFERENCE_WINDOW`. Any decoder failure automatically retries the candidate with the full GOP history. Set the value to `0` for full-history replay on every candidate.

Colab GPU runtimes such as T4, L4, A100, and similar NVIDIA environments can help when the CUDA driver is exposed to the notebook. A GPU that is visible to `nvidia-smi` but lacks the driver API or NVRTC library will fall back to CPU scoring. GPU performance does not guarantee a proportional total speedup because native frame decoding and reference replay remain CPU-heavy.

Use `distributed-accurate` when recovery quality is the priority. Use `distributed` for a faster search with a smaller replay shortlist. Use `cpu` when reproducibility or a GPU-free VM is more important than speed.

## Direct Python invocation

The runner can also be called without the shell wrapper:

```bash
python3 app/headless.py \
  --input /content/corrupted \
  --output /content/repaired \
  --recursive \
  --mode deep \
  --gpu distributed-accurate \
  --workers 16
```

The exit code is zero when every discovered file is `verified` or `review`. It is two when one or more files remain failed, and three for a runner setup error.
