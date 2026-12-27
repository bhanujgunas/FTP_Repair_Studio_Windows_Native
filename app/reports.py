"""Offline queue summaries. Only the optional PDF renderer needs a browser."""

from html import escape
from pathlib import Path
import os, re, subprocess, tempfile, zipfile

LABELS = dict(
    verified="Passed", review="Needs review", failed="Failed", cancelled="Cancelled"
)
HEAD = [
    "File",
    "Status",
    "Recovery",
    "Decoded",
    "Expected",
    "Flagged frames",
    "Mode",
    "Threads",
    "Acceleration attempts",
    "Result",
    "Exports",
]


def record(j):
    r = j.get("report") or {}
    notes = [j.get("message", ""), j.get("export_error", "")]
    if r.get("screening_incomplete"):
        notes.append("Visual check incomplete")
    if r.get("decoder_warnings"):
        notes.append("Decoder warnings")
    if r.get("cuda_error") or r.get("scoring_errors"):
        notes.append("GPU warning — see job details")
    return [
        j["name"],
        LABELS[j["status"]],
        r.get("recovery_percent"),
        r.get("decoded_frames"),
        r.get("expected_frames"),
        len(r["visual_flags"])
        if r.get("screened_frames") is not None and not r.get("screening_incomplete")
        else None,
        j.get("mode"),
        j.get("workers"),
        " → ".join(j.get("attempts", [])) or None,
        " · ".join(filter(None, notes)),
        ", ".join(j.get("exports", [])),
    ]


def workbook(path, rows):
    # A single filterable sheet. Inline text keeps filenames literal even if they start with '='.
    base = "http://schemas.openxmlformats.org/"
    main = base + "spreadsheetml/2006/main"
    rel = base + "officeDocument/2006/relationships"
    pkg = base + "package/2006/"

    def links(items):
        return (
            f'<Relationships xmlns="{pkg}relationships">'
            + "".join(
                f'<Relationship Id="rId{i}" Type="{rel}/{kind}" Target="{target}"/>'
                for i, (kind, target) in enumerate(items, 1)
            )
            + "</Relationships>"
        )

    def cell(v, i, n):
        ref = chr(65 + i) + str(n)
        if isinstance(v, (int, float)):
            style = 2 if i == 2 else 0
            return f'<c r="{ref}" s="{style}"><v>{v / 100 if i == 2 else v}</v></c>'
        t = escape(re.sub(r"[\x00-\x1f]", " ", str(v or ""))[:32767])
        return f'<c r="{ref}" s="{int(n == 1)}" t="inlineStr"><is><t>{t}</t></is></c>'

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml."
        z.writestr(
            "[Content_Types].xml",
            f'<Types xmlns="{pkg}content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="{mime}sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="{mime}styles+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="{mime}worksheet+xml"/></Types>',
        )
        z.writestr("_rels/.rels", links([("officeDocument", "xl/workbook.xml")]))
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            links([("worksheet", "worksheets/sheet1.xml"), ("styles", "styles.xml")]),
        )
        z.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets><sheet name="Recovery" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        z.writestr(
            "xl/styles.xml",
            f"""<styleSheet xmlns="{main}"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font></fonts>
        <fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF154258"/></patternFill></fill></fills>
        <borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
        <cellXfs count="3"><xf xfId="0" numFmtId="0" fontId="0" fillId="0" borderId="0" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf><xf xfId="0" numFmtId="0" fontId="1" fillId="2" borderId="0" applyFill="1" applyFont="1"/><xf xfId="0" numFmtId="10" fontId="0" fillId="0" borderId="0" applyNumberFormat="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>""",
        )
        cols = "".join(
            f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
            for i, w in enumerate([39, 19, 16, 14, 14, 21, 15, 13, 44, 58, 65], 1)
        )
        data = "".join(
            f'<row r="{n}" ht="{26 if n == 1 else 52}" customHeight="1">'
            + "".join(cell(v, i, n) for i, v in enumerate(row))
            + "</row>"
            for n, row in enumerate([HEAD, *rows], 1)
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{main}"><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols>{cols}</cols><sheetData>{data}</sheetData><autoFilter ref="A1:K{len(rows) + 1}"/></worksheet>',
        )


