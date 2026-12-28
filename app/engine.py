#!/usr/bin/env python3
"""Repair MP4s expanded by FTP ASCII's LF -> CRLF conversion.

The original byte stream is ambiguous. Candidate CR positions are selected using
MP4 sample sizes, HEVC decoding with real reference frames, and AAC validation.
No claim of exact original identity is made without an original checksum.
"""
from __future__ import annotations
import argparse, ctypes as C, ctypes.util, hashlib, itertools, json, math, os
from pathlib import Path
import re, shutil, struct, subprocess, sys, sysconfig, time, traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from heapq import nsmallest
from dataclasses import dataclass
import numpy as np
import threading
try:replay_limit=max(1,min(4,int(os.environ.get("REPAIR_REPLAY_CONCURRENCY","4"))))
except ValueError:replay_limit=4
replay_slots=threading.BoundedSemaphore(replay_limit)
active_decodes={}
def watch_decoder():
    while True:
        time.sleep(3)
        for start,idx in list(active_decodes.values()):
            if time.monotonic()-start>90:
                emit("Failed",0,f"Decoder stalled on frame {idx+1}. Saved frames are retained.")
                os._exit(71)


class RepairError(Exception): pass
def emit(stage, progress, message, **extra):
    print(json.dumps(dict(stage=stage, progress=round(float(progress),2), message=message, **extra)), flush=True)
def u32(b,p): return struct.unpack_from(">I",b,p)[0]
def u64(b,p): return struct.unpack_from(">Q",b,p)[0]
def sha(p):
    h=hashlib.sha256()
    with open(p,"rb") as f:
        for c in iter(lambda:f.read(1024*1024),b""): h.update(c)
    return h.hexdigest()
def forward(b): return re.sub(rb"(?<!\r)\n",b"\r\n",b)
def reverse(b): return b.replace(b"\r\n",b"\n")
def insert(data,keys):
    # Public helper accepts arbitrary key order.
    return insert_sorted(data, sorted(keys))

def insert_sorted(data,keys):
    """Insert CR bytes for an already sorted candidate tuple.

    Candidate scans call this millions of times.  Avoiding a second sort and
    repeated bytearray growth materially reduces CPU time without changing the
    reconstructed bytes.
    """
    if not keys:return data
    out=bytearray(len(data)+len(keys));src=0;dst=0
    for i in keys:
        n=i-src
        out[dst:dst+n]=data[src:i];dst+=n;out[dst]=13;dst+=1;src=i
    out[dst:]=data[src:]
    return bytes(out)
def candidate_positions(data):
    positions=[m.start() for m in re.finditer(b"\n",data)]
    required=tuple(i for i in positions if i and data[i-1]==13)
    return positions,required
def combos(data,missing,limit=None):
    positions,required=candidate_positions(data); optional=[i for i in positions if i not in required]
    k=missing-len(required)
    if k<0 or k>len(optional):return
    it=itertools.combinations(optional,k)
    if limit is not None:it=itertools.islice(it,limit)
    for g in it:yield tuple(sorted(required+g))

@dataclass
class Box:
    tag:bytes; start:int; body:int; end:int

def boxes(b,start=0,end=None,allow_truncated_mdat=False):
    if end is None:end=len(b)
    p=start
    while p<end:
        if p+8>end:raise RepairError("Incomplete MP4 box header.")
        size=u32(b,p);tag=b[p+4:p+8];head=8
        if size==1:
            if p+16>end:raise RepairError("Incomplete MP4 extended box header.")
            size=u64(b,p+8);head=16
        elif size==0:size=end-p
        if size<head:raise RepairError("Invalid MP4 box size.")
        z=p+size
        if z>end and not (allow_truncated_mdat and tag==b"mdat"):
            raise RepairError("MP4 box extends beyond the file; metadata may also be damaged.")
        yield Box(tag,p,p+head,z)
        p=z

def child(b,node,tag):
    for x in boxes(b,node.body,node.end):
        if x.tag==tag:return x
    raise RepairError("Missing MP4 metadata: "+tag.decode(errors="replace"))

def layout(b):
    top=list(boxes(b,allow_truncated_mdat=True))
    moovs=[x for x in top if x.tag==b"moov"];mdats=[x for x in top if x.tag==b"mdat"]
    if len(moovs)!=1 or len(mdats)!=1 or moovs[0].start>mdats[0].start or top[-1].tag!=b"mdat":
        raise RepairError("Byte reconstruction needs an intact moov before a single final mdat box (fast-start MP4).")
    return moovs[0],mdats[0]

@dataclass
class Sample:
    pos:int; size:int; kind:str; index:int
@dataclass
class Track:
    kind:str; codec:bytes; samples:list; params:list; nlen:int=4

def tracks_from(b,moov):
    tracks=[]
    for tr in boxes(b,moov.body,moov.end):
        if tr.tag!=b"trak":continue
        md=child(b,tr,b"mdia");hd=child(b,md,b"hdlr")
        kind=b[hd.body+8:hd.body+12]
        if kind not in (b"vide",b"soun"):raise RepairError("Extra track type is not supported by exact byte reconstruction.")
        kind="video" if kind==b"vide" else "audio"
        st=child(b,child(b,md,b"minf"),b"stbl")
        sd=child(b,st,b"stsd")
        if u32(b,sd.body+4)!=1:raise RepairError("Multiple sample descriptions are unsupported.")
        entry=next(boxes(b,sd.body+8,sd.end));codec=entry.tag
        params=[];nlen=4
        if kind=="video" and codec in (b"hvc1",b"hev1"):
            hv=next((x for x in boxes(b,entry.body+78,entry.end) if x.tag==b"hvcC"),None)
            if not hv:raise RepairError("Missing HEVC configuration.")
            cfg=b[hv.body:hv.end];nlen=(cfg[21]&3)+1
            p=23
            for _ in range(cfg[22]):
                count=int.from_bytes(cfg[p+1:p+3],"big");p+=3
                for j in range(count):
                    size=int.from_bytes(cfg[p:p+2],"big");p+=2;params.append(cfg[p:p+size]);p+=size
        sz=child(b,st,b"stsz");ss=u32(b,sz.body+4);count=u32(b,sz.body+8)
        if not 0<count<=2_000_000:raise RepairError("Invalid or oversized MP4 sample table.")
        sizes=[ss]*count if ss else [u32(b,sz.body+12+4*i) for i in range(count)]
        off=next((x for x in boxes(b,st.body,st.end) if x.tag in (b"stco",b"co64")),None)
        if not off:raise RepairError("Missing MP4 chunk offsets.")
        cn=u32(b,off.body+4);step=4 if off.tag==b"stco" else 8;read=u32 if step==4 else u64
        offsets=[read(b,off.body+8+step*i) for i in range(cn)]
        sc=child(b,st,b"stsc");entries=[struct.unpack_from(">III",b,sc.body+8+12*i) for i in range(u32(b,sc.body+4))]
        if not entries or entries[0][0]!=1:raise RepairError("Invalid chunk table.")
        if any(per_chunk<1 or description!=1 or first>cn for first,per_chunk,description in entries):
            raise RepairError("Invalid MP4 samples per chunk or description index.")
        if any(left[0]>=right[0] for left,right in zip(entries,entries[1:])):
            raise RepairError("MP4 chunk runs must increase.")
        samples=[];idx=0;j=0
        for n,offset in enumerate(offsets,1):
            while j+1<len(entries) and n>=entries[j+1][0]:j+=1
            for _ in range(entries[j][1]):
                if idx>=len(sizes):raise RepairError("Inconsistent chunk table.")
                size=sizes[idx];samples.append(Sample(offset,size,kind,idx));offset+=size;idx+=1
        if idx!=count:raise RepairError("Incomplete chunk table.")
        tracks.append(Track(kind,codec,samples,params,nlen))
    return tracks

def probe(path):
    r=subprocess.run(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(path)],capture_output=True,text=True)
    if r.returncode:raise RepairError("ffprobe could not read MP4 metadata: "+r.stderr[-500:])
    return json.loads(r.stdout)
