#!/usr/bin/env python3
"""Local-only browser interface for the FTP ASCII MP4 recovery engine."""
from __future__ import annotations
import argparse, collections, datetime, json, mimetypes, os, queue, re, secrets
import shutil, signal, subprocess, sys, tempfile, threading, time, urllib.parse, uuid, webbrowser, zipfile
from pathlib import Path
from native_files import file_times,pick_files,export_video,EPOCH,archive_file
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT=Path(__file__).resolve().parent
STATIC=ROOT/"static"
SESSION=uuid.uuid4().hex
TOKEN=secrets.token_urlsafe(32)
JOBS={};LOCK=threading.RLock();TASKS=queue.Queue()
DATA=None; MAX_BYTES=1024*1024*1024; WORKERS=min(6,os.cpu_count() or 2)
TERMINAL={"verified","review","failed","cancelled"}
_BAR_LAST=0.0
_BAR_SIGNATURE=None
_BAR_WIDTH=32
def timefmt():return datetime.datetime.now().astimezone().isoformat(timespec="seconds")
def safe_name(name):
    name=Path(name.replace("\\","/")).name
    name=re.sub(r'[\x00-\x1f<>:"/\\|?*]',"_",name).strip(" .")
    if name.partition(".")[0].upper() in {"CON","PRN","AUX","NUL",*[f"COM{i}" for i in range(1,10)],*[f"LPT{i}" for i in range(1,10)]}:name="_"+name
    return (name or "video.mp4")[:180]
def public(j):
    return {k:v for k,v in j.items() if k not in ("path","process","_console","_started_mono","started_monotonic")}
def jobdir(j):return Path(j["path"])
def metadata(j):
    # Persist status so local files and history survive a browser/server restart.
    p=jobdir(j)/"job.json";x=public(j);tmp=p.with_suffix(".tmp")
    tmp.write_text(json.dumps(x),encoding="utf-8");tmp.replace(p)

def console(message):
    # A closed terminal or redirected stream must not interrupt recovery.
    try:
        clean="".join(ch if ch.isprintable() else " " for ch in message)
        if globals().get("_BAR_SIGNATURE") is not None:print("\r\033[2K",end="")
        print(f"[{time.strftime('%H:%M:%S')}] {clean}",flush=True)
    except (OSError,ValueError):
        pass

def format_eta(seconds):
    if seconds is None:return "calculating"
    seconds=max(0,int(round(seconds)))
    if seconds<60:return f"{seconds}s"
    minutes,seconds=divmod(seconds,60)
    if minutes<60:return f"{minutes}m {seconds:02d}s"
    hours,minutes=divmod(minutes,60)
    return f"{hours}h {minutes:02d}m"

def queue_timing():
    now=time.monotonic(); jobs=list(JOBS.values())
    total=len(jobs); done=sum(j.get("status") in TERMINAL for j in jobs)
    samples=[float(j["duration_seconds"]) for j in jobs if j.get("duration_seconds")]
    average=sum(samples)/len(samples) if samples else None
    remaining=0.0
    for j in jobs:
        if j.get("status") in TERMINAL:continue
        if j.get("status")=="running" and j.get("_started_mono"):
            elapsed=max(0.0,now-j["_started_mono"])
            progress=max(0.01,min(1.0,float(j.get("progress",0))/100))
            remaining+=elapsed*(1-progress)/progress
        elif average is not None:remaining+=average
    return {"total":total,"done":done,"remaining":max(0, total-done),
            "eta_seconds":max(1,round(remaining)) if remaining else (0 if done==total and total else None),
            "eta":format_eta(remaining) if remaining else ("complete" if done==total and total else "calculating"),
            "average_seconds":round(average,1) if average else None}

def terminal_bar(timing):
    global _BAR_LAST,_BAR_SIGNATURE
    now=time.monotonic();sig=(timing["done"],timing["total"],timing["eta"],timing["remaining"])
    if now-_BAR_LAST<0.75 and sig==_BAR_SIGNATURE:return
    _BAR_LAST=now;_BAR_SIGNATURE=sig
    total=timing["total"];done=timing["done"]
    fraction=done/total if total else 0
    filled=int(_BAR_WIDTH*fraction)
    bar="="*filled+">"*(filled<_BAR_WIDTH)+" "*max(0,_BAR_WIDTH-filled-1)
    try:print(f"\rQueue [{bar}] {done}/{total} | ETA {timing['eta']}",end="",flush=True)
    except (OSError,ValueError):pass

def queue_summary():
    counts=collections.Counter(job["status"] for job in JOBS.values())
    done=sum(counts[k] for k in TERMINAL)
    label="Queue idle" if not counts["queued"] and not counts["running"] else "Queue"
    timing=queue_timing()
    console(f"{label} | {done}/{len(JOBS)} finished | ETA {timing['eta']} | "+
            " | ".join(f"{counts[k]} {k}" for k in
                       ("verified","review","failed","cancelled","running","queued","paused") if counts[k]))
    terminal_bar(timing)