def generate(folder, jobs, stamp):
    folder.mkdir(parents=True)
    rows = [record(j) for j in jobs]
    buttons = "".join(
        f'<button data-filter="{s}" aria-pressed="{str(s == "All").lower()}">{s} · {sum(s == "All" or row[1] == s for row in rows)}</button>'
        for s in ["All", *LABELS.values()]
    )
    table = ""
    for row in rows:
        (
            name,
            status,
            pct,
            decoded,
            expected,
            flags,
            mode,
            workers,
            attempts,
            result,
            exports,
        ) = row
        values = [
            name,
            status,
            f"{pct}%" if pct != None else "—",
            f"{decoded if decoded != None else '—'} / {expected or '—'}",
            flags,
            f"{mode} · {workers} threads" if workers else None,
            attempts,
            result,
        ]
        table += (
            f'<tr data-state="{status}">'
            + "".join(
                "<td>" + escape(str(v if v != None else "—")) + "</td>" for v in values
            )
            + "</tr>"
        )
    html = folder / "Recovery.html"
    html.write_text(
        """<!doctype html><meta charset="utf-8"><title>Recovery report</title>
<style>body{font:15px Segoe UI,sans-serif;color:#163448;margin:4%}button{border:0;background:#edf3f6;padding:10px 14px;margin:0 6px 8px 0;border-radius:6px;cursor:pointer}button[aria-pressed=true],th{background:#154258;color:white}table{width:100%;border-collapse:collapse;text-align:left;font-size:90%}th,td{padding:9px;overflow-wrap:anywhere;border-bottom:1px solid #dae4ed}td:first-child{width:21%}td:last-child{width:24%}tr{break-inside:avoid}tr:nth-child(even){background:#f5f8fb}[data-state=Failed] td:nth-child(2){color:#ad2a22}[data-state=Passed] td:nth-child(2){color:#007458}
@page{size:A4 landscape;margin:12mm}@media print{body{margin:0;font-size:12px}*{print-color-adjust:exact}}</style>
<h1>FTP Repair Studio · Queue report</h1>"""
        + f"<p>{escape(stamp)} · Recovery measures decoded frames against expected frames. It does not prove visual accuracy. A dash means unavailable.</p>"
        + buttons
        + "<table><thead><tr>"
        + "".join(
            "<th>" + s + "</th>"
            for s in [
                "File",
                "Status",
                "Recovery",
                "Frames",
                "Flagged",
                "Repair",
                "Attempts",
                "Result",
            ]
        )
        + "</tr></thead><tbody>"
        + table
        + """</tbody></table>
<script>for(const b of document.querySelectorAll('button'))b.onclick=()=>{for(const x of document.querySelectorAll('button'))x.setAttribute('aria-pressed',x===b);for(const r of document.querySelectorAll('tbody tr'))r.hidden=b.dataset.filter!=='All'&&r.dataset.state!==b.dataset.filter}</script>""",
        encoding="utf8",
    )
    workbook(folder / "Recovery.xlsx", rows)
    pdf = folder / "Recovery.pdf"
    for base, exe in [
        ("ProgramFiles(x86)", "Microsoft/Edge/Application/msedge.exe"),
        ("ProgramFiles", "Google/Chrome/Application/chrome.exe"),
        ("ProgramFiles", "Microsoft/Edge/Application/msedge.exe"),
    ]:
        browser = Path(os.environ.get(base, "")) / exe
        if not browser.is_absolute() or not browser.is_file():
            continue
        try:
            with tempfile.TemporaryDirectory(
                dir=folder, ignore_cleanup_errors=True
            ) as profile:
                subprocess.run(
                    [
                        str(browser),
                        "--headless",
                        "--disable-gpu",
                        "--disable-background-networking",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--no-pdf-header-footer",
                        "--user-data-dir=" + profile,
                        "--print-to-pdf=" + str(pdf),
                        html.as_uri(),
                    ],
                    timeout=45,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if pdf.exists() and pdf.read_bytes().rstrip().endswith(b"%%EOF"):
                    return ""
        except (OSError, subprocess.TimeoutExpired):
            pass
    pdf.unlink(missing_ok=True)
    return "PDF unavailable. Open HTML and print to PDF using Edge or Chrome."