def verify_sample_index(path,samples):
    """Cross-check rebuilt MP4 offsets and sizes with an independent demuxer."""
    cmd=["ffprobe","-v","error","-ignore_editlist","1","-show_entries",
         "packet=pos,size","-of","compact=p=0:nk=0",str(path)]
    with subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True) as proc:
        # Consume all output even on a mismatch so the child never blocks.
        # The demuxer interleaves by timestamp, the file is ordered by offset.
        remaining={s.pos:s.size for s in samples}
        matches=len(remaining)==len(samples)
        for line in proc.stdout:
            fields=dict(part.split("=",1) for part in line.strip().split("|") if "=" in part)
            if "pos" not in fields:
                continue
            try:
                offset=int(fields["pos"])
                if remaining.pop(offset,None)!=int(fields["size"]):
                    matches=False
            except (KeyError,ValueError):
                matches=False
    return proc.returncode==0 and matches and not remaining

def validate(path,counts=None):
    r=subprocess.run(["ffmpeg","-nostdin","-v","error","-xerror","-progress","pipe:1","-i",str(path),"-map","0:v:0","-map","0:a?","-fps_mode","passthrough","-f","null","-"],capture_output=True,text=True)
    if counts is not None:
        values=re.findall(r"^frame=\s*(\d+)",r.stdout,re.M)
        counts["decoded_frames"]=int(values[-1]) if values else 0
    return r.returncode==0,r.stderr[-2500:]
def shape_summary(inf):
    v=next((s for s in inf["streams"] if s["codec_type"]=="video"),{})
    a=next((s for s in inf["streams"] if s["codec_type"]=="audio"),{})
    return dict(codec=v.get("codec_name"),width=v.get("width"),height=v.get("height"),fps=v.get("avg_frame_rate"),frames=v.get("nb_frames"),duration=v.get("duration"),audio=a.get("codec_name"))

_DLL_HANDLES=[]
def load_library(name):
    """Load versioned native DLLs from a trusted configured runtime directory.
    MSYS2 UCRT64 provides ordinary Win64 libraries, not Linux binaries."""
    if os.name=="nt":
        base=Path(os.environ.get("FTP_REPAIR_DLL_DIR",str(Path(sys.executable).parent))).resolve()
        if hasattr(os,"add_dll_directory"):
            _DLL_HANDLES.append(os.add_dll_directory(str(base)))
        patterns={"de265":["libde265-*.dll","libde265.dll","de265.dll"],
                  "avcodec":["avcodec-*.dll","libavcodec-*.dll","avcodec.dll"],
                  "avutil":["avutil-*.dll","libavutil-*.dll","avutil.dll"]}
        for pat in patterns.get(name,[name+".dll"]):
            matches=sorted(base.glob(pat),key=lambda p:tuple(int(x) for x in re.findall(r"\d+",p.stem)),reverse=True)
            for path in matches:
                try:return C.CDLL(str(path))
                except OSError:continue
        raise RepairError(f"Could not load native {name} DLL from {base}. Run START.cmd.")
    candidates=[]
    found=ctypes.util.find_library(name)
    if found:candidates.append(found)
    # Some minimal Linux images (including managed notebooks) install the
    # runtime .so but do not refresh/ship ldconfig metadata. Check the normal
    # multiarch paths and an explicit override before declaring it missing.
    dirs=[]
    override=os.environ.get("FTP_REPAIR_LIB_DIR")
    if override:dirs.extend(Path(p) for p in override.split(os.pathsep) if p)
    dirs.extend(Path(p) for p in os.environ.get("LD_LIBRARY_PATH","").split(os.pathsep) if p)
    multiarch=sysconfig.get_config_var("MULTIARCH")
    for root in (Path("/lib"),Path("/usr/lib"),Path("/lib64"),Path("/usr/lib64"),Path("/usr/local/lib")):
        if root.is_dir():
            dirs.append(root)
            if multiarch:
                dirs.append(root/multiarch)
            dirs.extend(p for p in root.glob("*linux-gnu") if p.is_dir())
    seen=set()
    for directory in dirs:
        try:matches=sorted(directory.glob(f"lib{name}.so*"),reverse=True)
        except OSError:continue
        for path in matches:
            if str(path) not in seen:
                seen.add(str(path));candidates.append(str(path))
    last_error=None
    for candidate in candidates:
        try:return C.CDLL(candidate)
        except OSError as exc:last_error=exc
    detail=f" ({last_error})" if last_error else ""
    raise RepairError(f"Native {name} library is missing or not loadable{detail}. Install libde265-0, run ldconfig, or set FTP_REPAIR_LIB_DIR.")

class HEVC:
    def __init__(self,params=None):
        self.lib=load_library("de265");self.params=params or [];self.history=[];P=C.c_void_p;I=C.c_int
        def bind(n,r,args):
            f=getattr(self.lib,n);f.restype=r;f.argtypes=args;return f
        self.new=bind("de265_new_decoder",P,[])
        self.free=bind("de265_free_decoder",I,[P])
        self.reset=bind("de265_reset",None,[P]) if hasattr(self.lib,"de265_reset") else None
        self.local=threading.local()
        self.contexts=[]
        self.metrics={"scan_seconds":0., "replay_seconds":0., "standalone_candidates":0,
                      "replay_candidates":0, "decoder_resets":0, "full_replay_retries":0,
                      "header_rejections":0, "shared_noise_scores":0}
        self.pool=None
        self.push=bind("de265_push_NAL",I,[P,P,I,C.c_int64,P])
        self.decode=bind("de265_decode",I,[P,C.POINTER(I)])
        self.warn=bind("de265_get_warning",I,[P]);self.end=bind("de265_push_end_of_frame",None,[P])
        self.pic=bind("de265_get_next_picture",P,[P])
        self.plane=bind("de265_get_image_plane",P,[P,I,C.POINTER(I)])
        self.width=bind("de265_get_image_width",I,[P,I]);self.height=bind("de265_get_image_height",I,[P,I])
    def context(self,params):
        c=self.new()
        if not c:
            raise MemoryError("HEVC decoder allocation failed")
        for n in params:self.push(c,n,len(n),0,None)
        return c
    def independent_context(self):
        # A reset discards all reference pictures. Only standalone hypotheses
        # are independent. Never reset the main decoder or a live replay.
        c=getattr(self.local,"decoder",None)
        if c is None:
            c=self.context(self.params)
            self.local.decoder=c
            self.contexts.append(c)
        else:
            self.reset(c)
            for n in self.params:
                self.push(c,n,len(n),0,None)
        return c

    def close_workers(self):
        if self.pool is not None:
            self.pool.shutdown(wait=True)
            self.pool=None
        for c in self.contexts:
            self.free(c)
        self.contexts.clear()
        self.local=threading.local()

    def frame(self,c,nal,idx,extract=True):
        if not nal:return None,[1]
        self.push(c,nal,len(nal),idx,None);self.end(c)
        m=C.c_int(1);err=[]
        for _ in range(40):
            r=self.decode(c,C.byref(m))
            if r not in (0,13):err.append(r)
            if not m.value:break
        while (w:=self.warn(c)):err.append(w)
        pic=self.pic(c)
        if not pic:return None,err+[1]
        if not extract:return True,err
        planes=[]
        for i in range(3):
            s=C.c_int();ptr=self.plane(pic,i,C.byref(s));h=self.height(pic,i);w=self.width(pic,i)
            if not ptr or not h or not w:return None,err+[1]
            a=np.ctypeslib.as_array((C.c_uint8*(s.value*h)).from_address(ptr)).reshape(h,s.value)[:,:w]
            # Similar resolution-independent sampling to the successful manual workflow.
            step=max(2,round(h/(240 if i==0 else 120)))
            planes.append(a[::step,::step].copy())
        return planes,err