def print_progress(j,changes):
    status=j["status"]
    stage=j["stage"]
    now=time.monotonic()
    if status=="running" and stage in ("Complete","Failed"):
        return  # Wait for process exit and any local exports.
    previous,last,started=j.get("_console",(None,0,now))
    if changes.get("status")=="running":
        started=now
        j["_started_mono"]=now
        j["started_monotonic"]=now
    if status in TERMINAL and j.get("_started_mono"):
        j["duration_seconds"]=round(max(0.0,now-j["_started_mono"]),2)
        metadata(j)
    if status=="running" and stage==previous and now-last<2 and not changes.get("encoder"):
        return
    j["_console"]=(stage,now,started)
    prefix=f"{j['name']} [{j['id'][:6]}]"
    if status=="queued":
        tuning=(f" | batch {j.get('score_batch',4)} | {j.get('replay_concurrency',2)} reference replays"
                if j.get("gpu","").startswith("distributed") else "")
        console(f"{prefix} | {stage} | {j['mode']} | {j.get('current_backend') or j.get('gpu','auto')} | {j.get('workers',WORKERS)} threads"+tuning)
        return
    elapsed=int(now-started)
    duration=f"{elapsed//60:02d}:{elapsed%60:02d}"
    percent=j.get("progress",0)
    line=f"{prefix} | {percent:5.1f}% | {duration} | "
    if status=="running":
        frame=f" | frame {j['frame']}/{j['total']}" if changes.get("frame") and j.get("total") else ""
        console(line+stage+frame+" | "+j.get("message",""))
        queue_summary()
        return
    report=j.get("report") or {}
    result=status.upper() if status!="review" else "NEEDS REVIEW"
    if report.get("recovery_percent") is not None:
        result+=f" | {report['decoded_frames']}/{report['expected_frames']} frames decoded ({report['recovery_percent']}%)"
    if j.get("export_error"):
        result+=" | Export error: "+j["export_error"]
    elif j.get("exports"):
        result+=" | Exported: "+", ".join(j["exports"])
    console(line+result+" | "+j.get("message",""))
    j.pop("_console",None)
    queue_summary()

def update(j,**kwargs):
    with LOCK:
        j.update(kwargs);j["updated"]=timefmt();metadata(j)
        print_progress(j,kwargs)
def log(j,msg):
    with LOCK:
        j["log"]=(j.get("log",[])+[str(msg)[:500]])[-200:]
def discover_outputs(j):
    outputs=[]
    base=Path(j["name"]).stem
    for item,label,name in [("recovered.mp4","Recovered MP4",base+".mp4"),("playback.mp4","H.264 playback copy",base+"_playback.mp4"),("report.json","Recovery report",base+"_recovery_report.json")]:
        p=jobdir(j)/"output"/item
        if p.is_file():outputs.append({"kind":item,"label":label,"name":name,"bytes":p.stat().st_size,"url":f"/api/jobs/{j['id']}/download/{item}"})
    return outputs
def popen_engine(cmd,gpu,accuracy,min_recovery=95,full_check=False,score_batch=4,replay_concurrency=2,resume_checkpoint=False):
    options={"creationflags":subprocess.CREATE_NEW_PROCESS_GROUP} if os.name=="nt" else {"start_new_session":True}
    return subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                            text=True,encoding="utf-8",errors="replace",bufsize=1,
                            env={**os.environ,"REPAIR_ACCURACY":str(int(accuracy)),"REPAIR_GPU":gpu,"REPAIR_MIN_RECOVERY":str(min_recovery),"REPAIR_SCORE_BATCH":str(score_batch),"REPAIR_REPLAY_CONCURRENCY":str(replay_concurrency),"REPAIR_FULL_CHECK":"1" if full_check else "","REPAIR_RESUME_CHECKPOINT":"1" if resume_checkpoint else "","REPAIR_REFERENCE_WINDOW":"0" if full_check else os.environ.get("REPAIR_REFERENCE_WINDOW","24"),"PYTHONUTF8":"1"},**options)
def checkpoint_hint(j):
    out=jobdir(j)/"output"
    if not out.is_dir():return ""
    files=list(out.glob("search-*.jsonl"))+list(out.glob("avc-*.json"))
    for previous in out.parent.glob("previous_attempt_*"):
        files.extend(previous.glob("search-*.jsonl"));files.extend(previous.glob("avc-*.json"))
    best=0
    for path in files:
        try:
            lines=0
            for raw in path.read_bytes().splitlines():
                try:
                    item=json.loads(raw)
                    if isinstance(item,list) and item:lines+=1
                except (TypeError,ValueError):pass
            best=max(best,lines)
        except OSError:pass
    return f"; resuming {best} saved frame decisions" if best else ""
def stop_process(p):
    if p.poll() is not None:return
    try:
        if os.name=="nt":
            r=subprocess.run(["taskkill.exe","/PID",str(p.pid),"/T","/F"],capture_output=True)
            if r.returncode and p.poll() is None:p.kill()
        else:os.killpg(p.pid,signal.SIGTERM)
    except ProcessLookupError:pass
