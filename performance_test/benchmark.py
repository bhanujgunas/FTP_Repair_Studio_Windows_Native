#!/usr/bin/env python3
"""Compare FTP Repair Studio CPU, CUDA, CPU+GPU, and TPU availability.

Usage: python benchmark.py [--input PATH] [--output DIR] [--threads 10]
       python benchmark.py --setup
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SAMPLE = HERE / "sample_corrupted.mp4"
MODES = [
    ("CPU only", "cpu", "CPU candidate decoding and scoring"),
    ("GPU (CUDA)", "auto", "CPU candidate decoding with NVIDIA CUDA scoring"),
    ("Dual (CPU + GPUs)", "distributed-accurate", "CPU decoding plus Intel OpenCL and NVIDIA CUDA scoring"),
]


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def setup_check() -> int:
    print(f"Platform: {platform.platform()}")
    print(f"Python:   {sys.version.split()[0]} ({sys.executable})")
    ok = True
    try:
        import numpy  # noqa: F401
        print(f"NumPy:    {numpy.__version__}")
    except Exception as exc:
        print(f"NumPy:    MISSING ({exc})")
        ok = False
    for program in ("ffmpeg", "ffprobe"):
        found = shutil.which(program)
        print(f"{program}:   {found or 'MISSING'}")
        ok &= bool(found)
    if os.name == "nt":
        dll_dir = os.environ.get("FTP_REPAIR_DLL_DIR")
        if dll_dir:
            print(f"DLL dir:  {dll_dir}")
        elif (Path(r"C:\msys64\ucrt64\bin")).is_dir():
            print(r"DLL dir:  C:\msys64\ucrt64\bin (available; set FTP_REPAIR_DLL_DIR if needed)")
    try:
        subprocess.run([sys.executable, "-m", "py_compile", str(ROOT / "app" / "engine.py")],
                       check=True, stdout=subprocess.DEVNULL)
        print("Engine:   syntax check passed")
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Engine:   check failed ({exc})")
        ok = False
    try:
        sys.path.insert(0, str(ROOT / "app"))
        import engine
        engine.load_library("de265")
        print("HEVC:     native libde265 loaded")
    except Exception as exc:
        print(f"HEVC:     native libde265 unavailable ({exc})")
        ok = False
    finally:
        if sys.path and sys.path[0] == str(ROOT / "app"):
            sys.path.pop(0)
    print("TPU:      unsupported by this repair engine (reported as unavailable, never emulated)")
    print("Setup:    " + ("ready" if ok else "incomplete; follow README.md setup steps"))
    return 0 if ok else 2


def parse_last_report(log_path: Path) -> dict:
    found = {}
    with log_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"stage":"Complete"' not in line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload.get("report"), dict):
                found = payload["report"]
    return found


def gpu_name() -> str:
    tool = shutil.which("nvidia-smi")
    if not tool:
        return "not detected"
    try:
        result = subprocess.run([tool, "--query-gpu=name", "--format=csv,noheader"],
                                capture_output=True, text=True, timeout=10)
        return "; ".join(x.strip() for x in result.stdout.splitlines() if x.strip()) or "not detected"
    except (OSError, subprocess.SubprocessError):
        return "not detected"


def run_one(label: str, backend: str, description: str, source: Path,
            base: Path, threads: int, source_hash: str) -> dict:
    out = base / label.lower().replace(" ", "_").replace("(", "").replace(")", "")
    out.mkdir(parents=True, exist_ok=True)
    log_path = out / "run.log"
    env = os.environ.copy()
    distributed = backend.startswith("distributed")
    env.update({"REPAIR_GPU": backend,
                "REPAIR_ACCURACY": "1" if backend == "distributed-accurate" else "0",
                "REPAIR_MIN_RECOVERY": "95", "REPAIR_FULL_CHECK": "1", "REPAIR_NO_RESUME": "1",
                "REPAIR_SCORE_BATCH": os.environ.get("REPAIR_SCORE_BATCH", "4" if distributed else "20"),
                "REPAIR_REPLAY_CONCURRENCY": os.environ.get("REPAIR_REPLAY_CONCURRENCY", "2" if distributed else "4"),
                "OPENBLAS_NUM_THREADS": os.environ.get("OPENBLAS_NUM_THREADS", "1"),
                "OMP_NUM_THREADS": os.environ.get("OMP_NUM_THREADS", "1"),
                "PYTHONUTF8": "1"})
    if os.name == "nt" and not env.get("FTP_REPAIR_DLL_DIR"):
        candidate = Path(r"C:\msys64\ucrt64\bin")
        if candidate.is_dir():
            env["FTP_REPAIR_DLL_DIR"] = str(candidate)
            env["PATH"] = str(candidate) + os.pathsep + env.get("PATH", "")
    command = [sys.executable, str(ROOT / "app" / "engine.py"), str(source),
               str(out), "--mode", "deep", "--workers", str(threads), "--no-playback"]
    print(f"\n[{label}] starting · backend={backend} · {threads} threads", flush=True)
    started = time.perf_counter()

    def execute(run_env: dict, destination: Path, run_command: list[str]) -> int:
        with destination.open("w", encoding="utf-8", errors="replace") as log:
            process = subprocess.Popen(run_command, cwd=ROOT, env=run_env, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                       errors="replace", bufsize=1)
            assert process.stdout is not None
            for line in process.stdout:
                log.write(line)
                log.flush()
                if line.startswith("{"):
                    try:
                        item = json.loads(line)
                        if item.get("stage") in ("Failed", "Complete") or item.get("percent", 0) % 10 == 0:
                            print(f"  {item.get('stage', 'work')}: {item.get('message', '')[:170]}", flush=True)
                    except json.JSONDecodeError:
                        pass
            return process.wait()

    first_code = execute(env, log_path, command)
    attempts = ["clean checkpoint, fresh run"]
    code = first_code
    fatal_exit_codes = {-6, -9, -11, 0xC0000005, 0xC0000017, 0xC0000409}
    if code in fatal_exit_codes:
        # Native allocators can abort without a Python traceback. Reuse the
        # completed per-frame decisions and cap BLAS helper threads on retry.
        retry_env = env.copy()
        retry_env.pop("REPAIR_NO_RESUME", None)
        retry_env["REPAIR_RESUME_CHECKPOINT"] = "1"
        retry_env["OPENBLAS_NUM_THREADS"] = "1"
        retry_env["OMP_NUM_THREADS"] = "1"
        retry_env["REPAIR_SCORE_BATCH"] = "1"
        retry_env["REPAIR_REPLAY_CONCURRENCY"] = "1"
        retry_command = command.copy()
        worker_arg = retry_command.index("--workers") + 1
        retry_workers = min(4, threads)
        retry_command[worker_arg] = str(retry_workers)
        print(f"[{label}] process exited {code}; retrying checkpoint with {retry_workers} decoder workers and batch 1", flush=True)
        attempts.append(f"checkpoint resume after exit {code}; {retry_workers} decoder workers, batch 1")
        code = execute(retry_env, out / "retry.log", retry_command)
    elapsed = time.perf_counter() - started
    report_path = out / "report.json"
    report = {}
    if report_path.is_file():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    if not report:
        report = parse_last_report(log_path)
    recovered = out / "recovered.mp4"
    output_hash = digest(recovered) if recovered.is_file() else ""
    result = {
        "mode": label, "backend": backend, "description": description,
        "status": report.get("status", "failed" if code else "unknown"),
        "exit_code": code, "attempts": attempts, "seconds": round(elapsed, 2),
        "requested_workers": threads,
        "effective_workers": retry_workers if first_code in fatal_exit_codes else threads,
        "recovery_percent": report.get("recovery_percent"),
        "decoded_frames": report.get("decoded_frames"),
        "expected_frames": report.get("expected_frames"),
        "candidates": report.get("candidates"),
        "cuda_planes": report.get("cuda_planes"),
        "intel_planes": report.get("intel_planes"),
        "scoring_errors": report.get("scoring_errors", {}),
        "input_sha256": source_hash,
        "output_sha256": output_hash,
        "output_matches_input": bool(output_hash and output_hash == source_hash),
        "output": str(recovered) if recovered.is_file() else "",
        "report": str(report_path) if report_path.is_file() else "",
        "log": str(log_path),
    }
    print(f"[{label}] {result['status']} · {elapsed:.1f}s · recovery={result['recovery_percent']}% · sha256={output_hash or 'no output'}", flush=True)
    return result


def save_reports(folder: Path, results: list[dict], meta: dict) -> None:
    cpu_hash = next((r.get("output_sha256") for r in results if r.get("backend") == "cpu"), "")
    cpu_seconds = next((r.get("seconds") for r in results if r.get("backend") == "cpu"), None)
    for r in results:
        r["matches_cpu_output"] = bool(cpu_hash and r.get("output_sha256") and r["output_sha256"] == cpu_hash)
        r["seconds_vs_cpu"] = round(r["seconds"] - cpu_seconds, 2) if r.get("seconds") is not None and cpu_seconds is not None else None
        r["speedup_vs_cpu_percent"] = round(100 * (cpu_seconds - r["seconds"]) / cpu_seconds, 2) if r.get("seconds") is not None and cpu_seconds else None
    payload = {"title": "FTP Repair Studio accelerator comparison", "system": meta,
               "same_input_sha256": results[0]["input_sha256"] if results else "",
               "results": results,
               "tpu": {"status": "unavailable", "reason": "Repair engine has no TPU backend; this host's TPU runtime cannot be used by its candidate decoder/scorer."}}
    (folder / "comparison.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    columns = ["mode", "backend", "status", "seconds", "seconds_vs_cpu", "speedup_vs_cpu_percent",
               "requested_workers", "effective_workers", "recovery_percent", "decoded_frames", "expected_frames", "candidates", "intel_planes",
               "cuda_planes", "output_sha256", "matches_cpu_output", "retry_note"]
    with (folder / "comparison.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results)
    rows = "\n".join("<tr>" + "".join(f"<td>{html.escape(str(r.get(k, '')))}</td>" for k in columns) + "</tr>" for r in results)
    tpu = "Unavailable: the current repair engine has no TPU scoring/decoder implementation."
    doc = f"""<!doctype html><meta charset='utf-8'><title>FTP Repair Studio comparison</title>
