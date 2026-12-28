# Portable accelerator comparison

This folder compares the repair engine on one damaged MP4 using CPU-only, NVIDIA CUDA scoring, and the distributed CPU + Intel OpenCL + NVIDIA CUDA accuracy path. It also records TPU as unavailable when the engine has no TPU backend. It never presents a CPU/GPU run as TPU performance.

`benchmark.py` is the only runner. It invokes the repository's existing `app/engine.py`, uses deep repair and 10 worker threads by default, disables playback re-encoding, forces a fresh full run instead of reusing a previous checkpoint, and writes a timestamped folder with each recovered file, engine JSON report, complete run log, and summary in Markdown, HTML, CSV, and JSON.

The distributed accuracy mode uses a smaller candidate batch and two concurrent reference replays to reduce native decoder memory pressure. If a native process still aborts, the runner resumes saved frame decisions with batch size 1, one reference replay at a time, and at most four decoder workers. The requested and effective worker counts are recorded in the report.

The included `sample_corrupted.mp4` is a copy of a locally queued damaged sample. Its SHA-256 is recorded in generated reports. It is included for local tests; do not publish it if you do not have rights to redistribute its contents.

## Windows setup

1. From the repository root, run `install.bat` once. It installs MSYS2's UCRT64 Python, NumPy, FFmpeg, and libde265.
2. Run the benchmark with that same Python runtime:

```powershell
$env:FTP_REPAIR_DLL_DIR = 'C:\msys64\ucrt64\bin'
$env:Path = "$env:FTP_REPAIR_DLL_DIR;$env:Path"
C:\msys64\ucrt64\bin\python.exe performance_test\benchmark.py --setup
C:\msys64\ucrt64\bin\python.exe performance_test\benchmark.py
```

For a custom input and output directory:

```powershell
python performance_test\benchmark.py --input 'D:\videos\damaged.mp4' --output 'D:\benchmark-results' --threads 10
```

## Linux and Google Colab setup

From the repository root:

```bash
bash install.sh
python3 performance_test/benchmark.py --setup
python3 performance_test/benchmark.py
```

`install.sh` and `benchmark.py --setup` both verify that Python can actually load native `libde265`, in addition to checking FFmpeg. The optional r2u `Sources` warning from `apt-get update` is harmless when the package install succeeds; the native decoder check is the definitive test. If it reports the library missing, rerun `bash install.sh`, then rerun `python3 performance_test/benchmark.py --setup` before starting a benchmark.

For a custom path, quote paths that contain spaces:

```bash
python3 performance_test/benchmark.py --input '/content/input/damaged.mp4' --output '/content/results' --threads 10
```

On a GPU VM, install the NVIDIA driver/runtime and Intel OpenCL runtime if the VM exposes both devices. `install.sh` installs the common decoder and OpenCL loader; a loader alone does not provide an Intel GPU. The engine automatically records accelerator scoring errors/fallbacks in each `report.json`.

## Modes

| Report label | Engine setting | Work performed |
| --- | --- | --- |
| CPU only | `REPAIR_GPU=cpu` | CPU candidate decoding and scoring |
| GPU (CUDA) | `REPAIR_GPU=auto` | CPU candidate decoding and NVIDIA CUDA scoring when available |
| Dual (CPU + GPUs) | `REPAIR_GPU=distributed-accurate` | CPU candidate decoding and scoring split across Intel OpenCL and NVIDIA CUDA, with accuracy mode enabled |
| TPU | unsupported | Reported unavailable because this repair engine has no TPU decoder/scorer backend |

`--modes cpu gpu dual` runs all supported modes. You can select a subset, for example `--modes cpu gpu`. The benchmark requires the sample/input to be the same for every mode and verifies its hash before and after all runs.

Recovery percentage in engine reports is decoded-frame coverage, not a guarantee of byte identity or visual quality. Compare the output SHA-256 values as well: equal hashes mean the recovered files are byte-for-byte identical. A failed backend still produces a report row and its log for diagnosis.
