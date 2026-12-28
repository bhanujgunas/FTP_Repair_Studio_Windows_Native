"""Optional Windows CUDA spatial scoring. One shared device buffer per process."""
import ctypes as c
import ctypes.util
import os
from pathlib import Path
import threading
import numpy as np

MAX_SCORE_INPUT_BYTES=64*1024*1024

SOURCE = b"""
extern "C" __global__ void metrics(const unsigned char *x, int w, int h, int *out) {
    __shared__ int a[4][128];
    int y=blockIdx.x, t=threadIdx.x;
    int dx=0,dy=0,extreme=0,zero=0;
    for(int i=t;i<w;i+=128) {
        int k=y*w+i, v=x[k];
        if(i) dx+=abs(v-x[k-1]);
        if(y%h) dy+=abs(v-x[k-w]);
        extreme+=abs(v-128)>105;
        zero+=v<4;
    }
    a[0][t]=dx; a[1][t]=dy; a[2][t]=extreme; a[3][t]=zero;
    for(int n=64;n;n>>=1) {
        __syncthreads();
        if(t<n) for(int j=0;j<4;j++) a[j][t]+=a[j][t+n];
    }
    __syncthreads();
    if(t<4) out[4*y+t]=a[t][0];
}
"""

def check(rc):
    if rc: raise RuntimeError(f"CUDA status {rc}")

P=c.c_void_p
ref=c.byref

class Scorer:
    def __init__(self):
        if os.name=="nt":
            root=Path(os.environ["CUDA_PATH"])/"bin"
            self.directory=os.add_dll_directory(str(root))
            rtc=c.WinDLL(str(next(root.glob("nvrtc64_*.dll"))))
            d=self.driver=c.WinDLL("nvcuda.dll")
        else:
            self.directory=None
            rtc_name=ctypes.util.find_library("nvrtc") or "libnvrtc.so"
            driver_name=ctypes.util.find_library("cuda") or "libcuda.so.1"
            rtc=c.CDLL(rtc_name)
            d=self.driver=c.CDLL(driver_name)
        check(d.cuInit(0))
        self.ctx=P()
        check(d.cuDevicePrimaryCtxRetain(ref(self.ctx),0))
        check(d.cuCtxSetCurrent(self.ctx))
        prog=P()
        check(rtc.nvrtcCreateProgram(ref(prog),SOURCE,b"score.cu",0,None,None))
        try:
            check(rtc.nvrtcCompileProgram(prog,0,None))
            size=c.c_size_t()
            check(rtc.nvrtcGetPTXSize(prog,ref(size)))
            code=c.create_string_buffer(size.value)
            check(rtc.nvrtcGetPTX(prog,code))
        finally:
            rtc.nvrtcDestroyProgram(ref(prog))
        self.module=P()
        check(d.cuModuleLoadData(ref(self.module),code))
        self.kernel=P()
        check(d.cuModuleGetFunction(ref(self.kernel),self.module,b"metrics"))
        self.src,self.dst=P(),P()
        check(d.cuMemAlloc_v2(ref(self.src),c.c_size_t(MAX_SCORE_INPUT_BYTES)))
        check(d.cuMemAlloc_v2(ref(self.dst),c.c_size_t(1048576)))

    def run_batch(self,x):
        n,h,w=x.shape
        if x.dtype!=np.uint8 or x.nbytes>MAX_SCORE_INPUT_BYTES or n*h>65536 or min(h,w)<2:
            raise ValueError("Unsupported scoring batch")
        x=np.ascontiguousarray(x)
        out=np.empty((n,h,4),np.int32)
        d=self.driver
        check(d.cuCtxSetCurrent(self.ctx))
        check(d.cuMemcpyHtoD_v2(self.src,P(x.ctypes.data),c.c_size_t(x.size)))
        args=(self.src,c.c_int(w),c.c_int(h),self.dst)
        params=(P*4)(*(c.addressof(v) for v in args))
        check(d.cuLaunchKernel(self.kernel,n*h,1,1,128,1,1,0,None,params,None))
        check(d.cuMemcpyDtoH_v2(P(out.ctypes.data),self.dst,c.c_size_t(out.nbytes)))
        return out

    def run(self,x):
        h,w=x.shape
        if x.dtype!=np.uint8 or x.nbytes>MAX_SCORE_INPUT_BYTES or h>4096 or min(h,w)<2:
            return None
        a,b,e,z=self.run_batch(x[None])[0].sum(axis=0)
        rough=np.float32(a/(h*(w-1)))+np.float32(b/(w*(h-1)))
        return float(rough),float(e/x.size),float(z/x.size)

lock=threading.Lock()
device=None
error=None
planes=0

def score(x):
    global device,error,planes
    with lock:
        if error: return None
        try:
            if device is None: device=Scorer()
            result=device.run(x)
            if result is not None: planes+=1
            return result
        except Exception as exc:
            error=str(exc)
            return None

if __name__=="__main__":
    x=np.random.default_rng(7).integers(0,256,(239,421),dtype=np.uint8)
    result=score(x)
    y=x.astype(np.float32)
    expected=(np.abs(np.diff(y,axis=1)).mean()+np.abs(np.diff(y,axis=0)).mean(),
              (np.abs(y-128)>105).mean(),(y<4).mean())
    if result is None or not np.allclose(result,expected): raise SystemExit(error or "CUDA mismatch")
    print("CUDA spatial score matches NumPy",result)