# Keep only one memory-intensive reconstruction active. A second worker may
# enter when a Hybrid job hands its verified file to a hardware encoder.
REPAIR_SLOT=threading.Lock()

def route(j):
    if j.get("gpu")!="hybrid":return j.get("gpu","auto")
    if not j["playback"]:return "hybrid"
    busy={x.get("encoder") for x in JOBS.values() if x["status"]=="running"}
    # On short clips Quick Sync startup can cost more than the overlap saves.
    # Prefer NVENC for small uploads unless the previous job is using it.
    if j["bytes"]<1024*1024 and hardware["nvenc"] is not False and "h264_nvenc" not in busy:
        return "hybrid-nvenc"
    if hardware["qsv"] is not False and ("h264_qsv" not in busy or hardware["nvenc"] is False):
        return "hybrid-qsv"
    if hardware["nvenc"] is not False:return "hybrid-nvenc"
    return "hybrid-cpu"

def enqueue(headers,jid,folder,name,length,mode,dates,native=False,input_key=None):
    j={"id":jid,"name":name,"bytes":length,"path":str(folder),"mode":mode,"playback":headers.get("X-Playback","yes")=="yes","status":"queued","stage":"Queued","progress":0,"message":"Waiting for recovery engine","log":[],"outputs":[],"created":timefmt(),"updated":timefmt()}
    workers=headers.get("X-Workers","")
    j["workers"]=int(workers) if workers in map(str,range(1,13)) else WORKERS
    gpu=headers.get("X-GPU","auto")
    j["gpu"]=gpu if gpu in ("hybrid","cpu","auto","distributed","distributed-accurate") else "auto"
    try:j["score_batch"]=max(1,min(24,int(headers.get("X-Score-Batch","4"))))
    except (TypeError,ValueError):j["score_batch"]=4
    try:j["replay_concurrency"]=max(1,min(4,int(headers.get("X-Replay-Concurrency","2"))))
    except (TypeError,ValueError):j["replay_concurrency"]=2
    try:j["min_recovery"]=max(0,min(100,float(headers.get("X-Min-Recovery","95"))))
    except ValueError:j["min_recovery"]=95.0
    j.update(dates=dates,native=native,input_key=input_key,fallback=headers.get("X-Fallback")!="no")
    with LOCK:
        if input_key:j.update(SETTINGS)
        metadata(j)
        JOBS[jid]=j
        print_progress(j,{})
        response=public(j)
    TASKS.put(jid);return response

def import_file(src,headers,input_key=None):
    if not src.is_file() or src.suffix.lower() not in (".mp4",".mov",".m4v"):
        raise ValueError("Select a local MP4, MOV or M4V")
    length=src.stat().st_size
    if not 0<length<=MAX_BYTES:raise ValueError("Empty file or upload limit exceeded")
    dates=file_times(src)
    jid=uuid.uuid4().hex
    folder=DATA/jid
    name=safe_name(src.name)
    mode="deep" if headers.get("X-Mode")=="deep" else "balanced"
    (folder/"input").mkdir(parents=True)
    try:
        dst=folder/"input"/name
        shutil.copyfile(src,dst)
        if dst.stat().st_size!=length or file_times(src)!=dates:
            raise ValueError("Source changed while importing")
        file_times(dst,dates)
    except Exception:
        shutil.rmtree(folder,ignore_errors=True)
        raise
    return enqueue(headers,jid,folder,name,length,mode,dates,True,input_key)

def preserve_outputs(j,report):
    dates=j.get("dates",{})
    folder=jobdir(j)/"output"
    exported=[]
    for item in discover_outputs(j):
        if not item["kind"].endswith(".mp4"):continue
        path=folder/item["kind"]
        if dates:file_times(path,dates)
        if j.get("native") and report.get("ffmpeg_decode_passed"):
            exported.append(export_video(path,DATA/"Exports",item["name"],dates))
    return exported

SETTLED=threading.Condition(LOCK)
CLEARING=set()

def delete_job_files(j):
    # Use only a direct, application-owned UUID folder in the active data root.
    folder=jobdir(j)
    if (not re.fullmatch(r"[a-f0-9]{32}",j["id"]) or folder!=DATA/j["id"]
            or folder.resolve()!=folder or folder.is_symlink()
            or getattr(folder,"is_junction",lambda:False)()):
        raise OSError("Unexpected queue folder. No files removed.")
    if folder.exists():shutil.rmtree(folder)
    del JOBS[j["id"]]

def clear_jobs(ids):
    with SETTLED:
        if CLEARING or set(ids)!=set(JOBS):
            return {"error":"Queue changed. Refresh and confirm the current list."},409
        CLEARING.update(ids)
        failed=[]
        try:
            for jid in ids:
                j=JOBS[jid]
                if j["status"]=="queued":
                    j.update(status="cancelled",stage="Cancelled")
                elif j["status"]=="running":
                    j.pop("pause_requested",None)
                    j["cancel_requested"]=True
                    if j.get("process"):
                        try:stop_process(j["process"])
                        except OSError:pass
            SETTLED.wait_for(lambda:all(JOBS[k]["status"]!="running" for k in ids),timeout=30)
            for jid in ids:
                j=JOBS[jid]
                if j["status"]=="running":
                    failed.append(j["name"])
                    continue
                try:delete_job_files(j)
                except OSError:
                    failed.append(j["name"])
            return {"removed":len(ids)-len(failed),"failed":failed},200
        finally:
            CLEARING.clear()