class AAC:
    def __init__(self,stream):
        rates=[96000,88200,64000,48000,44100,32000,24000,22050,16000,12000,11025,8000,7350]
        rate=int(stream.get("sample_rate",0));ch=int(stream.get("channels",0))
        if rate not in rates or not 1<=ch<=7 or stream.get("profile") not in ("LC",None):
            raise RepairError("Audio byte repair supports AAC-LC with standard sample rates.")
        self.rate=rates.index(rate);self.ch=ch;self.L=load_library("avcodec");self.U=load_library("avutil");P=C.c_void_p;I=C.c_int
        def bind(l,n,r,args):
            f=getattr(l,n);f.restype=r;f.argtypes=args;return f
        self.find=bind(self.L,"avcodec_find_decoder_by_name",P,[C.c_char_p]);self.alloc=bind(self.L,"avcodec_alloc_context3",P,[P])
        self.open=bind(self.L,"avcodec_open2",I,[P,P,P]);self.send=bind(self.L,"avcodec_send_packet",I,[P,P]);self.recv=bind(self.L,"avcodec_receive_frame",I,[P,P])
        self.pa=bind(self.L,"av_packet_alloc",P,[]);self.pu=bind(self.L,"av_packet_unref",None,[P]);self.pf=bind(self.L,"av_packet_from_data",I,[P,P,I])
        self.fa=bind(self.U,"av_frame_alloc",P,[]);self.fu=bind(self.U,"av_frame_unref",None,[P]);self.am=bind(self.U,"av_malloc",P,[C.c_size_t]);self.flush=bind(self.L,"avcodec_flush_buffers",None,[P])
        bind(self.U,"av_log_set_level",None,[I])(-8)
        codec=self.find(b"aac");self.ctx=self.alloc(codec)
        bind(self.U,"av_opt_set",I,[P,C.c_char_p,C.c_char_p,I])(self.ctx,b"err_detect",b"explode",0)
        if self.open(self.ctx,codec,None)!=0:raise RepairError("Could not initialize AAC decoder.")
        self.pkt=self.pa();self.frm=self.fa()
    def valid(self,data):
        n=len(data)+7
        if n>=8192 or n<8:return False
        h=bytes([0xff,0xf1,0x40|(self.rate<<2)|(self.ch>>2),((self.ch&3)<<6)|(n>>11),(n>>3)&255,((n&7)<<5)|31,0xfc])
        d=h+data;ptr=self.am(len(d)+64)
        if not ptr:return False
        C.memmove(ptr,d,len(d));C.memset(ptr+len(d),0,64)
        if self.pf(self.pkt,ptr,len(d))<0:return False
        self.flush(self.ctx);r=self.send(self.ctx,self.pkt);self.pu(self.pkt)
        if r<0:return False
        r=self.recv(self.ctx,self.frm);self.fu(self.frm)
        return r==0

def anchor_video(b,video,total_missing,mdat):
    lastd=0;anchors=[]
    for s in video:
        if s.size<7:raise RepairError("Unexpected tiny HEVC sample.")
        lo=max(mdat.body,s.pos-total_missing);hi=s.pos-lastd
        prefix=struct.pack(">I",s.size-4)
        matches=[];k=b.find(prefix,lo,hi+4)
        while k!=-1 and k<=hi:
            if k+6<=len(b) and not (b[k+4]&0x80) and (b[k+5]&7) and (b[k+4]>>1)&63 <= 40:matches.append(k)
            k=b.find(prefix,k+1,hi+4)
        if not matches:raise RepairError(f"Cannot align HEVC sample {s.index+1}; this file may contain multiple NAL units, damaged metadata, or a different corruption pattern.")
        # Prefer smallest increase in the cumulative deletion count.
        k=max(matches);d=s.pos-k;anchors.append((s,k,d));lastd=d
    return anchors

def audio_segment(b,samples,dmin,dend,aac,mode):
    """Backwards DP: each AAC sample must consume its declared length minus known lost CR bytes.
    Returns original payloads and the cumulative deficit at the segment start."""
    if not samples:return [],dend,0
    if dend-dmin>256:raise RepairError("Audio span has too many ambiguous deletions for the bounded AAC search.")
    states={dend:(0,None)}
    paths=[]
    for s in reversed(samples):
        nxt={}
        for endd,(score,_) in states.items():
            # A single AAC frame is small; bound ambiguous CRs per sample.
            for startd in range(max(dmin,endd-8),endd+1):
                gap=endd-startd;a=s.pos-startd;z=s.pos+s.size-endd
                if a<0 or z<=a or z>len(b):continue
                dat=b[a:z];cand=None
                for keys in combos(dat,gap,limit=300 if mode=="deep" else 80):
                    c=insert(dat,keys)
                    if aac.valid(c):cand=c;break
                if cand is None:continue
                # Prefer exact successful decode; small header prior is only a tie breaker.
                value=score+1+(.0001 if cand[0] in (0x20,0x21) else 0)
                if startd not in nxt or nxt[startd][0]<value:nxt[startd]=(value,(endd,cand))
        if not nxt:raise RepairError(f"AAC sample {s.index+1} could not be reconstructed without dropping audio.")
        paths.append(nxt);states=nxt
    # all valid paths decode all samples; prefer fewer deletions in preceding video sample when tied.
    d=max(states,key=lambda x:(int(states[x][0]),-x,states[x][0]));start=d;out=[]
    for path in reversed(paths):
        endd,cand=path[d][1];out.append(cand);d=endd
    if d!=dend:raise RepairError("Audio DP alignment failed.")
    return out,start,len(out)

import cuda_score
use_cuda=False
distributor=None

