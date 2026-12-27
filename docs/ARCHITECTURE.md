# FTP Repair Studio

## Architecture and workflow guide

This guide describes the Windows application that starts with `START.cmd`, scans the local `input` folder, repairs supported H.264 and HEVC files, and produces recovery outputs and queue reports.

The application is local-only. The browser interface listens on `127.0.0.1`, and the command window remains the main progress log.

## 1. System model

The application has five cooperating layers.

```mermaid
flowchart LR
    A[START.cmd\nruntime checks and launch] --> B[server.py\nlocal HTTP server]
    B --> C[input scanner\nMP4 MOV M4V]
    C --> D[(JOBS queue\njob.json history)]
    D --> E[worker loop\nqueue state and retries]
    E --> F[engine.py\nrepair and validation]
    F --> G[mp4_index.py\ncontainer and sample tables]
    F --> H[avc_repair.py\nH.264 reconstruction]
    F --> I[dual_score.py and cuda_score.py\nCPU Intel OpenCL NVIDIA CUDA scoring]
    F --> J[(job output\nrecovered playback report)]
    J --> K[native_files.py\nexport and NTFS timestamps]
    K --> L[(Queue/Exports)]
    D --> M[Browser UI\nstatus filters and controls]
    D --> N[Terminal\nlogs ETA and progress bar]
    D --> O[reports.py\nHTML PDF Excel]
    O --> P[(Reports/timestamped run)]
```

`START.cmd` creates `input`, selects the bundled MSYS2 Python runtime, sets the native DLL path, and launches the server with ten worker threads. The server loads saved queue history before accepting browser requests.

The worker count controls the number of worker threads. A memory-intensive reconstruction is protected by `REPAIR_SLOT`, so deep repairs do not overload the machine. A hybrid playback encoder can release that slot after the recovered video is ready, allowing another repair to make progress while the copy is encoded.

## 2. Filesystem and data model

The app keeps user files beside the launcher.

```mermaid
flowchart TB
    Root[Application folder]
    Root --> Start[START.cmd]
    Root --> Input[input/\nsource files waiting for a launch]
    Root --> Queue[Queue/]
    Root --> Reports[Reports/\nqueue report runs]
    Queue --> Job[<job id>/]
    Job --> JInput[input/<safe filename>\nprivate working copy]
    Job --> JOutput[output/]
    JOutput --> Recovered[recovered.mp4]
    JOutput --> Playback[playback.mp4]
    JOutput --> Json[report.json]
    Job --> Meta[job.json\nstatus settings timing log]
    Queue --> Exports[Exports/\nverified native exports]
```

Each job is represented in memory by a dictionary and persisted in `Queue/<job id>/job.json`. Important fields include:

| Field | Meaning |
| --- | --- |
| `id` | 32-character job identifier |
| `name` | Safe display and output name |
| `status` | `queued`, `running`, `verified`, `review`, `failed`, `paused`, or `cancelled` |
| `mode` | `balanced` or `deep` |
| `gpu` | Requested route such as `distributed-accurate`, `auto`, `hybrid`, or `cpu` |
| `current_backend` | Backend used by the current attempt |
| `attempts` | Acceleration routes already tried |
| `workers` | CPU thread setting passed to the repair engine |
| `progress` | Current engine progress from 0 to 100 |
| `report` | Decoder, visual scan, scoring, and recovery results |
| `duration_seconds` | Measured duration of the completed attempt |
| `input_key` | Name, size, and modification signature used to skip duplicate scans |
| `dates` | Original Windows creation and modification timestamps for native imports |

The application never overwrites the original file in `input`. It copies the source into the job folder before repair.

## 3. Launch and queue workflow

```mermaid
sequenceDiagram
    participant User
    participant Cmd as START.cmd
    participant Server as server.py
    participant Input as input folder
    participant Queue as Queue history
    participant UI as Browser UI

    User->>Cmd: Double-click launcher
    Cmd->>Cmd: Check Python, NumPy and FFmpeg
    Cmd->>Server: Start local server on port 8766
    Server->>Queue: Load job.json files
    Server->>Input: Scan supported files once
    Input-->>Server: File name, size, modified time
    Server->>Queue: Copy file and create queued job
    Server-->>UI: Jobs, hardware state and queue timing
    UI-->>User: Status filters, controls and ETA
```

