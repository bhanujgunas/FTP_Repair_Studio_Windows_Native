"""Recover unindexed trailing HEVC packets in constant-rate, single-track MP4s."""

import struct
from engine import RepairError, boxes, child, tracks_from, u32, anchor_video


def require(condition):
    if not condition:
        raise RepairError("Cannot safely extend this MP4 index")


def extend(x):
    # Parse only the declared boxes. A trailing length-prefixed packet is
    # not itself an MP4 box and must never be interpreted as a new track.
    top = []
    for b in boxes(x):
        top.append(b)
        if b.tag == b"mdat":
            break
    require([t.tag for t in top] == [b"ftyp", b"moov", b"free", b"mdat"])
    _, moov, free, mdat = top
    require(mdat.end < len(x))
    tracks = tracks_from(x, moov)
    require(
        len(tracks) == 1
        and tracks[0].codec in (b"hvc1", b"hev1")
        and tracks[0].nlen == 4
    )
    samples = tracks[0].samples
    require(samples and samples[-1].pos + samples[-1].size == mdat.end)
    tr = child(x, moov, b"trak")
    md = child(x, tr, b"mdia")
    mi = child(x, md, b"minf")
    st = child(x, mi, b"stbl")
    require(
        all(
            b.tag in (b"stsd", b"stsz", b"stsc", b"stts", b"stss", b"co64", b"stco")
            for b in boxes(x, st.body, st.end)
        )
    )
    sizes = child(x, st, b"stsz")
    offsets = next(
        (b for b in boxes(x, st.body, st.end) if b.tag in (b"co64", b"stco")), None
    )
    require(offsets is not None)
    width = 8 if offsets.tag == b"co64" else 4
    timing = child(x, st, b"stts")
    chunks = child(x, st, b"stsc")
    n = len(samples)
    require(
        u32(x, timing.body + 4) == 1
        and u32(x, timing.body + 8) == n
        and u32(x, sizes.body + 4) == 0
    )
    require(
        u32(x, chunks.body + 4) == 1
        and u32(x, chunks.body + 12) == 1
        and u32(x, offsets.body + 4) == n
    )
    require(
        sizes.end == sizes.body + 12 + n * 4
        and offsets.end == offsets.body + 8 + n * width
    )
    last = anchor_video(x, samples, min(65536, mdat.end - mdat.body), mdat)[-1]
    start = last[1] + last[0].size

    def header(i):
        return (
            i >= mdat.body
            and i + 6 <= len(x)
            and x[i + 4 : i + 6] in (b"\x02\x01", b"\x00\x01")
            and 6 < u32(x, i) <= len(x) - i + 64
        )

    appended = []
    previous = last[1]
    off = mdat.end
    while True:
        hits = [i for i in range(start - 64, start + 1) if header(i)]
        require(len(hits) == 1)
        k = hits[0]
        size = u32(x, k) + 4
        require(k > previous)
        appended.append((off, size))
        previous = k
        off += size
        start = k + size
        if start >= len(x):
            require(start - len(x) <= min(64, size - 6))
            break
        require(len(appended) < 100000)
    delta = len(appended) * (4 + width)
    require(free.end - free.body >= delta and free.body - free.start == 8)
    z = bytearray(x)

    def put(i, value):
        struct.pack_into(">I", z, i, value)

    for b in (moov, tr, md, mi, st):
        require(b.body - b.start == 8)
        put(b.start, b.end - b.start + delta)
    mv = child(x, moov, b"mvhd")
    tk = child(x, tr, b"tkhd")
    mh = child(x, md, b"mdhd")
    require(all(x[b.body] == 0 for b in (mv, tk, mh)))
    rate = u32(x, mh.body + 12)
    ticks = u32(x, timing.body + 12)
    require(rate and ticks and u32(x, mh.body + 16) == ticks * n)
    count = n + len(appended)
    duration = round(count * ticks * u32(x, mv.body + 12) / rate)
    put(mv.body + 16, duration)
    put(tk.body + 20, duration)
    put(mh.body + 16, count * ticks)
    put(timing.body + 8, count)
    put(sizes.body + 8, count)
    put(offsets.body + 4, count)
    put(sizes.start, sizes.end - sizes.start + 4 * len(appended))
    put(offsets.start, offsets.end - offsets.start + width * len(appended))
    if mdat.body - mdat.start == 16:
        struct.pack_into(">Q", z, mdat.start + 8, off - mdat.start)
    else:
        put(mdat.start, off - mdat.start)
    put(free.start, free.end - free.start - delta)
    del z[free.body : free.body + delta]
    for at, extra in sorted(
        [
            (sizes.end, b"".join(size.to_bytes(4, "big") for _, size in appended)),
            (offsets.end, b"".join(pos.to_bytes(width, "big") for pos, _ in appended)),
        ],
        reverse=True,
    ):
        z[at:at] = extra
    require(len(z) == len(x) and z[mdat.body :] == x[mdat.body :])
    return bytes(z), len(appended), mdat.body