def quality(ar,prev,errors,scene=False,stats=None):
    """Multiple complementary scores: temporal consistency, spatial coherence,
    matching letterbox, and green/undecoded region. No single score proves correctness."""
    if ar is None:return (1e9,1e9,1e9,1e9,1e9,len(errors),1e9,1e9)
    temporal=0.;spatial=0.;bar=0.;bad=0.;prefix=0.
    for j,x0 in enumerate(ar):
        x=x0.astype(np.float32);h,w=x.shape;neutral=16 if j==0 else 128;weight=1 if j==0 else 1.4
        p=prev[j].astype(np.float32) if prev is not None and prev[j].shape==x0.shape else None
        if p is not None:
            d=np.abs(x-p);dh=h//10*10;dw=w//10*10
            blocks=d[:dh,:dw].reshape(dh//10,10,dw//10,10).mean((1,3)) if dh and dw else d
            local=np.sort(blocks.ravel())[-max(1,blocks.size//20):].mean()
            temporal+=weight*(d.mean()+.35*local)
            if j==0:
                dark=(np.abs(p-16)<8).mean(1)>.98
                if dark.mean()>.15:bar+=float(np.abs(x[dark]-16).mean())
            elif bar>0 or (prev[0]<24).mean()>.35:
                rows=(np.abs(p-128)<7).mean(1)>.99
                if rows.mean()>.15:bar+=float(np.abs(x[rows]-128).mean())
        metrics=stats[j] if stats is not None else (cuda_score.score(x0) if use_cuda else None)
        if metrics is None:
            rough=float(np.abs(np.diff(x,axis=1)).mean()+np.abs(np.diff(x,axis=0)).mean())
            extreme=float((np.abs(x-128)>105).mean()) if j else 0.
            zero=float((x<4).mean()) if j else 0.
        else:
            rough,extreme,zero=metrics
            if not j:extreme=zero=0.
        spatial+=weight*(.5*rough+extreme*70)
        bad+=weight*zero*100
        # Partial decode heuristic: strongly penalize regions with implausible chroma,
        # but also let full spatial/temporal ranking keep alternative candidates.
        if j:
            prefix+=weight*(zero*100+extreme*32+rough*.15)
        else:
            prefix+=rough*.12
    full=(.18*temporal if scene else temporal)+spatial*.65+bar*8+bad*10+min(300,110*len(errors))
    # Partial-prefix scoring counts coherent scanlines instead of rewarding noise
    # that fills uninitialized green areas. This is especially helpful at hard cuts.
    y,u,v=[x.astype(np.float32) for x in ar]
    h,w=u.shape
    y=y[np.minimum(np.arange(h)*2,y.shape[0]-1)[:,None],np.minimum(np.arange(w)*2,y.shape[1]-1)[None,:]]
    g=((u<6)&(v<6)).mean(1)
    ext=((abs(u-128)>75)|(abs(v-128)>75)).mean(1)
    ch=(np.abs(np.diff(u,axis=1)).mean(1)+np.abs(np.diff(v,axis=1)).mean(1))/2
    lum=np.abs(np.diff(y,axis=1)).mean(1)
    vch=np.r_[0,(np.abs(np.diff(u,axis=0)).mean(1)+np.abs(np.diff(v,axis=0)).mean(1))/2]
    vlum=np.r_[0,np.abs(np.diff(y,axis=0)).mean(1)]
    badrow=(g>.08)|(ext>.20)|(ch>18)|(vch>18)|(lum>28)|(vlum>32)
    flags=badrow.astype(np.uint8)
    stops=np.flatnonzero(flags[:-3]+flags[1:-2]+flags[2:-1]+flags[3:]>=3)
    stop=int(stops[0]) if stops.size else h
    coherent=float(-((~badrow)&(g<.01)).sum())
    return float(full),float(temporal),float(spatial+bar*8+bad*10),float(prefix+bar*.7),float(bad),len(errors),coherent,float(-stop)

def valid_slice_prefix(prefix):
    """Check an HEVC single-slice sample before allocating a picture.

    Parse only the fixed NAL fields and the bounded ue(v) PPS identifier.
    The first 15 slice bits fit before any emulation-prevention byte.
    Leave non-VCL and extension units to the native decoder.
    """
    if len(prefix)<2 or prefix[0]&128 or not prefix[1]&7:
        return False
    kind=(prefix[0]>>1)&63
    if kind>31 or (prefix[0]&1) or prefix[1]>>3:
        return True
    if len(prefix)<4 or not prefix[2]&128:
        return False
    # Skip first_slice_segment_in_pic_flag and the optional IRAP flag.
    bits=16-1-int(16<=kind<=23)
    value=int.from_bytes(prefix[2:4],"big") & ((1<<bits)-1)
    zeros=bits-value.bit_length()
    if zeros>6:
        return False
    pps_id=(value>>(bits-2*zeros-1))-1
    return pps_id<=63

def evaluate_many(dec,ctx,items,data,prev,scene,idx,workers,on_progress=None,replay=False):
    """Score standalone placements or replay a shortlist with isolated references."""
    started=time.monotonic()
    result=[];last_report=started;it=iter(items)
    reuse=not replay and dec.reset is not None and dec.pool is not None
    fallback_frames=[]
    idr=bool(data) and ((data[0]>>1)&63) in (19,20)
    full_history=tuple(dec.history) if replay and not idr else ()
    # HEVC reference pictures normally fit inside a small decoded-picture
    # buffer.  Try a short tail first to avoid replaying an entire GOP for
    # every candidate; fall back to the complete GOP if the decoder reports
    # an error or cannot produce a picture.
    try:reference_window=max(0,int(os.environ.get("REPAIR_REFERENCE_WINDOW","0" if os.environ.get("REPAIR_FULL_CHECK") else "24")))
    except ValueError:reference_window=0 if os.environ.get("REPAIR_FULL_CHECK") else 24
    history=(full_history[-reference_window:] if reference_window and len(full_history)>reference_window
             else full_history)
    history_short=history is not full_history
    def decode(keys):
        if replay:replay_slots.acquire()
        active_decodes[threading.get_ident()]=(time.monotonic(),idx)
        c=None
        try:
            c=dec.independent_context() if reuse else dec.context(dec.params)
            packet=insert_sorted(data,keys)
            for j,nal in history:
                picture,errors=dec.frame(c,nal,j,extract=False)
                if history_short and (picture is None or errors):
                    break
            else:
                candidate=dec.frame(c,packet,idx)
                if not history_short or (candidate[0] is not None and not candidate[1]):
                    return candidate
            # A clean candidate can still depend on a failed reference.
            fallback_frames.append(idx)
            dec.free(c)
            c=None
            c=dec.context(dec.params)
            for j,nal in full_history:
                dec.frame(c,nal,j,extract=False)
            return dec.frame(c,packet,idx)
        except MemoryError:
            raise
        except Exception:
            if reuse and c:
                dec.contexts.remove(c)
                dec.local.decoder=None
                dec.free(c)
            return None,[1]*999
        finally:
            if c and not reuse:dec.free(c)
            active_decodes.pop(threading.get_ident(),None)
            if replay:replay_slots.release()
    def evaluate(keys,decoded=None,stats=None):
        try:
            ar,err=decoded if decoded is not None else decode(keys)
            if replay or idr:
                v=quality(ar,prev,err,scene,stats)
                independent=v[0]
            else:
                v=list(quality(ar,None,err,True,stats))
                independent=v[0]
                if ar is not None:
                    # Missing reference pictures are neutral gray. Coherent
                    # residuals, low chroma noise and valid syntax help rank
                    # hypotheses without pretending to reconstruct the shot.
                    residual=sum(float(np.abs(p.astype(np.float32)-128).mean()) for p in ar)
                    v[0]+=residual*.25;v[1]=residual
                v=tuple(v)
            # Preserve the raw spatial score before the standalone residual
            # penalty. The noise pass uses this score with no temporal prior.
            return (*v,independent,keys)
        except MemoryError:
            raise
        except Exception:
            return (1e9,1e9,1e9,1e9,1e9,999,1e9,1e9,1e9,keys)
    executor=nullcontext(dec.pool) if dec.pool is not None else ThreadPoolExecutor(max_workers=workers)
    with executor as pool:
        # Overlap decoding and GPU scoring, keeping at most two sampled batches.
        if distributor:
            try:score_batch=max(1,min(24,int(os.environ.get("REPAIR_SCORE_BATCH",workers*2))))
            except ValueError:score_batch=max(1,min(24,workers*2))
            size=score_batch
        else:size=min(128,max(8,workers*8))
        batch=list(itertools.islice(it,size))
        pending=list(pool.map(decode,batch)) if distributor else None
        while batch:
            following=list(itertools.islice(it,size))
            if distributor is None:
                result.extend(pool.map(evaluate,batch))
            else:
                # Bound memory to two batches while native decoders work ahead.
                decoded=list(pending)
                pending=pool.map(decode,following)
                stats=distributor.score([ar for ar,_ in decoded])
                result.extend(evaluate(*args) for args in zip(batch,decoded,stats))
            batch=following
            if on_progress and time.monotonic()-last_report>4:
                phase="reference replay" if replay else "candidate scan"
                on_progress(f"Frame {idx+1}: {phase} ({len(result):,} evaluated)")
                last_report=time.monotonic()
    dec.metrics["replay_seconds" if replay else "scan_seconds"]+=time.monotonic()-started
    dec.metrics["replay_candidates" if replay else "standalone_candidates"]+=len(result)
    dec.metrics["full_replay_retries"]+=len(fallback_frames)
    if reuse:
        dec.metrics["decoder_resets"]=dec.metrics["standalone_candidates"]-len(dec.contexts)
    return result

def choose_beam(ranked,k):
    ans=set()
    for f in [lambda x:x[0],lambda x:x[1]+x[4]*3,lambda x:x[2],lambda x:x[3],lambda x:x[4]+x[3]*.3,lambda x:x[6],lambda x:x[7]]:
        ans.update(x[-1] for x in sorted(ranked,key=f)[:k])
    return sorted(ans)

def check_noise(dec,ctx,nal,data,missing,idx,workers,progress,shared_candidates=None):
    """A corrupt candidate can decode cleanly while ignoring the packet tail.
    Recheck only high-energy inter pictures. A flat or blurred picture alone
    is not evidence that bytes are misplaced.
    """
    if len(nal)<128 or ((nal[0]>>1)&63)>=16:
        return nal,False,0
    def standalone(packet):
        temp=dec.context(dec.params)
        try:return dec.frame(temp,packet,idx)
        finally:dec.free(temp)
    def consumes_tail(packet,planes):
        short,_=standalone(packet[:-36])
        return short is None or any(not np.array_equal(x,y) for x,y in zip(planes,short))
    planes,errors=standalone(nal)
    if planes is None:return nal,True,0
    strength=quality(planes,None,errors,True)[0]
    if strength<1 or consumes_tail(nal,planes):return nal,False,0
    progress(f"Frame {idx+1}: checking possible block corruption")
    # Prefer a complete packet over a premature decoder stop, even when
    # temporal similarity favored a damaged candidate across a scene cut.
    scores=shared_candidates if shared_candidates is not None else {}
    scanned_here=0
    if scores:
        dec.metrics["shared_noise_scores"]+=len(scores)
    positions,required=candidate_positions(data)
    total=math.comb(len(positions)-len(required),missing-len(required))
    if len(scores)<total:
        # A partial beam is only a subset. Fill in unseen complete candidates
        # before selecting the top 32, preserving combination order for ties.
        unseen=(key for key in combos(data,missing,limit=220000) if key not in scores)
        rows=evaluate_many(dec,ctx,unseen,data,None,True,idx,workers,progress)
        scanned_here=len(rows)
        scores.update((row[-1],(row[-2],row[5],row[4])) for row in rows)
    # Combinations are lexicographic on the optional positions. All required
    # positions are identical, so comparing the complete keys breaks ties too.
    ranked=nsmallest(32,scores,key=lambda key:(scores[key][0],key))
    for keys in ranked:
        score,warnings,bad=scores[keys]
        if warnings or bad>1 or score>max(30,strength*6):continue
        alt=insert_sorted(data,keys)
        if alt==nal:continue
        test,err=standalone(alt)
        if test is None or err or not consumes_tail(alt,test):continue
        scored=evaluate_many(dec,ctx,[keys],data,None,True,idx,workers,replay=True)[0]
        scanned_here+=1
        if scored[5]==0 and scored[4]<=1 and scored[0]<1e8:
            return alt,False,scanned_here
    return nal,True,scanned_here

def repair_nal(dec,ctx,data,missing,idx,prev,mode,workers,scene_hint,progress=None,threshold=45,stats=None,noise_scores=None):
    positions,required=candidate_positions(data);other=[i for i in positions if i not in required];k=missing-len(required)
    if k<0 or k>len(other):raise RepairError(f"Frame {idx+1}: no reversible byte placement fits its sample size.")
    if k==0:return insert_sorted(data,required),False,1
    count=math.comb(len(other),k);deep=mode=="deep";budget=220000 if deep else 12000
    accurate=deep and (os.environ.get("REPAIR_GPU")=="distributed-accurate" or os.getenv("REPAIR_ACCURACY")=="1")
    tried=0;seen=set();scanned=set();scene=scene_hint
    idr=bool(data) and ((data[0]>>1)&63) in (19,20)
    # Only retain full combinations within the noise pass's search domain.
    # Keep spatial score, warning count and bad-pixel metric, never image planes.
    cache_noise=(noise_scores is not None and count<=220000 and len(data)+missing>=128
                 and ((data[0]>>1)&63)<16)
    # All placements past the first four bytes share the same syntax check.
    # An incomplete beam prefix can still be repaired by a later insertion.
    header_cache={}
    def scan(items):
        nonlocal tried
        # Beam refinement can generate the same insertion set through several
        # metric paths. Decode each unique candidate once per frame. This keeps
        # the accuracy path unchanged while removing redundant native decodes.
        before=0
        def unique_items():
            nonlocal before
            for keys in items:
                key=tuple(keys)
                if key in scanned:
                    before+=1
                    continue
                scanned.add(key)
                if len(key)==missing:
                    prefix_keys=tuple(i for i in key if i<4) if key and key[0]<4 else ()
                    if prefix_keys not in header_cache:
                        prefix=insert_sorted(data[:4],prefix_keys)
                        header_cache[prefix_keys]=valid_slice_prefix(prefix)
                    if not header_cache[prefix_keys]:
                        dec.metrics["header_rejections"]+=1
                        continue
                yield key
        r=evaluate_many(dec,ctx,unique_items(),data,prev,scene,idx,workers,progress)
        if cache_noise:
            for row in r:
                if len(row[-1])==missing:
                    noise_scores[row[-1]]=(row[-2],row[5],row[4])
        tried+=len(r)
        if before and stats is not None:
            stats["candidate_duplicates_skipped"]=stats.get("candidate_duplicates_skipped",0)+before
        return r
    def replay(ranked):
        nonlocal tried
        if not ranked:return []
        # An IDR has no prior pictures: its independent score is already exact.
        if idr:return ranked
        ranked=sorted({x[-1]:x for x in ranked}.values(),key=lambda x:(x[5],x[0]))
        # Accuracy mode keeps a larger shortlist by default.  A strict
        # leader-first validation can safely collapse that shortlist when one
        # candidate is overwhelmingly better than the alternatives.
        default_limit=20 if accurate else (14 if deep else 6)
        try:configured_limit=max(1,int(os.environ.get("REPAIR_REPLAY_LIMIT",default_limit)))
        except ValueError:configured_limit=default_limit
        limit=min(default_limit,configured_limit)
        clean=[r for r in ranked if r[5]==0 and r[0]<1e8]
        seeds=(clean if clean else ranked)
        keys=[]
        def add(rows,n):
            for x in rows[:n]:
                if x[-1] not in keys and x[-1] not in seen:keys.append(x[-1])
        add(seeds,limit//2)
        for f in (lambda x:x[0],lambda x:x[2],lambda x:x[6],lambda x:x[7],lambda x:x[1]+x[4]*3):
            add(sorted(seeds,key=f),2 if deep else 1)
        add(ranked,limit)
        keys=keys[:limit]
        if not keys:return []
        # A full replay can decode hundreds of reference pictures per key.
        # Verify the leader first when syntax, spatial scores and row tests agree.
        if distributor and len(keys)>1 and len(ranked)>1:
            leader=ranked[0]
            gap=ranked[1][0]-leader[0]
            # The accurate thresholds are deliberately stricter.  We only
            # skip the remaining replay candidates after the leader itself
            # passes a complete temporal replay and has a large score margin.
            margin=max(20,leader[0]*5) if accurate else max(12,leader[0]*3)
            score_cap=8 if accurate else 16
            if (leader[5]==0 and leader[0]<score_cap and gap>margin
                    and leader[6]<0 and leader[6]==leader[7] and keys[0]==leader[-1]):
                first=evaluate_many(dec,ctx,keys[:1],data,prev,scene,idx,workers,replay=True)
                tried+=1
                seen.add(keys[0])
                q=first[0]
                replay_cap=threshold*.35 if accurate else threshold
                noise_cap=.5 if accurate else 1
                if q[5]==0 and q[4]<noise_cap and q[0]<=replay_cap and q[6]==q[7]:
                    return first
                keys=keys[1:]
            else:first=[]
        else:first=[]
        seen.update(keys)
        if progress:progress(f"Frame {idx+1}: replaying reference frames for {len(keys)} candidates")
        r=evaluate_many(dec,ctx,keys,data,prev,scene,idx,workers,progress,replay=True);tried+=len(r)
        return first+r
    if k==1 or count<=(budget if accurate else (5000 if deep else 900)):
        if accurate and progress:
            progress(f"Frame {idx+1}: checking all {count:,} byte placements")
        ranked=scan(combos(data,missing))
    else:
        beam=[required];ranked=[]
        for step in range(k):
            choices=set()
            for p in beam:
                remaining=[j for j in other if j not in p]
                if step and not required:remaining=[j for j in remaining if j>max(p)]
                choices.update(tuple(sorted(p+(j,))) for j in remaining)
            if not choices:break
            ranked=scan(sorted(choices)[:budget])
            if not ranked:break
            if deep and k==3 and step==0 and not required:
                # Partial scores can deteriorate after the second insertion.
                # Preserve the best first-position hypotheses for a local sweep.
                anchors3=[q[-1][0] for q in sorted(ranked,key=lambda q:q[0])[:3]]
            if deep and k>=3 and step==1 and not required:
                byfirst={}
                for q in ranked:byfirst.setdefault(q[-1][0],[]).append(q)
                pool=set()
                for group in byfirst.values():
                    for metric in [lambda x:x[6],lambda x:x[7]]:
                        pool.update(x[-1] for x in sorted(group,key=metric)[:14])
                    pool.update(choose_beam(group,3))
                if k==3:
                    for anchor in anchors3:
                        pool.update((anchor,j) for j in other if j>anchor)
                beam=sorted(pool)
            else:beam=choose_beam(ranked,16 if deep else 4)
            if progress:progress(f"Frame {idx+1}: prefix search {step+1}/{k}, {tried:,} candidates")
        ranked=[r for r in ranked if len(r[-1])==missing]
        if not ranked:ranked=scan(combos(data,missing,limit=budget))
    real=replay(ranked)
    def bad(q):return q[5]>0 or q[4]>1.0 or q[0]>threshold
    best=min(real,key=lambda x:x[0]) if real else None
    if (best is None or bad(best)) and k>1:
        if not accurate and count<=budget and count>(5000 if deep else 900):
            if progress:progress(f"Frame {idx+1}: expanding search to {count:,} byte combinations")
            it=iter(combos(data,missing));expanded=0
            while True:
                batch=list(itertools.islice(it,2500))
                if not batch:break
                rr=scan(batch);expanded+=len(batch)
                ranked=sorted(ranked+rr,key=lambda x:(x[5],x[0]))[:max(200,14*workers)]
                if progress:progress(f"Frame {idx+1}: expanded search {expanded:,}/{count:,}")
            real.extend(replay(ranked))
        elif accurate and count<=budget:
            # All combinations have been scanned. Verify another shortlist
            # against the preceding pictures without repeating the scan.
            real.extend(replay(ranked))
        elif deep and ranked:
            choices=set()
            for p in choose_beam(ranked,8):
                for drop in p:
                    if drop in required:continue
                    fixed=tuple(j for j in p if j!=drop)
                    choices.update(tuple(sorted(fixed+(j,))) for j in other if j not in fixed)
            if progress:progress(f"Frame {idx+1}: refining {len(choices):,} alternatives")
            real.extend(replay(scan(sorted(choices)[:budget])))
    if not real:raise RepairError(f"Decoder could not evaluate frame {idx+1}.")
    best=min(real,key=lambda x:x[0])
    if best[0]>=1e8:raise RepairError(f"Decoder could not reconstruct frame {idx+1}.")
    return insert_sorted(data,best[-1]),bad(best),tried

def playback(src,dst):
    codecs=[("libx264",["-preset","fast","-crf","16","-pix_fmt","yuv420p"])]
    backend=os.environ.get("REPAIR_GPU","auto")
    if backend not in ("cpu","hybrid-cpu"):
        codecs.insert(0,("h264_nvenc",["-preset","p5","-rc","vbr","-cq","16","-b:v","0","-vf","format=yuv420p,hwupload_cuda"]))
    if backend in ("hybrid-qsv","hybrid-nvenc"):
        codecs.insert(0 if backend=="hybrid-qsv" else 1,
                      ("h264_qsv",["-preset","fast","-global_quality","16","-pix_fmt","nv12"]))
    for codec,opts in codecs:
        emit("Playback copy",96,"Encoding with "+codec,encoder=codec)
        cmd=["ffmpeg","-nostdin","-v","error","-xerror","-i",str(src),"-map","0:v:0","-map","0:a?","-c:v",codec,*opts,"-fps_mode","passthrough","-c:a","copy","-movflags","+faststart","-y",str(dst)]
        r=subprocess.run(cmd,capture_output=True,text=True,errors="replace")
        log=r.stderr
        if not r.returncode:
            ok,log=validate(dst)
            if ok:return codec
        if codec!="libx264":emit("Playback copy",96,codec+" failed encoding or verification. Trying another encoder.")
    raise RepairError("Playback copy failed: "+log[-500:])

def repair(input_path,outdir,mode="balanced",make_playback=True,workers=4):
    global use_cuda,distributor
    backend=os.environ.get("REPAIR_GPU","auto")
    use_cuda=mode=="deep" and backend not in ("cpu","distributed","distributed-accurate")
    distributor=None
    src=Path(input_path);outdir=Path(outdir);outdir.mkdir(parents=True,exist_ok=True)
    restored=outdir/"recovered.mp4"; reportpath=outdir/"report.json"
    report={"source":src.name,"source_bytes":src.stat().st_size,"mode":mode,"input_sha256":sha(src),"search_backend":"native_threads_and_gop_replay","notes":[]}
    emit("Inspecting",2,"Reading MP4 structure and checking the source")
    raw=src.read_bytes()
    # Never normalize an already structurally complete, playable MP4.
    structurally_complete=False
    try:
        top=list(boxes(raw));structurally_complete=bool(top) and any(x.tag==b"mdat" for x in top) and any(x.tag==b"moov" for x in top)
    except RepairError:pass
    if structurally_complete:
        ok,log=validate(src)
        if ok:
            shutil.copyfile(src,restored);report.update(result="already_playable",roundtrip=None,decoder_warnings=[],candidates=0)
            report["notes"].append("Source has complete MP4 boxes and decodes; copied unchanged. This does not prove absence of pre-existing visual defects.")
            return finish(restored,outdir,report,reportpath,make_playback)
    normalized=reverse(raw)
    if raw==normalized:raise RepairError("No CRLF expansion pattern found. This repair engine is for FTP ASCII damage.")
    try:
        norm_top=list(boxes(normalized))
        direct=any(x.tag==b"mdat" for x in norm_top) and any(x.tag==b"moov" for x in norm_top)
    except RepairError:direct=False
    if direct and forward(normalized)==raw:
        restored.write_bytes(normalized)
        report.update(result="normalized",roundtrip=True,decoder_warnings=[],visual_flags=[],candidates=0,ascii_expansions_removed=len(raw)-len(normalized),ambiguous_cr_bytes=0)
        return finish(restored,outdir,report,reportpath,make_playback)
    try:
        moov,mdat=layout(normalized)
    except RepairError:
        from mp4_index import extend
        fixed,added,body=extend(normalized)
        if forward(normalized)!=raw:raise RepairError("Source does not match FTP conversion")
        normalized=fixed
        # Verify against the revised index plus the unchanged uploaded payload.
        raw=forward(fixed)
        moov,mdat=layout(normalized)
        report.update(index_rebuilt=True,additional_frames=added,roundtrip_scope="media payload")
        report["notes"].append(f"Rebuilt the constant-rate index for {added} additional frames. Round-trip covers media, not the replaced index.")
    missing=mdat.end-len(normalized)
    if missing<0:raise RepairError("Normalized MP4 has unexpected data after mdat.")
    report.update(ascii_expansions_removed=len(raw)-len(normalized),ambiguous_cr_bytes=missing)
    if missing==0:
        if forward(normalized)!=raw:raise RepairError("The observed bytes are inconsistent with the supported FTP conversion.")
        restored.write_bytes(normalized);report.update(result="normalized",roundtrip=True,decoder_warnings=[],candidates=0)
        return finish(restored,outdir,report,reportpath,make_playback)
    tracks=tracks_from(normalized,moov);vt=[t for t in tracks if t.kind=="video"];at=[t for t in tracks if t.kind=="audio"]
    if len(vt)!=1 or len(at)>1 or vt[0].codec not in (b"hvc1",b"hev1",b"avc1") or vt[0].nlen!=4 or (at and at[0].codec!=b"mp4a"):
        raise RepairError("Ambiguous-byte reconstruction currently supports one HEVC or AVC video track and optional AAC-LC audio, like the mobile recordings used to develop this tool.")
    video=vt[0];all_samples=sorted([s for t in tracks for s in t.samples],key=lambda s:s.pos)
    nextpos=mdat.body
    for s in all_samples:
        if s.pos!=nextpos:raise RepairError("This MP4 contains gaps or overlapping samples in mdat; reconstruction is unsupported.")
        nextpos=s.pos+s.size
    if nextpos!=mdat.end:raise RepairError("Sample sizes do not account for the complete mdat.")
    tmp=outdir/"normalized.tmp.mp4";tmp.write_bytes(normalized)
    try:inf=probe(tmp)
    finally:tmp.unlink(missing_ok=True)
    stream=next((s for s in inf["streams"] if s["codec_type"]=="video"),{})
    if video.codec==b"avc1":
        from avc_repair import reconstruct
        audio=next((t for t in inf["streams"] if t["codec_type"]=="audio"),None)
        if audio:
            # Explicit SBR in the audio-specific config can be misreported
            # as LC by ffprobe on the still misaligned sample data.
            tag=normalized.find(b"esds",moov.start,moov.end)
            if tag>=0 and b"\x05\x04\x2b\x92\x08\x00" in normalized[tag:tag+96]:
                audio.update(profile="LC",sample_rate=22050)
        if mode=="deep" and backend.startswith("distributed"):
            from dual_score import Distributor
            distributor=Distributor()
        report["accuracy_priority"]=(backend=="distributed-accurate" or os.getenv("REPAIR_ACCURACY")=="1")
        data=reconstruct(normalized,video,all_samples,mdat,AAC(audio) if audio else None,mode,workers,outdir,report,distributor)
        if len(data)!=mdat.end or forward(data)!=raw:raise RepairError("AVC round-trip failed")
        restored.write_bytes(data)
        report.update(result="reconstructed",roundtrip=True,codec_method="H.264 syntax and spatial scoring")
        return finish(restored,outdir,report,reportpath,make_playback)
    if stream.get("pix_fmt") not in ("yuv420p","yuvj420p",None) or stream.get("profile") not in ("Main",None):
        raise RepairError("Decoder scoring is designed for 8-bit HEVC Main video. Other HEVC profiles are unsupported.")
    aac=AAC(next(s for s in inf["streams"] if s["codec_type"]=="audio")) if at else None
    emit("Aligning",8,f"{missing:,} original CR bytes are ambiguous; mapping {len(all_samples):,} samples")
    anchors=anchor_video(normalized,video.samples,missing,mdat)
    lookup={s.pos:(k,d) for s,k,d in anchors}
    video_set={s.pos for s in video.samples};groups=[];leading=[];curr=None
    for s in all_samples:
        if s.kind=="video":
            curr=[s,[]];groups.append(curr)
        elif curr is None:leading.append(s)
        else:curr[1].append(s)
    payloads={};avcount=0
    if leading:
        d=anchors[0][2];p,start,cnt=audio_segment(normalized,leading,0,d,aac,mode)
        if start!=0:raise RepairError("Cannot align initial audio samples.")
        payloads.update((s.pos,z) for s,z in zip(leading,p));avcount+=cnt
    elif anchors[0][2]!=0:raise RepairError("Unexpected deletion before the first video sample.")
    accurate=(backend=="distributed-accurate" or os.getenv("REPAIR_ACCURACY")=="1") and mode=="deep"
    report["accuracy_priority"]=accurate
    suffix="-accuracy" if accurate else ""
    checkpoint=outdir/("search-"+report["input_sha256"]+"-"+mode+suffix+".jsonl")
    # Backend changes and manual retries can move the old output into a
    # previous_attempt_* folder. Candidate bytes are portable across CPU,
    # Intel and CUDA scoring, so select the checkpoint with the furthest
    # completed frame and copy it into the active output folder.
    checkpoint_candidates=[]
    search_roots=[outdir,*sorted(outdir.parent.glob("previous_attempt_*"),key=lambda p:p.stat().st_mtime,reverse=True)]
    pattern="search-"+report["input_sha256"]+"-"+mode+"*.jsonl"
    for root in search_roots:
        if not root.is_dir():continue
        checkpoint_candidates.extend(root.glob(pattern))
    def checkpoint_rank(path):
        highest=-1;count=0
        try:
            for line in path.read_bytes().splitlines():
                try:
                    item=json.loads(line)
                    if isinstance(item,list) and item and isinstance(item[0],int):
                        highest=max(highest,item[0]);count+=1
                except (TypeError,ValueError):continue
            return highest,count,path.stat().st_mtime_ns
        except OSError:return -1,0,0
    resume_checkpoint=(not os.environ.get("REPAIR_NO_RESUME") and
                       (not os.environ.get("REPAIR_FULL_CHECK") or os.environ.get("REPAIR_RESUME_CHECKPOINT")))
    if checkpoint_candidates and resume_checkpoint:
        source=max(checkpoint_candidates,key=checkpoint_rank)
        active=outdir/source.name
        if source.resolve()!=active.resolve():
            shutil.copy2(source,active)
        checkpoint=active
    saved={}
    if checkpoint.exists() and resume_checkpoint:
        for line in checkpoint.read_bytes().splitlines():
            try:
                item=json.loads(line)
                frame,encoded,flag,count=item[:4]
                saved[frame]=(bytes.fromhex(encoded),flag,count,bool(len(item)>=5 and item[4]))
            except (TypeError,ValueError):continue
        emit("Resuming",9,f"Replaying {len(saved)} saved frame decisions from {checkpoint.name}")
    if mode=="deep" and backend in ("distributed","distributed-accurate"):
        from dual_score import Distributor
        distributor=Distributor()
        emit("Reconstructing",9,"Preparing Intel OpenCL and NVIDIA CUDA candidate scoring")
    dec=HEVC(video.params);ctx=dec.context(video.params);prev=None;warnings=[];visual_flags=[];searched=0;szhistory=[];qhistory=[];candidate_frames=0
    try:
        dec.pool=ThreadPoolExecutor(max_workers=workers)
        for i,(s,audios) in enumerate(groups):
            k,d=lookup[s.pos]
            nd=anchors[i+1][2] if i+1<len(anchors) else missing
            if audios:
                p,vd,cnt=audio_segment(normalized,audios,d,nd,aac,mode)
                payloads.update((a.pos,z) for a,z in zip(audios,p));avcount+=cnt
            else:vd=nd
            miss=vd-d;dat=normalized[k+4:s.pos+s.size-vd]
            if len(dat)+miss!=s.size-4 or miss<0:raise RepairError("Video sample alignment failed.")
            pct=10+75*i/max(1,len(groups))
            # A sharp packet-size increase is a useful but imperfect scene-cut prior.
            median=float(np.median(szhistory[-10:])) if szhistory else s.size
            scene=prev is None or s.size>max(1,median)*1.8
            if miss:
                candidate_frames+=1
                def update(msg):emit("Reconstructing",pct,msg,frame=i+1,total=len(groups))
                # Native standalone preselection followed by reference-GOP replay.
                threshold=max(45,2.5*float(np.median(qhistory[-12:]))+20) if qhistory else 120
                noise_scores={}
                resumed=i in saved
                if resumed:
                    nal,suspicious,n,noise_checked=saved[i]
                else:
                    nal,suspicious,n=repair_nal(dec,ctx,dat,miss,i,prev,mode,workers,scene,update,threshold,report,noise_scores)
                    noise_checked=False
                extra=0
                if not noise_checked:
                    original_nal=nal
                    nal,uncertain,extra=check_noise(dec,ctx,nal,dat,miss,i,workers,update,noise_scores)
                    noise_scores.clear()
                    if nal!=original_nal:
                        report.setdefault("noise_corrections",[]).append(i+1)
                        update(f"Frame {i+1}: corrected early decoder stop")
                        suspicious=False
                    suspicious=suspicious or uncertain
                    # Store the post-noise candidate. The fifth field marks
                    # that both candidate search and noise validation finished.
                    with checkpoint.open("a",encoding="ascii") as f:
                        print("",json.dumps([i,nal.hex(),bool(suspicious),int(n+extra),True]),sep=chr(10),file=f)
                searched+=n+extra
            else:nal=dat
            ar,err=dec.frame(ctx,nal,i)
            # A fresh native context can recreate reference pictures by replay
            # from the most recent IDR. Keep only that GOP (not the whole file).
            if ((nal[0]>>1)&63) in (19,20):dec.history.clear()
            dec.history.append((i,nal))
            if ar is not None:
                q=quality(ar,prev,err,scene)
                threshold=max(45,2.5*float(np.median(qhistory[-12:]))+20) if qhistory else 120
                if miss and (suspicious or q[4]>1.0 or q[0]>threshold):visual_flags.append(i+1)
                if not err and q[4]<1.0:qhistory.append(q[0])
                prev=ar
            if err or ar is None:warnings.append(dict(frame=i+1,warnings=err))
            payloads[s.pos]=struct.pack(">I",s.size-4)+nal;szhistory.append(s.size)
            if i%8==0 or i==len(groups)-1:
                emit("Reconstructing",pct,f"Video frame {i+1:,}/{len(groups):,} · {searched:,} candidates checked",frame=i+1,total=len(groups))
    finally:
        dec.close_workers()
        dec.free(ctx)
    report["hevc_performance"]=dec.metrics
    emit("Rebuilding",87,"Reassembling MP4 with original sample sizes and timing")
    out=bytearray(normalized[:mdat.body])
    for s in all_samples:
        v=payloads[s.pos]
        if len(v)!=s.size:raise RepairError("Sample size changed; rejecting candidate.")
        out.extend(v)
    if len(out)!=mdat.end:raise RepairError("Reconstructed file size does not match metadata.")
    rt=forward(out)==raw
    if not rt:raise RepairError("Reconstruction does not round-trip to the uploaded ASCII-corrupted file. Rejecting candidate.")
    restored.write_bytes(out);report.update(result="reconstructed",roundtrip=True,decoder_warnings=warnings,visual_flags=visual_flags,candidates=searched,damaged_video_samples=candidate_frames,video_samples=len(video.samples),aac_samples_validated=avcount)
    report["sample_index_verified"]=verify_sample_index(restored,all_samples)
    if not report["sample_index_verified"]:
        report["notes"].append("The demuxed packet positions or sizes could not be confirmed against the MP4 sample table.")
    report["notes"].append("Round-trip verifies consistency with the FTP conversion, not byte-identical identity. The decoder and visual heuristic can accept ambiguous or visually imperfect candidates.")
    return finish(restored,outdir,report,reportpath,make_playback)

def screen_frames(path):
    """Scan the delivered picture, including temporal propagation of color glitches.
    Only raise review flags. Never filter or regenerate a frame here.
    """
    cmd=["ffmpeg","-v","error","-nostdin","-threads","2","-i",str(path),
         "-map","0:v:0","-an","-vf","scale=480:360","-pix_fmt","yuv420p",
         "-fps_mode","passthrough","-f","rawvideo","pipe:1"]
    size=480*360*3//2
    flags=[]
    count=0
    history=[]
    with subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as proc:
        while True:
            buf=proc.stdout.read(size)
            if len(buf)!=size:break
            count+=1
            uv=np.frombuffer(buf,dtype=np.uint8,offset=480*360).reshape(2,180,240).astype(np.int16)
            # Isolated chroma jumps in a horizontal band are unlike smooth blur.
            band=np.abs(np.diff(uv,axis=2)).mean((0,2)).reshape(30,6).mean(1)
            peak=float(band.max())
            if len(history)>=5 and peak>max(1.5,2*float(np.median(history))) and (np.abs(uv-128)>110).sum()>=4:
                flags.append(count)
            history=(history+[peak])[-10:]
        if proc.wait()!=0 or buf:raise RepairError("Frame inspection interrupted")
    return count,flags

def finish(restored,outdir,report,reportpath,make_playback):
    emit("Verifying",90,"Decoding every video and audio sample")
    ok,log=validate(restored,report);report["ffmpeg_decode_passed"]=ok;report["ffmpeg_log"]=log
    report["recovered_sha256"]=sha(restored);report["recovered_bytes"]=restored.stat().st_size
    try:report["media"]=shape_summary(probe(restored))
    except Exception:report["media"]={}
    expected=report.get("video_samples") or report["media"].get("frames")
    if str(expected).isdigit() and int(expected)>0:
        report["expected_frames"]=int(expected)
        report["recovery_percent"]=round(min(100,100*report["decoded_frames"]/int(expected)),2)
        try:min_recovery=max(0,min(100,float(os.environ.get("REPAIR_MIN_RECOVERY","95"))))
        except ValueError:min_recovery=95.0
        report["minimum_recovery_percent"]=min_recovery
        report["recovery_acceptable"]=report["recovery_percent"]>=min_recovery
        report["notes"].append("Recovery percentage measures frames decoded versus the MP4 sample count, not original byte identity.")
        if report["decoded_frames"]!=int(expected):
            ok=False
            report["ffmpeg_decode_passed"]=False
            report["notes"].append("Decoded frame count differs from the index.")
    if ok:
        emit("Visual check",94,"Scanning decoded frames for colored block artifacts")
        try:
            count,flags=screen_frames(restored)
            report["screened_frames"]=count
            report["color_flags"]=flags
            report["visual_flags"]=sorted(set(report.get("visual_flags",[]))|set(flags))
            if count!=report["decoded_frames"]:report["screening_incomplete"]=True
        except (OSError,RepairError) as exc:
            report["screening_incomplete"]=True
            report["notes"].append(str(exc))
    # The configured recovery percentage is the acceptance gate. Visual
    # heuristic flags remain visible in the report, but do not keep a fully
    # decoded result under Needs review when the user accepted the threshold.
    report["status"]="review" if (report.get("sample_index_verified") is False or report.get("screening_incomplete") or not ok or not report.get("recovery_acceptable",True)) else "verified"
    if not report.get("recovery_acceptable",True):
        report["notes"].append(f"Recovery is below the configured go-enough threshold of {report['minimum_recovery_percent']}%.")
    report.update(cuda_planes=cuda_score.planes,cuda_error=cuda_score.error)
    if distributor is not None:
        report.update(intel_planes=distributor.counts["intel"],cuda_planes=distributor.counts["cuda"],
                      scoring_errors=distributor.errors,search_backend="distributed")
    if report.get("video_samples") and not report.get("codec_method"):
        flagged=set(report.get("visual_flags",[]))
        flagged.update(w["frame"] for w in report.get("decoder_warnings",[]))
        report["unflagged_frame_percent"]=round(100*(1-len(flagged)/report["video_samples"]),2)
        report["notes"].append("Unflagged frames passed the sample heuristics. This cannot establish original byte recovery or visual perfection.")
    report["playback_created"]=False
    if make_playback and ok:
        if report["status"]=="review":report["notes"].append("The playback copy can retain visible defects from the recovery candidate; it is not a second byte-level repair.")
        emit("Playback copy",96,"Encoding an H.264 copy; recovered audio will be copied without re-encoding")
        try:report["encoder"]=playback(restored,outdir/"playback.mp4");report["playback_created"]=True
        except RepairError as e:report["notes"].append(str(e));(outdir/"playback.mp4").unlink(missing_ok=True)
    reportpath.write_text(json.dumps(report,indent=2),encoding="utf-8")
    emit("Complete",100,"Decoding passed; visual review is still recommended" if report["status"]=="verified" else "Candidate created with warnings; review before trusting",report=report)
    return report

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("input");p.add_argument("output");p.add_argument("--mode",choices=["balanced","deep"],default="balanced");p.add_argument("--no-playback",action="store_true");p.add_argument("--workers",type=int,default=min(6,os.cpu_count() or 2))
    a=p.parse_args()
    try:repair(a.input,a.output,a.mode,not a.no_playback,max(1,min(12,a.workers)))
    except (RepairError,ValueError,IndexError,struct.error,OSError) as e:
        emit("Failed",0,str(e));return 2
    except Exception as e:
        emit("Failed",0,f"Unexpected recovery error: {e}");traceback.print_exc(file=sys.stderr);return 3
    return 0
if __name__=="__main__":
    threading.Thread(target=watch_decoder,daemon=True).start()
    sys.modules["engine"]=sys.modules[__name__]
    sys.exit(main())