import reports

SETTINGS={}
SCANNING=False
SCAN_ERRORS=[]
SUMMARY={}
REPORTS=None

def preferences(h):
    gpu=h.get("X-GPU","distributed-accurate")
    if gpu not in ("distributed-accurate","distributed","auto","hybrid","cpu"):raise ValueError("Invalid acceleration")
    workers=int(h.get("X-Workers") or WORKERS)
    if not 1<=workers<=12:raise ValueError("Invalid worker count")
    try:min_recovery=max(0,min(100,float(h.get("X-Min-Recovery","95"))))
    except ValueError:raise ValueError("Recovery threshold must be between 0 and 100")
    try:score_batch=int(h.get("X-Score-Batch","4"))
    except (ValueError,TypeError):raise ValueError("Candidate batch must be between 1 and 24")
    if not 1<=score_batch<=24:raise ValueError("Candidate batch must be between 1 and 24")
    try:replay_concurrency=int(h.get("X-Replay-Concurrency","2"))
    except (ValueError,TypeError):raise ValueError("Reference replay concurrency must be between 1 and 4")
    if not 1<=replay_concurrency<=4:raise ValueError("Reference replay concurrency must be between 1 and 4")
    return dict(gpu=gpu,mode="deep" if gpu.startswith("distributed") or h.get("X-Mode","deep")=="deep" else "balanced",
                playback=h.get("X-Playback")!="no",fallback=h.get("X-Fallback")!="no",workers=workers,min_recovery=min_recovery,score_batch=score_batch,replay_concurrency=replay_concurrency)

def scan_input(directory):
    global SCANNING
    try:
        directory.mkdir(parents=True,exist_ok=True)
        with LOCK:known={j.get("input_key") for j in JOBS.values()}
        for src in sorted(directory.iterdir(), key=lambda x:x.name.casefold()):
            if src.suffix.lower() not in (".mp4",".m4v",".mov"):continue
            try:
                st=src.stat()
                key=f"{src.name.casefold()}|{st.st_size}|{st.st_mtime_ns}"
                if key in known:continue
                import_file(src,{},key)
            except (OSError,ValueError) as exc:
                with LOCK:SCAN_ERRORS.append(dict(name=src.name,status="failed",message=str(exc)))
                console(f"Import failed | {src.name} | {exc}")
    except OSError as exc:
        SCAN_ERRORS.append(dict(name="input",status="failed",message=str(exc)))
        console(str(exc))
    finally:
        with LOCK:
            SCANNING=False
            console("Input scan complete")
            queue_summary()

def summaries():
    global SUMMARY
    import hashlib
    index=DATA/"last-report.json"
    try:previous=json.loads(index.read_text(encoding="utf8"))
    except (OSError,ValueError):previous={}
    while True:
        time.sleep(1)
        with LOCK:
            if SCANNING or CLEARING or any(j["status"] not in TERMINAL for j in JOBS.values()):
                SUMMARY={}
                continue
            rows=sorted((public(j) for j in JOBS.values()),key=lambda j:j["id"])+SCAN_ERRORS
            if not rows:
                SUMMARY={}
                continue
            signature=hashlib.sha256(json.dumps([(j.get("id"),j.get("updated"),j["status"],j["name"],j.get("message")) for j in rows]).encode()).hexdigest()
            if previous.get("signature")==signature and (not previous.get("folder") or (REPORTS/previous["folder"]/"Recovery.html").is_file()):
                SUMMARY=previous
                continue
            SUMMARY={"message":"Generating queue reports…"}
        folder=REPORTS/(time.strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:6])
        try:
            warning=reports.generate(folder,rows,timefmt())
            previous=dict(signature=signature,folder=folder.name,message=warning or "Queue reports ready",pdf=not warning)
            index.write_text(json.dumps(previous),encoding="utf8")
            console(f"Reports | {folder} {warning}")
        except Exception as exc:
            previous=dict(signature=signature,message="Report error: "+str(exc))
            console(previous["message"])
        with LOCK:
            if not SCANNING and JOBS and all(j["status"] in TERMINAL for j in JOBS.values()):SUMMARY=previous

def alternative(j):
    if not j.get("fallback",True):return None
    choices=["distributed","auto","cpu"] if j["mode"]=="deep" else ["auto","cpu"]
    for candidate in choices:
        if candidate=="distributed" and (j["gpu"].startswith("distributed") or hardware["intel"] is False and hardware["cuda"] is False):continue
        if candidate=="auto" and (j["gpu"]=="hybrid" or hardware["cuda"] is False and hardware["nvenc"] is False):continue
        if candidate not in j["attempts"]:return candidate