The input scan is intentionally performed once per launcher start. Copy files into `input` before launching. A file is skipped when its case-insensitive name, size, and modification timestamp match an existing `input_key` in queue history.

## 4. Job state model

```mermaid
stateDiagram-v2
    [*] --> queued: imported
    queued --> running: worker starts
    queued --> paused: pause before start
    running --> paused: pause requested
    paused --> queued: continue
    running --> verified: decode and visual checks pass
    running --> review: decode works with warnings or visual flags
    running --> retrying: engine or accelerator failure
    retrying --> queued: another backend available
    retrying --> failed: no backend remains
    queued --> cancelled: cancel
    running --> cancelled: cancel and stop process
    verified --> queued: manual retry
    review --> queued: manual retry
    failed --> queued: manual retry
    cancelled --> queued: manual retry
    verified --> [*]
    review --> [*]
    failed --> [*]
    cancelled --> [*]
```

A successful decode is not automatically a clean visual result. A job becomes `review` when the decoder reports warnings, the visual scan finds flags, or the visual scan is incomplete. The browser exposes those jobs separately from `Passed`.

## 5. Acceleration selection and automatic fallback

The saved default is Deep, Dual GPU Accuracy, and ten CPU threads. The acceleration dropdown can be changed in the UI. Clicking `Save for waiting files & future starts` stores the setting in `Queue/settings.json`.

```mermaid
flowchart TD
    Start[Job starts] --> Requested{Requested route}
    Requested -->|distributed-accurate| Accurate[Deep search\nCPU reference replay\nIntel and CUDA scoring when available]
    Requested -->|distributed| Fast[Distributed candidate scoring\nCPU plus available device planes]
    Requested -->|auto| Auto[Automatic CUDA or CPU scoring]
    Requested -->|hybrid| Hybrid[Repair plus QSV or NVENC playback route]
    Requested -->|cpu| CPU[CPU repair and CPU playback]
    Accurate --> Check{Engine exits cleanly\nand decode validates}
    Fast --> Check
    Auto --> Check
    Hybrid --> Check
    CPU --> Check
    Check -->|yes| Finish[Complete\nverified or review]
    Check -->|no and fallback enabled| Next[Try next safe backend\nDistributed then Auto then CPU]
    Check -->|no and fallback disabled| Failed[Failed]
    Next --> Check
```

The fallback list is bounded. It does not loop indefinitely. Each attempt gets a fresh output directory so a failed candidate cannot be mistaken for the next attempt's result. The terminal log and job details show the attempt sequence.

Hardware checks cover NVIDIA CUDA, NVIDIA NVENC, Intel OpenCL, and Intel Quick Sync. A device that fails its probe is marked unavailable. Device-level scoring errors are recorded in the recovery report and the remaining scoring path continues when possible.

## 6. Repair engine workflow

```mermaid
flowchart TD
    Read[Read job input copy] --> Inspect[Inspect MP4 atoms and sample tables]
    Inspect --> Damage{FTP ASCII damage or
container corruption detected?}
    Damage -->|no| Validate[Validate original payload]
    Damage -->|yes| Search[Search damaged H.264 samples]
    Search --> Score[Score candidates with selected CPU/GPU route]
    Score --> Replay[Reconstruct samples and replay GOP decisions]
    Replay --> RoundTrip[Round-trip container check]
    Validate --> Decode
    RoundTrip --> Decode[FFmpeg full decode validation]
    Decode --> Visual[Visible artifact and noise heuristic scan]
    Visual --> Percent[Compute recovery percentage]
    Percent --> Playback[Optional H.264 playback copy]
    Playback --> Report[Write report.json and emit Complete]
```

The recovery percentage is calculated as:

```text
recovery_percent = decoded_frames / expected_frames * 100
```

It measures frame coverage against the MP4 sample count. It is a useful repair signal, but it does not prove that every byte matches the original or that every visible editing effect is corruption.

The visual scan reports flags and incomplete scans. An intentional blur or other editing effect may remain because the tool is designed to correct corruption signals, not remove creative edits.

### Candidate scan in detail

