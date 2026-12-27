"""Local Windows selection and exact NTFS timestamps, in 100 ns ticks."""

from pathlib import Path
import ctypes as c
import os, shutil, subprocess, json

EPOCH = 116444736000000000


def file_times(path, apply=None):
    if os.name != "nt":
        if apply:
            os.utime(
                path, ns=(path.stat().st_atime_ns, (apply["modified"] - EPOCH) * 100)
            )
        return {"modified": path.stat().st_mtime_ns // 100 + EPOCH}
    kernel = c.WinDLL("kernel32", use_last_error=True)
    P = c.c_void_p
    create = kernel.CreateFileW
    create.restype = P
    create.argtypes = [c.c_wchar_p, c.c_uint, c.c_uint, P, c.c_uint, c.c_uint, P]
    h = create(str(path), 0x180 if apply else 0x80, 7, None, 3, 0, None)
    if h == P(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        handle = P(h)
        created = c.c_uint64()
        modified = c.c_uint64()
        if apply:
            created.value = apply.get("created", 0)
            modified.value = apply["modified"]
            if not kernel.SetFileTime(
                handle,
                c.byref(created) if created.value else None,
                None,
                c.byref(modified),
            ):
                raise c.WinError(c.get_last_error())
        if not kernel.GetFileTime(handle, c.byref(created), None, c.byref(modified)):
            raise c.WinError(c.get_last_error())
        result = {"created": created.value, "modified": modified.value}
        if apply and not all(result[k] == v for k, v in apply.items()):
            raise OSError("The filesystem rounded or rejected the original dates")
        return result
    finally:
        kernel.CloseHandle(P(h))


def pick_files():
    # Never accept source paths from an HTTP client. Only the local dialog
    # chooses files and no path is interpolated into PowerShell source.
    script = """
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    Add-Type -AssemblyName System.Windows.Forms
    $dialog = [Windows.Forms.OpenFileDialog]::new()
    $dialog.Multiselect = $true
    $dialog.Filter = 'Videos|*.mp4;*.mov;*.m4v'
    $dialog.Title = 'Choose videos to repair and retain original dates'
    if ($dialog.ShowDialog() -eq 'OK') {
        ConvertTo-Json -InputObject @($dialog.FileNames) -Compress
    }
    $dialog.Dispose()
    """
    ps = (
        Path(os.environ["SystemRoot"])
        / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    result = subprocess.run(
        [str(ps), "-NoProfile", "-STA", "-Command", script],
        creationflags=subprocess.CREATE_NO_WINDOW,
        capture_output=True,
        encoding="utf-8-sig",
        errors="replace",
        check=True,
    )
    return [Path(p) for p in json.loads(result.stdout.strip() or "[]")]


def export_video(source, directory, name, dates):
    directory.mkdir(exist_ok=True, parents=True)
    for index in range(10000):
        target = directory / (name if not index else f"{Path(name).stem} ({index}).mp4")
        try:
            output = target.open("xb")
        except FileExistsError:
            continue
        try:
            with output, source.open("rb") as stream:
                shutil.copyfileobj(stream, output, 1024 * 1024)
            if dates:
                file_times(target, dates)
            return target.name
        except Exception:
            target.unlink(missing_ok=True)
            raise
    raise OSError("No available export filename")


def archive_file(z, path, name):
    """Write NTFS times in addition to the legacy two-second ZIP timestamp."""
    import zipfile, struct

    meta = zipfile.ZipInfo.from_file(path, arcname=name, strict_timestamps=False)
    times = file_times(path)
    if "created" in times:
        access = EPOCH + path.stat().st_atime_ns // 100
        meta.extra = struct.pack(
            "<HHIHHQQQ", 10, 32, 0, 1, 24, times["modified"], access, times["created"]
        )
    with (
        path.open("rb") as src,
        z.open(meta, "w", force_zip64=meta.file_size >= zipfile.ZIP64_LIMIT) as dest,
    ):
        shutil.copyfileobj(src, dest, 1024 * 1024)