def worker():
    while True:
        REPAIR_SLOT.acquire()
        owns_slot=True
        jid=TASKS.get()
        try:
            with LOCK:
                j=JOBS.get(jid)
                if not j or j["status"]!="queued":continue
                backend=j.get("current_backend") or route(j)
                if not j.get("current_backend"):
                    j.setdefault("attempts",[]).append(backend)
                j["current_backend"]=backend
                update(j,status="running",stage="Inspecting",progress=1,encoder=None,
                       message="Starting repair · "+backend+checkpoint_hint(j),started=timefmt())
            out=jobdir(j)/"output";out.mkdir(exist_ok=True)
            cmd=[sys.executable,"-u",str(ROOT/"engine.py"),str(jobdir(j)/"input"/j["name"]),str(out),"--mode",j["mode"],"--workers",str(j.get("workers",WORKERS))]
            if not j["playback"]:cmd.append("--no-playback")
            p=popen_engine(cmd,backend,j["gpu"]=="distributed-accurate",j.get("min_recovery",95),j.get("full_check",False),j.get("score_batch",4),j.get("replay_concurrency",2),bool(j.get("restarts",0)))
            with LOCK:
                j["process"]=p
                if j.get("cancel_requested") or j.get("pause_requested"):stop_process(p)
            report=None;error=None
            for line in p.stdout:
                line=line.strip()
                if not line:continue
                try:
                    e=json.loads(line)
                    if not isinstance(e,dict):raise ValueError()
                    msg=e.get("message","");log(j,msg)
                    if e.get("encoder"):
                        update(j,encoder=e["encoder"])
                        if owns_slot and backend.startswith("hybrid-") and e["encoder"] in ("h264_qsv","h264_nvenc"):
                            owns_slot=False
                            REPAIR_SLOT.release()
                    if e.get("stage")=="Failed":error=msg
                    if e.get("report"):report=e["report"]
                    update(j,stage=e.get("stage",j["stage"]),progress=max(j["progress"],e.get("progress",0)),message=msg,frame=e.get("frame"),total=e.get("total"))
                except (ValueError,TypeError):log(j,line)
            rc=p.wait()
            success=rc==0 and report and report.get("ffmpeg_decode_passed")
            if success and not (j.get("cancel_requested") or j.get("pause_requested")):
                try:
                    j["exports"]=preserve_outputs(j,report)
                    j["dates_saved"]=bool(j.get("dates"))
                except OSError as e:
                    j["export_error"]=str(e)
                    log(j,"Date or export error: "+str(e))
            with LOCK:
                j.pop("process",None)
                if j.pop("pause_requested",False):
                    update(j,status="paused",stage="Paused",message="Continue to replay saved frame decisions.")
                elif j.get("cancel_requested"):
                    update(j,status="cancelled",stage="Cancelled",message="Repair cancelled. Original upload is retained.")
                elif rc in (71,-6,-9,-11,3221226505,3221225477) and j.get("restarts",0)<2:
                    old=(j.get("workers",WORKERS),j.get("score_batch",4),j.get("replay_concurrency",2))
                    workers=max(1,(old[0]+1)//2)
                    score_batch=max(1,old[1]//2)
                    replay_concurrency=max(1,old[2]-1)
                    update(j,status="queued",stage="Restarting with lower memory use",restarts=j.get("restarts",0)+1,
                           workers=workers,score_batch=score_batch,replay_concurrency=replay_concurrency,
                           message=f"Native memory allocation failed; resuming saved decisions with {workers} threads, batch {score_batch}, and {replay_concurrency} replay(s)")
                    TASKS.put(jid)
                elif success and not report.get("recovery_acceptable",True) and not j.get("full_check"):
                    j["full_check"]=True
                    update(j,status="queued",stage="Full accuracy retry",progress=0,
                           message=f"Recovery {report.get('recovery_percent','?')}% is below {j.get('min_recovery',95)}%; running full affected-frame check")
                    TASKS.put(jid)
                elif success:
                    update(j,status=report.get("status","review"),stage="Complete",progress=100,report=report,outputs=discover_outputs(j),message="Recovery candidate verified by decoder" if report.get("status")=="verified" else "Candidate needs review; see report")
                else:
                    reason=error or ("Decode validation failed" if report else f"Engine exited ({rc})")
                    next_gpu=alternative(j)
                    if next_gpu:
                        if out.exists():out.rename(jobdir(j)/("previous_attempt_"+uuid.uuid4().hex[:8]))
                        msg=f"{backend} failed: {reason} | Trying {next_gpu}"
                        console(msg);log(j,msg)
                        j["attempts"].append(next_gpu)
                        update(j,current_backend=next_gpu,status="queued",stage="Retrying",progress=0,message=msg,restarts=0)
                        TASKS.put(jid)
                    else:
                        update(j,status="failed",stage="Failed",message=reason,report=report,outputs=discover_outputs(j) if report else [])
        except Exception as e:
            if j:log(j,str(e));update(j,status="failed",stage="Failed",message=str(e))
        finally:
            with SETTLED:SETTLED.notify_all()
            if owns_slot:REPAIR_SLOT.release()
            TASKS.task_done()

class Handler(BaseHTTPRequestHandler):
    server_version="FTPRepairStudio/1.0"
    def log_message(self,fmt,*args):pass
    def send_json(self,data,status=200):
        raw=json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status);self.send_header("Content-Type","application/json; charset=utf-8");self.send_header("Content-Length",str(len(raw)));self.send_header("Cache-Control","no-store");self.end_headers()
        try:self.wfile.write(raw)
        except (BrokenPipeError,ConnectionResetError):pass
    def allowed(self):
        # Restrict to loopback Host, and require a secret for state changes.
        host=self.headers.get("Host","").split(":")[0].lower()
        return host in ("localhost","127.0.0.1")
    def auth(self):
        if not self.allowed() or self.headers.get("X-Repair-Token")!=TOKEN:
            self.send_json({"error":"Local request authorization failed."},403);return False
        return True
    def send_file(self,p,content_type=None,download_name=None):
        if not p.is_file():self.send_json({"error":"File not found."},404);return
        self.send_response(200);self.send_header("Content-Type",content_type or mimetypes.guess_type(p.name)[0] or "application/octet-stream");self.send_header("Content-Length",str(p.stat().st_size))
        if download_name:self.send_header("Content-Disposition","attachment; filename*=UTF-8''"+urllib.parse.quote(download_name))
        self.send_header("Cache-Control","no-store");self.send_header("X-Content-Type-Options","nosniff");self.end_headers()
        try:
            with p.open("rb") as f:shutil.copyfileobj(f,self.wfile,1024*1024)
        except (BrokenPipeError,ConnectionResetError):pass
    def do_GET(self):
        if not self.allowed():self.send_json({"error":"Localhost only."},403);return
        url=urllib.parse.urlsplit(self.path);path=url.path
        if path=="/":
            html=(STATIC/"index.html").read_text(encoding="utf-8").replace("__TOKEN__",TOKEN).replace("__SESSION__",SESSION).encode()
            self.send_response(200);self.send_header("Content-Type","text/html; charset=utf-8");self.send_header("Content-Length",str(len(html)));self.send_header("Cache-Control","no-store");self.send_header("Content-Security-Policy","default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'");self.end_headers();self.wfile.write(html);return
        if path in ("/style.css","/app.js"):return self.send_file(STATIC/path[1:])
        m=re.fullmatch(r"/reports/([0-9]{8}-[0-9]{6}-[a-f0-9]{6})/Recovery[.](html|xlsx|pdf)",path)
        if m:return self.send_file(REPORTS/m[1]/("Recovery."+m[2]))
        if path=="/api/jobs":
            with LOCK:rows=[public(j) for j in JOBS.values()]
            return self.send_json({"jobs":rows,"settings":SETTINGS,"summary":SUMMARY,"timing":queue_timing(),"scanning":SCANNING,"scan_errors":SCAN_ERRORS,"max_bytes":MAX_BYTES,"workers":WORKERS,"hardware":hardware,"session":SESSION})
        if path=="/api/batch.zip":
            q=urllib.parse.parse_qs(url.query);wanted=q.get("id",[])
            with LOCK:
                rows=[j for j in JOBS.values() if j["status"] in ("verified","review") and (not wanted or j["id"] in wanted)]
                files=[]
                for j in rows:
                    for d in j.get("outputs",[]):
                        files.append((jobdir(j)/"output"/d["kind"],j["id"],d["name"]))
            if not files:return self.send_json({"error":"No completed output files."},404)
            fd,tmp=tempfile.mkstemp(suffix=".zip",dir=DATA);os.close(fd)
            try:
                names=set()
                with zipfile.ZipFile(tmp,"w",compression=zipfile.ZIP_STORED,allowZip64=True) as z:
                    for p,jid,name in files:
                        arc=name if name not in names else jid[:8]+"_"+name;names.add(arc);archive_file(z,p,arc)
                self.send_file(Path(tmp),"application/zip","FTP_repaired_files.zip")
            finally:Path(tmp).unlink(missing_ok=True)
            return
        m=re.fullmatch(r"/api/jobs/([a-f0-9]{32})/download/(recovered\.mp4|playback\.mp4|report\.json)",path)
        if m:
            jid,kind=m.groups()
            with LOCK:
                j=JOBS.get(jid);d=next((d for d in j.get("outputs",[]) if d["kind"]==kind),None) if j else None
            if not d:return self.send_json({"error":"Output is not available."},404)
            return self.send_file(jobdir(j)/"output"/kind,download_name=d["name"])
        self.send_json({"error":"Not found."},404)
    def do_POST(self):
        if not self.auth():return
        path=urllib.parse.urlsplit(self.path).path
        if path=="/api/settings":
            global SETTINGS
            try:
                new=preferences(self.headers)
                with LOCK:
                    tmp=DATA/"settings.tmp"
                    tmp.write_text(json.dumps(new),encoding="utf8")
                    tmp.replace(DATA/"settings.json")
                    SETTINGS=new
                    for j in JOBS.values():
                        if j["status"] in ("queued","paused") and not j.get("current_backend"):
                            update(j,**new)
            except (ValueError,OSError) as exc:return self.send_json({"error":str(exc)},400)
            return self.send_json({"ok":True})
        if path=="/api/jobs/clear":
            if SCANNING:return self.send_json({"error":"Wait for the input scan to finish."},409)
            try:
                size=int(self.headers.get("Content-Length","0"))
                if not 0<size<=4*1024*1024:raise ValueError()
                ids=json.loads(self.rfile.read(size))
                if (not isinstance(ids,list) or any(not isinstance(k,str) or
                    not re.fullmatch(r"[a-f0-9]{32}",k) for k in ids)
                    or len(set(ids))!=len(ids)):raise ValueError()
            except ValueError:return self.send_json({"error":"Expected a list of queue IDs."},400)
            result,status=clear_jobs(ids)
            return self.send_json(result,status)
        if path=="/api/pick" and os.name=="nt":
            try:paths=pick_files()
            except (OSError,ValueError,subprocess.SubprocessError) as exc:
                return self.send_json({"error":str(exc)},500)
            errors=[]
            for src in paths:
                try:import_file(src,self.headers)
                except (OSError,ValueError) as exc:errors.append(f"{src.name} — {exc}")
            return self.send_json({"errors":errors})
        if path=="/api/exports" and os.name=="nt":
            directory=DATA/"Exports"
            directory.mkdir(exist_ok=True)
            os.startfile(str(directory))
            return self.send_json({"ok":True})
        if path=="/api/upload":
            try:length=int(self.headers.get("Content-Length","0"))
            except ValueError:length=0
            if length<=0 or length>MAX_BYTES:return self.send_json({"error":f"File must be between 1 byte and {MAX_BYTES//(1024**2)} MB."},413)
            name=safe_name(urllib.parse.unquote(self.headers.get("X-Filename","video.mp4")))
            if not name.lower().endswith((".mp4",".mov",".m4v")):return self.send_json({"error":"Select an MP4, MOV or M4V file."},415)
            mode=self.headers.get("X-Mode","balanced")
            if mode not in ("balanced","deep"):return self.send_json({"error":"Invalid repair mode."},400)
            jid=uuid.uuid4().hex;folder=DATA/jid;(folder/"input").mkdir(parents=True);p=folder/"input"/name
            try:
                with p.open("wb") as f:
                    remaining=length
                    while remaining:
                        b=self.rfile.read(min(1024*1024,remaining))
                        if not b:raise OSError("Upload ended early.")
                        f.write(b);remaining-=len(b)
            except Exception as e:
                shutil.rmtree(folder,ignore_errors=True);return self.send_json({"error":str(e)},400)
            modified=self.headers.get("X-Modified","")
            dates={"modified":EPOCH+int(modified)*10000} if re.fullmatch(r"[0-9]{1,14}",modified) else {}
            return self.send_json({"job":enqueue(self.headers,jid,folder,name,length,mode,dates)},201)
        m=re.fullmatch(r"/api/jobs/([a-f0-9]{32})/(cancel|retry|remove|pause|continue)",path)
        if m:
            jid,action=m.groups()
            with LOCK:
                j=JOBS.get(jid)
                if not j:return self.send_json({"error":"Job not found."},404)
                if jid in CLEARING:return self.send_json({"error":"Queue cleanup in progress."},409)
                if action=="pause" and j["status"] in ("queued","running"):
                    if j["status"]=="queued":update(j,status="paused",stage="Paused",message="Ready to continue")
                    else:
                        update(j,pause_requested=True,message="Pausing…")
                        if j.get("process"):stop_process(j["process"])
                elif action=="continue" and j["status"]=="paused":
                    j.pop("pause_requested",None)
                    update(j,status="queued",stage="Queued",progress=0,message="Waiting to continue")
                    TASKS.put(jid)
                elif action=="cancel":
                    j.pop("pause_requested",None)
                    if j["status"]=="queued":update(j,status="cancelled",stage="Cancelled",message="Cancelled before repair.")
                    elif j["status"]=="running":
                        j["cancel_requested"]=True
                        if j.get("process"):
                            try:stop_process(j["process"])
                            except ProcessLookupError:pass
                        update(j,message="Cancelling…")
                elif action=="retry":
                    if j["status"] not in TERMINAL:return self.send_json({"error":"Cannot retry an active job."},409)
                    j.pop("cancel_requested",None);j.pop("report",None)
                    j.update(SETTINGS)
                    for key in ("current_backend","attempts","export_error","dates_saved","exports","restarts"):j.pop(key,None)
                    old=jobdir(j)/"output"
                    if old.exists():old.rename(jobdir(j)/("previous_attempt_"+uuid.uuid4().hex[:8]))
                    update(j,status="queued",stage="Queued",progress=0,mode="deep",message="Queued for deep repair",log=[],outputs=[])
                    TASKS.put(jid)
                elif action=="remove":
                    if j["status"] not in TERMINAL|{"paused"}:return self.send_json({"error":"Cancel the active job first."},409)
                    # Delete only this application's stored upload/candidates, never the user's source.
                    try:delete_job_files(j)
                    except OSError as e:return self.send_json({"error":str(e)},409)
                    return self.send_json({"ok":True})
                return self.send_json({"job":public(j)})
        self.send_json({"error":"Not found."},404)

def load_history():
    for f in DATA.glob("*/job.json"):
        try:
            j=json.loads(f.read_text(encoding="utf-8"));j["path"]=str(f.parent);j.pop("cancel_requested",None)
            if not re.fullmatch(r"[a-f0-9]{32}",j["id"]) or f.parent!=DATA/j["id"] or f.parent.resolve()!=f.parent:continue
            if j["status"] in ("running","queued"):
                if j.get("input_key") and not j.get("pause_requested"):
                    j.update(status="queued",stage="Queued")
                    TASKS.put(j["id"])
                else:j.update(status="paused",stage="Interrupted",message="Continue to replay saved frame decisions.")
            # Refresh download names for previously completed jobs too.
            # Internal output paths and original uploaded files remain unchanged.
            if j["status"] in ("verified","review"):
                r=j.get("report") or {}
                minimum=float(r.get("minimum_recovery_percent",j.get("min_recovery",95)))
                if r.get("ffmpeg_decode_passed") and r.get("recovery_percent",0)>=minimum:
                    j["status"]="verified"
                j["outputs"]=discover_outputs(j)
            JOBS[j["id"]]=j
        except Exception:pass

hardware={"native":os.name=="nt","accuracy_default":os.getenv("FTP_ACCURACY_DEFAULT")=="1","accuracy":True,"intel":None,"qsv":None,"cuda":None,"nvenc":None,"name":"Checking hardware…"}
def probe_gpu():
    def test(cmd):
        try:return subprocess.run(cmd,capture_output=True,timeout=20,text=True,errors="replace",check=True).stdout.strip()
        except (OSError,subprocess.SubprocessError):return None
    hardware["intel"]=test([sys.executable,str(ROOT/"dual_score.py")]) is not None
    hardware["qsv"]=test(["ffmpeg","-v","error","-f","lavfi","-i","color=s=320x240","-frames:v","3","-pix_fmt","nv12","-c:v","h264_qsv","-global_quality","16","-f","null","-"]) is not None
    hardware["name"]=test(["nvidia-smi","--query-gpu=name","--format=csv,noheader","-i","0"]) or "Local processor"
    hardware["cuda"]=test([sys.executable,str(ROOT/"cuda_score.py")]) is not None
    hardware["nvenc"]=test(["ffmpeg","-v","error","-f","lavfi","-i","color=s=320x240","-frames:v","3","-vf","hwupload_cuda","-c:v","h264_nvenc","-f","null","-"]) is not None

def main():
    global DATA,MAX_BYTES,WORKERS,SCANNING,SETTINGS,REPORTS
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--port",type=int,default=8765);p.add_argument("--data",default=str(ROOT.parent/"Queue"));p.add_argument("--max-mb",type=int,default=1024);p.add_argument("--workers",type=int,default=WORKERS)
    p.add_argument("--open-browser",dest="open_browser",action="store_true",help="Open the local UI automatically (opt-in)")
    p.add_argument("--no-open",dest="open_browser",action="store_false",help=argparse.SUPPRESS);p.set_defaults(open_browser=False)
    p.add_argument("--input",type=Path);a=p.parse_args()
    DATA=Path(a.data).resolve();DATA.mkdir(parents=True,exist_ok=True);MAX_BYTES=max(1,a.max_mb)*1024*1024;WORKERS=max(1,min(12,a.workers))
    server=ThreadingHTTPServer(("127.0.0.1",a.port),Handler);url=f"http://127.0.0.1:{a.port}"
    REPORTS=DATA.parent/"Reports"
    SETTINGS=preferences({})
    try:
        saved=json.loads((DATA/"settings.json").read_text(encoding="utf8"))
        SETTINGS=preferences({"X-GPU":saved["gpu"],"X-Mode":saved["mode"],"X-Workers":saved["workers"],
            "X-Score-Batch":saved.get("score_batch",4),"X-Replay-Concurrency":saved.get("replay_concurrency",2),
            "X-Playback":"yes" if saved["playback"] else "no","X-Fallback":"yes" if saved["fallback"] else "no"})
    except (OSError,ValueError,KeyError,TypeError):pass
    threading.Thread(target=probe_gpu,daemon=True).start()
    load_history()
    if JOBS:queue_summary()
    if a.input:
        SCANNING=True
        threading.Thread(target=scan_input,args=(a.input,),daemon=True).start()
    threading.Thread(target=summaries,daemon=True).start()
    for _ in range(2):threading.Thread(target=worker,daemon=True).start()

    print(f"FTP Repair Studio · {url}\nFiles are stored locally in {DATA}\nPress Ctrl+C to stop.",flush=True)
    if a.open_browser:
        try:webbrowser.open(url)
        except Exception:pass
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:
        with LOCK:
            for j in JOBS.values():
                if j.get("process"):
                    try:stop_process(j["process"])
                    except ProcessLookupError:pass
        server.server_close()
if __name__=="__main__":main()
