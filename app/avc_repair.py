"""AVC single-slice candidate screening using local FFmpeg libraries."""

import ctypes as C
import threading, math, json, itertools, struct
from concurrent.futures import ThreadPoolExecutor
import numpy as np
from engine import (
    AAC,
    RepairError,
    load_library,
    insert,
    combos,
    candidate_positions,
    quality,
    audio_segment,
    emit,
)

P = C.c_void_p


class Frame(C.Structure):
    _fields_ = [
        ("data", P * 8),
        ("stride", C.c_int * 8),
        ("buf", P),
        ("width", C.c_int),
        ("height", C.c_int),
        ("nb", C.c_int),
        ("fmt", C.c_int),
    ]


class AVC(AAC):
    def __init__(self):
        super().__init__(dict(sample_rate=44100, channels=2, profile="LC"))
        codec = self.find(b"h264")
        self.ctx = self.alloc(codec)
        for k, v in [
            (b"err_detect", b"careful"),
            (b"flags2", b"+showall"),
            (b"threads", b"1"),
        ]:
            if not (self.U.av_opt_set(self.ctx, k, v, 0) == 0):
                raise RepairError("Unsupported AVC frame or codec configuration")
        if not (self.open(self.ctx, codec, None) == 0):
            raise RepairError("Unsupported AVC frame or codec configuration")

    def decode(self, b):
        self.flush(self.ctx)
        ptr = self.am(len(b) + 64)
        if not ptr:
            raise MemoryError
        C.memmove(ptr, b, len(b))
        C.memset(ptr + len(b), 0, 64)
        if not (self.pf(self.pkt, ptr, len(b)) == 0):
            raise RepairError("Unsupported AVC frame or codec configuration")
        r = self.send(self.ctx, self.pkt)
        self.pu(self.pkt)
        if r < 0:
            return None
        if self.recv(self.ctx, self.frm) < 0:
            self.send(self.ctx, None)
            if self.recv(self.ctx, self.frm) < 0:
                return None
        f = C.cast(self.frm, C.POINTER(Frame)).contents
        if not (f.fmt == 0 and 0 < f.width <= 4096 and 0 < f.height <= 4096):
            raise RepairError("Unsupported AVC frame or codec configuration")
        planes = []
        for i in range(3):
            h = f.height >> (i > 0)
            w = f.width >> (i > 0)
            s = f.stride[i]
            if not (s >= w and f.data[i]):
                raise RepairError("Unsupported AVC frame or codec configuration")
            a = np.ctypeslib.as_array(
                (C.c_uint8 * (s * h)).from_address(f.data[i])
            ).reshape(h, s)[:, :w]
            planes.append(a[::4, ::4].copy())
        self.fu(self.frm)
        return planes


local = threading.local()
CB = C.CFUNCTYPE(None, P, C.c_int, C.c_char_p, P)


@CB
def callback(ptr, l, fmt, args):
    if l > 16:
        return
    if b"error while decoding" in fmt or b"concealing" in fmt or b"decode_slice" in fmt:
        local.bad = True
    if b"decoding MB" in fmt:
        buf = C.create_string_buffer(512)
        lib.av_log_format_line2(ptr, l, fmt, args, buf, 512, C.byref(C.c_int(0)))
        import re

        match = re.search(rb"decoding MB (\d+) (\d+)", buf.value)
        if match:
            local.mb = int(match[1]) + 256 * int(match[2])


lib = load_library("avutil")
lib.av_log_format_line2.argtypes = [P, C.c_int, C.c_char_p, P, P, C.c_int, P]
lib.av_log_set_callback.argtypes = [CB]


def init():
    local.dec = AVC()
    lib.av_log_set_level(16)


