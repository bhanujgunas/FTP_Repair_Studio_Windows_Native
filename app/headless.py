#!/usr/bin/env python3
"""Headless batch runner for FTP Repair Studio.

Uses the same engine.py as the browser application and keeps all state under
the requested output directory so a VM or notebook can resume safely.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

try:
    from native_files import file_times
except ImportError:
    file_times = None

ROOT = Path(__file__).resolve().parent
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v"}
TERMINAL = {"verified", "review", "failed", "cancelled"}


def safe_name(value):
    value = Path(str(value).replace("\\", "/")).name
    bad = '<>:"/\\|?*'
    value = "".join("_" if ord(c) < 32 or c in bad else c for c in value).strip(" .")
    return (value or "video")[:160]


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def format_eta(seconds):
    if seconds is None:
        return "calculating"
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def key_for(path):
    stat = path.stat()
    return hashlib.sha256(
        f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}".encode()
    ).hexdigest()[:24]


class HeadlessRunner:
    def __init__(self, args):
        self.args = args
        self.input = Path(args.input).expanduser().resolve()
        self.output = Path(args.output).expanduser().resolve()
        self.work = self.output / ".work"
        self.recovered = self.output / "recovered"
        self.reports = self.output / "reports"
        self.queue_reports = self.output / "queue_reports"
        self.state_path = self.output / "queue_state.json"
        self.log_path = self.output / "headless.log"
        self.state = {"version": 1, "updated": now(), "jobs": {}}
        self.started = time.monotonic()
        self.last_print = None

    def prepare(self):
        if not self.input.exists():
            raise FileNotFoundError(f"Input folder does not exist: {self.input}")
        if not self.input.is_dir():
            raise NotADirectoryError(f"Input must be a folder: {self.input}")
        for folder in (self.output, self.work, self.recovered, self.reports, self.queue_reports):
            folder.mkdir(parents=True, exist_ok=True)
        if self.state_path.is_file():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("jobs"), dict):
                    self.state = loaded
            except (OSError, ValueError):
                self.state = {"version": 1, "updated": now(), "jobs": {}}

    def sources(self):
        iterator = self.input.rglob("*") if self.args.recursive else self.input.iterdir()
        return sorted(
            (p for p in iterator if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS),
            key=lambda p: str(p).casefold(),
        )

    def discover(self):
        jobs = self.state["jobs"]
        found = []
        for source in self.sources():
            try:
                key = key_for(source)
                stat = source.stat()
            except OSError as exc:
                key = hashlib.sha256(str(source).encode()).hexdigest()[:24]
                stat = None
                jobs.setdefault(key, {
                    "id": key,
                    "source": str(source),
                    "name": source.name,
                    "bytes": 0,
                    "status": "failed",
                    "progress": 0,
                    "stage": "Import failed",
                    "message": str(exc),
                    "error": str(exc),
                    "attempts": [],
                    "created": now(),
                    "updated": now(),
                    "log": [],
                })
                found.append((source, key, exc))
                continue
            job = jobs.get(key)
            if not isinstance(job, dict):
                job = {
                    "id": key,
                    "source": str(source),
                    "name": source.name,
                    "bytes": stat.st_size,
                    "status": "queued",
                    "progress": 0,
                    "stage": "Queued",
                    "message": "Waiting for repair engine",
                    "attempts": [],
                    "created": now(),
                    "updated": now(),
                    "log": [],
                }
                jobs[key] = job
            found.append((source, key, None))
        return found

    def timing(self):
        jobs = list(self.state["jobs"].values())
        done = sum(j.get("status") in TERMINAL for j in jobs)
        samples = [float(j["duration_seconds"]) for j in jobs if j.get("duration_seconds")]
        average = sum(samples) / len(samples) if samples else None
        remaining = 0.0
        for job in jobs:
            if job.get("status") in TERMINAL:
                continue
            if job.get("status") == "running" and job.get("started_monotonic"):
                elapsed = max(0.0, time.monotonic() - job["started_monotonic"])
                progress = max(0.01, min(1.0, float(job.get("progress", 0)) / 100))
                remaining += elapsed * (1 - progress) / progress
            elif average is not None:
                remaining += average
        return {
            "total": len(jobs),
            "done": done,
            "eta_seconds": round(remaining) if remaining else (0 if done == len(jobs) and jobs else None),
            "eta": format_eta(remaining) if remaining else ("complete" if done == len(jobs) and jobs else "calculating"),
            "average_seconds": round(average, 1) if average else None,
        }

    def persist(self):
        self.state["updated"] = now()
        self.state["timing"] = self.timing()
        atomic_json(self.state_path, self.state)
        self.write_reports()

    def print_line(self, message):
        line = f"[{time.strftime('%H:%M:%S')}] {message}"
        print(line, flush=True)
        with self.log_path.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")

    def queue_line(self, job=None):
        timing = self.timing()
        if job:
            name = job.get("name", "job")
            progress = float(job.get("progress", 0))
            frame = ""
            if job.get("frame") and job.get("total"):
                frame = f" frame {job['frame']}/{job['total']}"
            current = f"{name} | {job.get('status', '')} | {progress:5.1f}%{frame} | {job.get('message', '')}"
        else:
            current = "Queue"
        self.print_line(f"{current} | {timing['done']}/{timing['total']} finished | ETA {timing['eta']}")

    def routes(self):
        requested = self.args.gpu
        order = {
            "distributed-accurate": ["distributed-accurate", "distributed", "auto", "cpu"],
            "distributed": ["distributed", "auto", "cpu"],
            "hybrid": ["hybrid", "distributed", "auto", "cpu"],
            "auto": ["auto", "cpu"],
            "cpu": ["cpu"],
        }[requested]
        return order if self.args.fallback else order[:1]

    def run_engine(self, source, job):
        work = self.work / job["id"]
        work.mkdir(parents=True, exist_ok=True)
        report = None
        error = None
        full_check = bool(job.get("full_check"))
        for backend in self.routes():
            attempts = job.setdefault("attempts", [])
            if backend not in attempts:
                attempts.append(backend)
            job.update(status="running", stage="Inspecting", progress=1, backend=backend, started=now(), started_monotonic=time.monotonic())
            self.persist()
            self.queue_line(job)
            command = [sys.executable, "-u", str(ROOT / "engine.py"), str(source), str(work), "--mode", self.args.mode, "--workers", str(self.args.workers)]
            if not self.args.playback:
                command.append("--no-playback")
            env = os.environ.copy()
            env.update(REPAIR_GPU=backend, REPAIR_ACCURACY="1" if backend == "distributed-accurate" else "0", REPAIR_MIN_RECOVERY=str(self.args.min_recovery), REPAIR_FULL_CHECK="1" if full_check else "", REPAIR_REFERENCE_WINDOW="0" if full_check else os.environ.get("REPAIR_REFERENCE_WINDOW","24"), PYTHONUTF8="1")
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1, env=env)
            report = None
            error = None
            for raw in process.stdout:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    self.print_line(f"{job['name']} | {raw}")
                    continue
                if not isinstance(event, dict):
                    continue
                message = str(event.get("message", ""))
                if event.get("stage") == "Failed":
                    error = message
                if event.get("report"):
                    report = event["report"]
                job.update(stage=event.get("stage", job.get("stage")), progress=max(float(job.get("progress", 0)), float(event.get("progress", 0))), message=message)
                for field in ("frame", "total", "encoder"):
                    if field in event:
                        job[field] = event[field]
                job.setdefault("log", []).append(message)
                job["log"] = job["log"][-200:]
                self.persist()
                self.queue_line(job)
            return_code = process.wait()
            if report is None:
                report_path = work / "report.json"
                if report_path.is_file():
                    try:
                        report = json.loads(report_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        report = None
            if return_code == 0 and report and report.get("ffmpeg_decode_passed"):
                if not full_check and not report.get("recovery_acceptable", True):
                    job["full_check"] = True
                    job["message"] = f"Recovery {report.get('recovery_percent','?')}% is below {self.args.min_recovery}%; running full affected-frame check"
                    self.persist()
                    return self.run_engine(source, job)
                return report, None, backend
            error = error or (f"engine exited with code {return_code}")
            job["message"] = f"{backend} failed: {error}"
            self.persist()
            self.queue_line(job)
            if backend != self.routes()[-1]:
                continue
            return report, error, backend
        return report, error or "repair failed", self.routes()[-1]

    def export(self, source, job, report, backend, error):
        work = self.work / job["id"]
        stem = safe_name(source.stem)
        recovered = work / "recovered.mp4"
        playback = work / "playback.mp4"
        outputs = []
        dates = file_times(source) if file_times else None
        if recovered.is_file():
            target = self.recovered / f"{stem}_recovered.mp4"
            shutil.copy2(recovered, target)
            if dates and file_times:
                file_times(target, dates)
            outputs.append(str(target))
        if playback.is_file():
            target = self.recovered / f"{stem}_playback.mp4"
            shutil.copy2(playback, target)
            if dates and file_times:
                file_times(target, dates)
            outputs.append(str(target))
        status = report.get("status", "review") if report else "failed"
        if error:
            status = "failed"
        job.update(status=status, progress=100 if report else job.get("progress", 0), stage="Complete" if report else "Failed", report=report or {}, error=error, outputs=outputs, backend=backend, duration_seconds=round(time.monotonic() - job["started_monotonic"], 2), updated=now())
        job["report_path"] = str(self.reports / f"{stem}_recovery_report.json")
        payload = dict(job["report"])
        payload.update(headless=True, source=str(source), status=status, backend=backend, attempts=job.get("attempts", []), outputs=outputs, error=error, duration_seconds=job["duration_seconds"])
        atomic_json(Path(job["report_path"]), payload)

    def write_reports(self):
        jobs = list(self.state["jobs"].values())
        summary = {"updated": self.state["updated"], "timing": self.timing(), "jobs": jobs}
        atomic_json(self.output / "summary.json", summary)
        fields = ["name", "status", "recovery_percent", "decoded_frames", "expected_frames", "backend", "attempts", "duration_seconds", "error"]
        with (self.output / "summary.csv").open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for job in jobs:
                report = job.get("report") or {}
                writer.writerow({"name": job.get("name"), "status": job.get("status"), "recovery_percent": report.get("recovery_percent"), "decoded_frames": report.get("decoded_frames"), "expected_frames": report.get("expected_frames"), "backend": job.get("backend"), "attempts": " -> ".join(job.get("attempts", [])), "duration_seconds": job.get("duration_seconds"), "error": job.get("error", "")})
        rows = []
        for job in jobs:
            report = job.get("report") or {}
            rows.append("<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(html.escape(str(job.get("name", ""))), html.escape(str(job.get("status", ""))), html.escape(str(report.get("recovery_percent", "—"))), html.escape(str(report.get("decoded_frames", "—"))), html.escape(str(report.get("expected_frames", "—"))), html.escape(str(job.get("error", "")))))
        page = "<!doctype html><meta charset='utf-8'><title>FTP Repair Studio headless report</title><style>body{{font:14px Segoe UI,Arial;margin:32px;color:#183448}}table{{border-collapse:collapse;width:100%}}th,td{{padding:8px;border-bottom:1px solid #d8e2ea;text-align:left}}th{{background:#154258;color:#fff}}</style><h1>FTP Repair Studio headless report</h1><p>Updated {}. ETA {}. {}/{} finished.</p><table><thead><tr><th>File</th><th>Status</th><th>Recovery</th><th>Decoded</th><th>Expected</th><th>Error</th></tr></thead><tbody>{}</tbody></table>".format(html.escape(self.state["updated"]), html.escape(self.timing()["eta"]), self.timing()["done"], self.timing()["total"], "".join(rows))
        (self.output / "summary.html").write_text(page, encoding="utf-8")

    def write_final_report(self):
        try:
            import reports

            folder = self.queue_reports / time.strftime("%Y%m%d-%H%M%S")
            warning = reports.generate(folder, list(self.state["jobs"].values()), now())
            self.state["final_report"] = {
                "directory": str(folder),
                "html": str(folder / "Recovery.html"),
                "xlsx": str(folder / "Recovery.xlsx"),
                "pdf": str(folder / "Recovery.pdf") if (folder / "Recovery.pdf").is_file() else None,
                "warning": warning,
            }
            self.persist()
        except Exception as exc:
            self.state["final_report"] = {"warning": "Final report generation failed: " + str(exc)}
            self.persist()

    def run(self):
        self.prepare()
        entries = self.discover()
        self.persist()
        total = len(entries)
        self.print_line(f"Headless queue | {total} input files | output {self.output}")
        for index, (source, key, scan_error) in enumerate(entries, 1):
            job = self.state["jobs"][key]
            if scan_error:
                job.update(status="failed", stage="Import failed", error=str(scan_error), message=str(scan_error), updated=now())
                self.persist();self.queue_line(job);continue
            if job.get("status") in {"verified", "review"} or (job.get("status") == "failed" and not self.args.retry_failed):
                self.print_line(f"[{index}/{total}] {job['name']} | retained {job['status']} result")
                continue
            report, error, backend = self.run_engine(source, job)
            self.export(source, job, report, backend, error)
            self.persist();self.queue_line(job)
        self.persist()
        self.write_final_report()
        self.print_line(f"Headless queue complete | {self.timing()['done']}/{self.timing()['total']} finished | reports {self.output}")
        return 0 if all(j.get("status") in {"verified", "review"} for j in self.state["jobs"].values()) else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="Folder containing MP4, MOV or M4V files")
    parser.add_argument("--output", required=True, help="Persistent output and report folder")
    parser.add_argument("--recursive", action="store_true", help="Scan input subfolders")
    parser.add_argument("--mode", choices=("balanced", "deep"), default="deep")
    parser.add_argument("--gpu", choices=("distributed-accurate", "distributed", "hybrid", "auto", "cpu"), default="distributed-accurate")
    parser.add_argument("--workers", type=int, default=min(12, os.cpu_count() or 2))
    parser.add_argument("--no-playback", dest="playback", action="store_false", help="Do not create H.264 playback copies")
    parser.add_argument("--no-fallback", dest="fallback", action="store_false", help="Do not test another acceleration route after failure")
    parser.add_argument("--retry-failed", action="store_true", help="Retry failed jobs from the saved state")
    parser.add_argument("--min-recovery", type=float, default=95, help="Go-enough recovery percentage (default: 95)")
    args = parser.parse_args()
    args.workers = max(1, min(12, args.workers))
    args.min_recovery = max(0, min(100, args.min_recovery))
    try:
        return HeadlessRunner(args).run()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Headless runner failed: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
