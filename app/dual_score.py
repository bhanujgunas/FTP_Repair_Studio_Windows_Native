"""Batched Intel OpenCL and NVIDIA CUDA scoring for independent candidates."""
import ctypes as c
import ctypes.util
import os
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import cuda_score

P, I, S, ref = c.c_void_p, c.c_int, c.c_size_t, c.byref
MAX_SCORE_INPUT_BYTES=64*1024*1024

# Both backends reduce the same integer row statistics.
SOURCE = (cuda_score.SOURCE
          .replace(b'extern "C" __global__', b'__kernel')
          .replace(b'const unsigned char *', b'__global const uchar *')
          .replace(b'int *out', b'__global int *out')
          .replace(b'__shared__', b'__local')
          .replace(b'blockIdx.x', b'get_group_id(0)')
          .replace(b'threadIdx.x', b'get_local_id(0)')
          .replace(b'__syncthreads()', b'barrier(CLK_LOCAL_MEM_FENCE)'))

def check(rc):
    if rc: raise RuntimeError(f"Intel OpenCL status {rc}")

class Intel:
    def __init__(self):
        if os.name=="nt":
            d=self.driver=c.WinDLL("OpenCL.dll")
        else:
            d=self.driver=c.CDLL(ctypes.util.find_library("OpenCL") or "libOpenCL.so")
        platforms=(P*32)()
        count=c.c_uint()
        check(d.clGetPlatformIDs(32,platforms,ref(count)))
        dev=P()
        for platform in platforms[:min(count.value,32)]:
            if d.clGetDeviceIDs(P(platform),4,1,ref(dev),None):continue
            vendor=c.c_uint()
            check(d.clGetDeviceInfo(dev,0x1001,S(4),ref(vendor),None))
            if vendor.value==0x8086:break
        else:raise RuntimeError("Intel OpenCL GPU unavailable")
        name=c.create_string_buffer(256)
        check(d.clGetDeviceInfo(dev,0x102B,S(256),name,None))
        self.name=name.value.decode(errors="replace")
        def create(fn,*args):
            rc=I()
            fn.restype=P
            obj=fn(*args,ref(rc))
            check(rc.value)
            if not obj:raise RuntimeError("OpenCL allocation failed")
            return P(obj)
        ctx=create(d.clCreateContext,None,1,ref(dev),None,None)
        self.queue=create(d.clCreateCommandQueue,ctx,dev,c.c_ulonglong(0))
        prog=create(d.clCreateProgramWithSource,ctx,1,ref(c.c_char_p(SOURCE)),None)
        check(d.clBuildProgram(prog,1,ref(dev),None,None,None))
        self.kernel=create(d.clCreateKernel,prog,b"metrics")
        self.src=create(d.clCreateBuffer,ctx,c.c_ulonglong(4),S(MAX_SCORE_INPUT_BYTES),None)
        self.dst=create(d.clCreateBuffer,ctx,c.c_ulonglong(2),S(1048576),None)

    def run_batch(self,x):
        n,h,w=x.shape
        if x.dtype!=np.uint8 or x.nbytes>MAX_SCORE_INPUT_BYTES or n*h>65536 or min(h,w)<2:
            raise ValueError("Unsupported scoring batch")
        d=self.driver
        x=np.ascontiguousarray(x)
        out=np.empty((n,h,4),np.int32)
        for i,arg in enumerate((self.src,I(w),I(h),self.dst)):
            check(d.clSetKernelArg(self.kernel,i,S(c.sizeof(arg)),ref(arg)))
        check(d.clEnqueueWriteBuffer(self.queue,self.src,1,S(0),S(x.nbytes),P(x.ctypes.data),0,None,None))
        check(d.clEnqueueNDRangeKernel(self.queue,self.kernel,1,None,ref(S(n*h*128)),ref(S(128)),0,None,None))
        check(d.clEnqueueReadBuffer(self.queue,self.dst,1,S(0),S(out.nbytes),P(out.ctypes.data),0,None,None))
        return out

def verify(device):
    x=np.random.default_rng(11).integers(256,size=(3,31,137),dtype=np.uint8)
    rows=device.run_batch(x)
    y=x.astype(np.int32)
    expected=np.stack([np.abs(np.diff(y,axis=2)).sum(2),
                       np.abs(np.diff(y,axis=1,prepend=y[:,:1])).sum(2),
                       (np.abs(y-128)>105).sum(2),(y<4).sum(2)],axis=2)
    if not np.array_equal(rows,expected):raise ValueError("GPU row sums differ from CPU")
    return device

if __name__=="__main__":
    print(verify(Intel()).name)


class Distributor:
    # Engine jobs run in isolated processes. Keep both contexts for the search.
    def __init__(self):
        self.pool=ThreadPoolExecutor(max_workers=2)
        self.devices={}
        self.errors={}
        self.counts={"intel":0,"cuda":0}
        self.share=.25
        self.speed={}
        self.pending={name:self.pool.submit(lambda cls:verify(cls()),cls)
                      for name,cls in (("intel",Intel),("cuda",cuda_score.Scorer))}

    def run(self,name,frames):
        import time
        start=time.perf_counter()
        device=self.devices[name]
        results=[[] for _ in frames]
        for planes in zip(*frames):
            h,w=planes[0].shape
            limit=min(MAX_SCORE_INPUT_BYTES//(h*w),65536//h)
            if not limit or min(h,w)<2:return [None]*len(frames)
            for i in range(0,len(frames),limit):
                x=np.stack(planes[i:i+limit])
                sums=device.run_batch(x).sum(axis=1)
                for result,(a,b,e,z) in zip(results[i:],sums):
                    rough=np.float32(a/(h*(w-1)))+np.float32(b/(w*(h-1)))
                    result.append((float(rough),float(e/(w*h)),float(z/(w*h))))
        self.counts[name]+=3*len(frames)
        rate=len(frames)/max(1e-6,time.perf_counter()-start)
        self.speed[name]=.7*self.speed.get(name,rate)+.3*rate
        return results

    def score(self,frames):
        for name,future in self.pending.items():
            try:self.devices[name]=future.result()
            except Exception as exc:self.errors[name]=str(exc)
        self.pending.clear()
        result=[None]*len(frames)
        idx=[i for i,ar in enumerate(frames) if ar is not None]
        if not idx or not self.devices:return result
        if len(self.devices)==2:
            split=max(1,min(len(idx)-1,round(self.share*len(idx))))
            groups={"intel":idx[:split],"cuda":idx[split:]}
        else:groups={next(iter(self.devices)):idx}
        tasks={name:self.pool.submit(self.run,name,[frames[i] for i in indices])
               for name,indices in groups.items() if indices}
        for name,future in tasks.items():
            try:
                for i,metrics in zip(groups[name],future.result()):result[i]=metrics
            except Exception as exc:
                self.errors[name]=str(exc)
                del self.devices[name]
        if len(self.speed)==2:
            # Keep the Intel GPU involved while favoring discrete GPU bandwidth.
            target=self.speed["intel"]/sum(self.speed.values())
            self.share=.75*self.share+.25*max(.15,min(.35,target))
        return result