FTP ASCII conversion can turn an original line-feed byte into a two-byte carriage-return and line-feed sequence. After the extra carriage returns are removed, the remaining ambiguity is the position of the missing carriage returns. The candidate scan tests possible positions that restore the declared MP4 sample sizes.

```mermaid
flowchart TD
    Sample[Damaged video sample] --> LF[Find LF bytes]
    LF --> Required[Keep LF already preceded by CR]
    LF --> Optional[Collect LF without a preceding CR]
    Required --> Missing[Calculate missing CR count from sample sizes]
    Optional --> Missing
    Missing --> Count{How many combinations?}
    Count -->|small| Exhaustive[Test every valid insertion combination]
    Count -->|large| Beam[Prefix and beam search\nkeep strongest partial hypotheses]
    Exhaustive --> Decode[Decode each candidate]
    Beam --> Decode
    Decode --> Metrics[Score temporal, spatial, chroma,\npartial-prefix and decoder error metrics]
    Metrics --> GPU[Optional Intel and CUDA batch scoring]
    GPU --> Shortlist[Rank candidates]
    Shortlist --> Replay[Replay shortlisted candidates\nwith preceding reference frames]
    Replay --> Winner[Select lowest valid score]
    Winner --> Noise[Check packet tail and visible noise risk]
    Noise --> Save[Save frame decision checkpoint]
```

For each damaged HEVC frame, the engine does the following.

1. It uses the MP4 sample table to determine how many bytes the repaired sample must contain.
2. It identifies newline positions that could accept a missing carriage return. Positions already containing `CR LF` are required and are always included.
3. It calculates the number of valid combinations using a binomial count.
4. It inserts candidate carriage returns and decodes each candidate with an isolated native decoder context.
5. It scores decoded planes using temporal continuity, spatial coherence, chroma noise, green or uninitialized regions, edge roughness, and decoder errors.
6. It replays a shortlist against the preceding reference pictures for inter frames. This prevents a candidate from appearing good only because it was decoded without the correct GOP history.
7. It chooses the lowest valid score, checks whether the packet tail was consumed, and saves the decision in a checkpoint file.

The search budgets are bounded by mode. Balanced mode directly scans combinations up to 900 before switching to a beam search. Deep mode directly scans up to 5,000, then uses beam search and can expand through all combinations up to 220,000 when the result remains uncertain. Deep Dual GPU Accuracy can scan all combinations up to 220,000 immediately and uses a larger replay shortlist. Larger searches are pruned to keep memory and runtime bounded.

The beam search keeps the strongest partial insertion sets. Deep mode keeps more hypotheses and has additional refinement for three-byte ambiguity. A later reference replay decides between candidates that had similar standalone scores.

For AVC/H.264, `avc_repair.py` uses the same insertion-position idea with an AVC native decoder. Candidates are tested in batches of 80. Searches up to 220,000 combinations can be exhaustive. Larger searches use a beam of 24 partial hypotheses before spatial scoring selects the winner.

Distributed scoring does not split one candidate across unrelated repairs. It batches decoded candidate planes and sends metric work to the available Intel OpenCL and NVIDIA CUDA devices. The CPU remains the reference path and receives work when a device is unavailable or reports an error.

The scan avoids evaluating the same insertion set twice during beam refinement. GPU-enabled scans also use a larger bounded decode batch, which keeps the accelerator fed while the next candidate batch is decoded. CPU-only scans use a smaller batch to limit native decoder memory. These optimizations change scheduling and duplicate work, not the scoring rules or the accuracy-mode search limits.

The selected candidate is still provisional until the rebuilt MP4 passes round-trip checks, full FFmpeg decoding, and the visual artifact scan. The candidate score cannot prove byte identity because several byte placements may decode to visually similar content. An original checksum or known-good source is required for that proof.

Frame decisions are checkpointed in the job output folder. After an interrupted launch, the engine still decodes from the first frame to rebuild reference pictures, but it reuses saved candidate decisions instead of repeating those candidate scans. A compatible checkpoint can also be reused after changing between CPU, Intel, and NVIDIA scoring routes. The terminal reports the checkpoint file and saved decision count when this happens.

New checkpoint records also mark noise validation as complete, so a resumed frame does not repeat the expensive block-corruption scan.

