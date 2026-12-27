"""Verify Python, codec DLLs, and FFmpeg tools before launching the UI."""
import sys, shutil, subprocess
try:
    import numpy
    import engine
    engine.HEVC()
    engine.AAC({"sample_rate":"44100","channels":2,"profile":"LC"})
    for name in ("ffmpeg","ffprobe"):
        if not shutil.which(name):raise RuntimeError(name+" not on PATH")
        subprocess.run([name,"-version"],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    if "--quiet" not in sys.argv:
        print("Native runtime OK:", sys.version.split()[0], "| NumPy", numpy.__version__)
except Exception as exc:
    print("Native runtime check failed:",exc,file=sys.stderr)
    sys.exit(1)