<style>body{{font:15px system-ui;margin:2rem;color:#172033}}table{{border-collapse:collapse;width:100%}}th,td{{padding:.55rem;border:1px solid #ccd3df;text-align:left}}th{{background:#eef2f8}}code{{overflow-wrap:anywhere}}</style>
<h1>FTP Repair Studio accelerator comparison</h1><p>System: {html.escape(meta['platform'])}; Python {html.escape(meta['python'])}; {meta['threads']} threads. Deep repair, same sample, 95% threshold, playback encoding disabled.</p>
<p>Input SHA-256: <code>{html.escape(payload['same_input_sha256'])}</code></p><table><thead><tr>{''.join(f'<th>{html.escape(k)}</th>' for k in columns)}</tr></thead><tbody>{rows}</tbody></table>
<h2>TPU</h2><p>{tpu}</p><p>Recovery percentage is decoded-frame coverage; it does not prove visual perfection or original-byte identity. Per-mode logs, recovered files, and engine reports are in the folders beside this report.</p>"""
    (folder / "comparison.html").write_text(doc, encoding="utf-8")
    lines = ["# Accelerator comparison", "", f"Platform: {meta['platform']}",
             f"Python: {meta['python']}; threads: {meta['threads']}",
             f"Same input SHA-256: `{payload['same_input_sha256']}`", "",
             "| Mode | Status | Time (s) | Δ vs CPU (s) | Speedup vs CPU | Workers requested/effective | Recovery | Frames | Candidates | Output SHA-256 | Matches CPU output | Retry note |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|"]
    for r in results:
        frames = f"{r.get('decoded_frames', '')}/{r.get('expected_frames', '')}"
        speed = f"{r['speedup_vs_cpu_percent']}%" if r.get("speedup_vs_cpu_percent") is not None else "n/a"
        recovery = f"{r['recovery_percent']}%" if r.get("recovery_percent") is not None else "n/a"
        workers = f"{r.get('requested_workers', 'n/a')}/{r.get('effective_workers', 'n/a')}"
        lines.append(f"| {r['mode']} | {r['status']} | {r.get('seconds') if r.get('seconds') is not None else 'n/a'} | {r.get('seconds_vs_cpu') if r.get('seconds_vs_cpu') is not None else 'n/a'} | {speed} | {workers} | {recovery} | {frames} | {r.get('candidates', '')} | `{r.get('output_sha256') or 'n/a'}` | {r.get('matches_cpu_output', False)} | {r.get('retry_note', '')} |")
    lines += ["", "TPU: unavailable; this engine has no TPU backend.",
              "", "Recovery percentage means decoded-frame coverage, not byte-level or visual recovery accuracy."]
    (folder / "comparison.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def refresh_reports(folder: Path) -> int:
    """Refresh a summary after a checkpoint-resumed run finishes outside this process."""
    path = folder / "comparison.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    labels = {"CPU only": "cpu_only", "GPU (CUDA)": "gpu_cuda", "Dual (CPU + GPUs)": "dual_cpu_+_gpus"}
    for row in payload.get("results", []):
        sub = labels.get(row.get("mode"))
        if not sub:
            continue
        run_dir = folder / sub
        output = run_dir / "recovered.mp4"
        report_path = run_dir / "report.json"
        if not output.is_file() or not report_path.is_file():
            continue
        report = json.loads(report_path.read_text(encoding="utf-8"))
        old_code = row.get("exit_code")
        row.update(status=report.get("status", "failed"), exit_code=0,
                   recovery_percent=report.get("recovery_percent"),
                   decoded_frames=report.get("decoded_frames"), expected_frames=report.get("expected_frames"),
                   candidates=report.get("candidates"), cuda_planes=report.get("cuda_planes"),
                   intel_planes=report.get("intel_planes"), scoring_errors=report.get("scoring_errors", {}),
                   output_sha256=digest(output), output=str(output), report=str(report_path))
        if old_code not in (None, 0):
            # Folder creation is immediately before the first engine process.
            # The final report timestamp includes the checkpoint resume.
            row["seconds"] = round(max(0, report_path.stat().st_mtime - run_dir.stat().st_ctime), 2)
            row["retry_note"] = f"First process exited {old_code}; resumed from the saved search checkpoint. Total elapsed is folder creation to final report."
    meta = payload.get("system", {})
    meta.setdefault("nvidia_gpu", gpu_name())
    save_reports(folder, payload.get("results", []), meta)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="damaged sample video (defaults to bundled sample)")
    parser.add_argument("--output", type=Path, help="report/output directory")
    parser.add_argument("--threads", type=int, default=10)
    parser.add_argument("--setup", action="store_true", help="check setup without starting repairs")
    parser.add_argument("--refresh", type=Path, help="refresh reports from completed per-mode output folders")
    parser.add_argument("--modes", nargs="+", choices=("cpu", "gpu", "dual"), default=("cpu", "gpu", "dual"))
    args = parser.parse_args()
    if args.refresh:
        return refresh_reports(args.refresh.expanduser().resolve())
    if args.setup:
        return setup_check()
    source = (args.input or SAMPLE).expanduser().resolve()
    if not source.is_file():
        parser.error(f"sample video not found: {source}; provide --input PATH")
    if not (ROOT / "app" / "engine.py").is_file():
        parser.error(f"app/engine.py not found beside benchmark folder: {ROOT}")
    if setup_check() != 0:
        print("Benchmark stopped before any repair mode started. Fix the setup errors above and rerun.", file=sys.stderr)
        return 2
    if args.threads < 1 or args.threads > 12:
        parser.error("--threads must be between 1 and 12")
    output_dir = (args.output or (HERE / "runs" / time.strftime("%Y%m%d-%H%M%S"))).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    input_hash = digest(source)
    meta = {"platform": platform.platform(), "python": sys.version.split()[0],
            "threads": args.threads, "input": str(source), "input_bytes": source.stat().st_size,
            "nvidia_gpu": gpu_name(),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    results = []
    selected = {"cpu": MODES[0], "gpu": MODES[1], "dual": MODES[2]}
    for key in args.modes:
        results.append(run_one(*selected[key], source, output_dir, args.threads, input_hash))
    results.append({"mode": "TPU", "backend": "unsupported", "description": "No TPU backend in this engine",
                    "status": "unavailable", "exit_code": None, "seconds": None,
                    "recovery_percent": None, "decoded_frames": None, "expected_frames": None,
                    "candidates": None, "cuda_planes": None, "intel_planes": None,
                    "requested_workers": args.threads, "effective_workers": None,
                    "scoring_errors": {}, "input_sha256": input_hash, "output_sha256": "",
                    "output_matches_input": False, "output": "", "report": "", "log": ""})
    if digest(source) != input_hash:
        raise RuntimeError("Input video hash changed during benchmark")
    save_reports(output_dir, results, meta)
    print(f"\nReports saved in {output_dir}\n  comparison.html\n  comparison.md\n  comparison.csv\n  comparison.json")
    return 0 if all(r.get("exit_code") in (0, None) for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