## 7. ETA and terminal progress

```mermaid
flowchart LR
    Events[Job progress events] --> Measure[Record progress and duration]
    Measure --> Done[Completed duration samples]
    Measure --> Active[Live running progress]
    Done --> Average[Average completed job duration]
    Active --> Remaining[Estimate active job remainder]
    Average --> QueueETA[Queue ETA]
    Remaining --> QueueETA
    QueueETA --> Browser[Browser banner]
    QueueETA --> Terminal[tqdm-style terminal bar]
```

The estimate uses the average duration of completed jobs. For a running job it estimates the remaining time from elapsed time and current progress. Queued jobs use the completed-job average. With no timing sample yet, the UI displays `calculating`.

The terminal bar is dependency-free and follows the familiar tqdm layout. It refreshes in place so the command window stays readable on machines that do not have the optional `tqdm` package installed.

## 8. Reports

When input scanning is complete and every job reaches a terminal state, `reports.py` creates a timestamped directory under `Reports`.

```mermaid
flowchart TD
    TerminalJobs[All jobs terminal] --> Snapshot[Snapshot job statuses and reports]
    Snapshot --> HTML[Recovery.html\nstatus filter buttons]
    Snapshot --> XLSX[Recovery.xlsx\nstyled sheet and column filters]
    Snapshot --> BrowserPDF[Edge or Chrome headless print]
    BrowserPDF --> PDF[Recovery.pdf]
    HTML --> User[Browser report links]
    XLSX --> User
    PDF --> User
```

The report includes file name, status, recovery percentage, decoded and expected frames, visual flags, repair mode, CPU thread count, acceleration attempts, warnings, and exports. HTML has status filters. Excel has a frozen header and an autofilter. PDF uses the same HTML content and print styles. If a supported browser is unavailable, the HTML remains available for manual printing.

## 9. Timestamp preservation

For files imported through the native Windows picker or the `input` folder, the application captures the original Windows creation and modification timestamps. It applies those timestamps to verified local MP4 exports in `Queue/Exports`.

Browser drag-and-drop uploads provide the browser's modified timestamp when available. Windows native browsing is the preferred path when exact creation and modification dates matter.

## 10. Browser controls and API surface

The browser is served only on loopback. State-changing requests require the per-session repair token.

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Browser application |
| `GET /api/jobs` | Jobs, hardware state, settings, scan errors, and ETA |
| `POST /api/pick` | Native Windows file picker import |
| `POST /api/upload` | Browser upload fallback |
| `POST /api/settings` | Save acceleration, thread, playback, and fallback settings |
| `POST /api/jobs/clear` | Remove queue working files and cache |
| `POST /api/jobs/<id>/pause` | Pause a queued or running job |
| `POST /api/jobs/<id>/continue` | Continue a paused job |
| `POST /api/jobs/<id>/retry` | Start a fresh deep repair attempt |
| `POST /api/jobs/<id>/cancel` | Cancel a job |
| `GET /reports/<run>/Recovery.html` | Filterable HTML report |
| `GET /reports/<run>/Recovery.xlsx` | Excel report |
| `GET /reports/<run>/Recovery.pdf` | PDF report when browser printing succeeds |

## 11. Operational sequence

1. Copy videos into `input`.
2. Double-click `START.cmd` and keep the terminal open.
3. Watch the browser queue and terminal ETA.
4. Use the status buttons to focus on failed, processing, queued, or review jobs.
5. Change acceleration or thread count and save it for waiting jobs when needed.
6. Wait for `Queue reports ready` before closing the launcher.
7. Open the latest folder in `Reports` for HTML, PDF, and Excel.
8. Collect verified native exports from `Queue/Exports`.
9. Move completed originals out of `input` if they should not be considered on the next launch.

## 12. Important limitations

- Recovery is best effort. A 100% frame recovery percentage does not establish byte-identical recovery.
- A job with visual flags stays in `Needs review` even when decoding succeeds.
- The input scanner runs once per launcher start. It is not a continuous folder watcher.
- A paused or failed job retains its working data until it is removed or the queue is cleared.
- Deep reconstruction is memory-intensive and is intentionally serialized by the repair slot.
- Reports contain retained queue history until the queue data is cleared.