def reconstruct(x, video, samples, mdat, aac, mode, workers, outdir, report, gpus):
    # Extract SPS and PPS from the AVC configuration record.
    start = b"\x00\x00\x00\x01"
    cfg = x.find(b"avcC", 0, mdat.body)
    if cfg < 4 or x[cfg + 8] & 3 != 3:
        raise RepairError("Expected four-byte AVC lengths")
    o = cfg + 10
    hdr = b""
    for count in [x[o - 1] & 31, None]:
        if count is None:
            count = x[o]
            o += 1
        for _ in range(count):
            size = int.from_bytes(x[o : o + 2], "big")
            o += 2
            hdr += start + x[o : o + size]
            o += size
    hdr += start
    if o > cfg - 4 + int.from_bytes(x[cfg - 4 : cfg], "big"):
        raise RepairError("Invalid avcC record")
    counter = [0]

    def test(g):
        n = hdr + insert(data, g)
        local.mb = -1
        local.bad = False
        ar = local.dec.decode(n)
        if ar is None:
            return (-1, None)
        if local.bad:
            return (local.mb, None)
        b = local.dec.decode(n[:-trim])
        if (
            not (trim == 10 and local.bad)
            and b is not None
            and not any(np.any(x != y) for x, y in zip(ar, b))
        ):
            return (-1, None)
        return (999999, ar)

    def solve(k):
        pos, required = candidate_positions(data)
        others = [i for i in pos if i not in required]
        if k < len(required) or k > len(pos):
            return []
        total = math.comb(len(others), k - len(required))
        if total <= 220000:
            keys = combos(data, k)
        else:
            beam = [()]
            if k > 16 or len(others) > 5000:
                raise RepairError("Too many ambiguous AVC bytes")
            for step in range(k - len(required) - 1):
                choices = [a + (i,) for a in beam for i in others if not a or i > a[-1]]
                scored = []
                for begin in range(0, len(choices), 80):
                    part = choices[begin : begin + 80]
                    results = pool.map(
                        test, [tuple(sorted(a + required)) for a in part]
                    )
                    scored.extend(
                        ((score, None), a) for (score, _), a in zip(results, part)
                    )
                scored.sort(key=lambda pair: -pair[0][0])
                beam = [g for _, g in scored[:24]]
                if not beam:
                    return []
            keys = (
                tuple(sorted(a + (i,) + required))
                for a in beam
                for i in others
                if i > a[-1]
            )
        winners = []
        while True:
            group = list(itertools.islice(keys, 80))
            if not group:
                break
            counter[0] += len(group)
            if counter[0] // 4000 != (counter[0] - len(group)) // 4000:
                emit("AVC search", pct, f"Sample {i + 1} · {counter[0]:,} candidates")
            scans = list(pool.map(test, group))
            valid = [(g, ar) for g, (_, ar) in zip(group, scans) if ar is not None]
            if valid:
                metrics = (
                    gpus.score([ar for g, ar in valid]) if gpus else [None] * len(valid)
                )
                for (g, ar), stats in zip(valid, metrics):
                    q = quality(ar, None, [], True, stats)
                    winners.append((q[0], g))
        return sorted(winners)

    missing = mdat.end - len(x)
    anchors = []
    last = 0
    groups = []
    for s in samples:
        if s.kind != "video":
            if not groups:
                raise RepairError("AVC with leading audio is unsupported")
            groups[-1][1].append(s)
            continue
        k = x.rfind(
            struct.pack(">I", s.size - 4),
            max(mdat.body, s.pos - missing),
            s.pos - last + 4,
        )
        if k < 0 or x[k + 4] & 31 not in (1, 5):
            raise RepairError(
                f"AVC sample {s.index + 1} is not a single supported slice"
            )
        last = s.pos - k
        anchors.append(last)
        groups.append((s, []))
    anchors.append(missing)
    checkpoint = outdir / ("avc-" + report["input_sha256"] + ".json")
    saved = json.loads(checkpoint.read_bytes()) if checkpoint.exists() else {}
    payload = bytearray(x[: mdat.body])
    flags = []
    damaged = 0
    lib.av_log_set_callback(callback)
    try:
        with ThreadPoolExecutor(max_workers=workers, initializer=init) as pool:
            for i, (s, audios) in enumerate(groups):
                pct = 10 + 75 * i / len(groups)
                audio, end, _ = audio_segment(
                    x, audios, anchors[i], anchors[i + 1], aac, mode
                )
                original = x[s.pos + 4 - anchors[i] : s.pos + s.size - end]
                k = end - anchors[i]
                key = str(i)
                if k:
                    damaged += 1
                    if key not in saved:
                        emit(
                            "AVC search", pct, f"Checking sample {i + 1}/{len(groups)}"
                        )
                        # At a frame number wrap a B slice can lack all standalone
                        # references. Probe a nonzero frame number for scoring only.
                        data = original
                        trim = 16
                        options = solve(k)
                        if not options:
                            trim = 10
                            if (
                                original[0] & 31 == 1
                                and original[1] & 7 == 0
                                and original[2] & 0xC0 == 0
                            ):
                                data = (
                                    original[:2]
                                    + bytes([original[2] | 64])
                                    + original[3:]
                                )
                            options = solve(k)
                        if not options:
                            raise RepairError(
                                f"No valid AVC candidate at sample {i + 1}"
                            )
                        saved[key] = [options[0][1], len(options) > 1]
                        tmp = checkpoint.with_suffix(".tmp")
                        tmp.write_text(json.dumps(saved))
                        tmp.replace(checkpoint)
                    keys, uncertain = saved[key]
                    if uncertain:
                        flags.append(i + 1)
                    original = insert(original, keys)
                if len(original) + 4 != s.size:
                    raise RepairError("AVC length mismatch")
                payload.extend(struct.pack(">I", len(original)) + original)
                for a in audio:
                    payload.extend(a)
    finally:
        lib.av_log_set_callback(C.cast(lib.av_log_default_callback, CB))
        lib.av_log_set_level(-8)
    report.update(
        search_backend="AVC syntax and spatial scoring",
        candidates=counter[0],
        decoder_warnings=[],
        visual_flags=flags,
        video_samples=len(groups),
        damaged_video_samples=damaged,
        aac_samples_validated=len(samples) - len(groups),
    )
    return bytes(payload)
