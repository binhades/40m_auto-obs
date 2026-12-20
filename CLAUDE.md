# FAST 40m Core Array — Automated Observation System

Scripts for unattended radio-astronomy observations on the FAST 40m telescope's
Core Array (4 antennas). This repo is the *source of truth*; running copies live
on three servers (see Deployment). The user moves the newest server versions
into this folder by hand before asking for changes — the repo may briefly lag
or lead what's deployed.

## Topology (not in code comments anywhere)

```
atlas  (obs@atlas)     nginx :443 — the ONLY port open in firewalld; TLS here.
                       Backends bind 127.0.0.1:
                       /scheduler/  → obs_scheduler.py  127.0.0.1:8080
                       /uploader/   → obs_uploader.py   127.0.0.1:8081
                       /controller/ → obs_controller.py 127.0.0.1:8082
                                       → run_auto_obs.py driver
                       /monitor/    → obs_monitor.py    127.0.0.1:8083
                                       (24/7 poller)
                       also: run_auto_obs.sh (terminal driver, still in use)
a01    (obs@ / bliu@)  run_data_recorder.sh — workers for CA01 + CA02
a02    (obs@ / bliu@)  run_data_recorder.sh — workers for CA03 + CA04
```

- Driver → worker is `ssh <host> run_data_recorder.sh ...`; receivers
  (`mbspec`, `specrecv`/`specrecv2`, `bbrec`) live in `~/scripts` on a01/a02.
- Antenna→worker-host and antenna→ROACH maps are in `obs_utils.py`.
- ROACH2 boards: KATCP on port 7147. Register `arm`: 0=disarmed, 3=fired.
  Boards are 2013 bitfiles (`memcpy-88-g38ad77a-dirty`, rcs_id "mb4k");
  destination IPs are hardcoded in the bitfile — multicast failures are
  almost always link/SFP/cable, never configurable from software.
- Multicast streams: .1/.2 = pulsar, .3/.4 = spec/baseband (`MC_MAP` in
  `run_data_recorder.sh`). Receivers bind a per-host local IP, port 12345.

## Why the recorder watchdog exists (incident history)

Receivers are quota-driven with **no internal timeout** — they wait forever
for multicast data. In 2026-08 a dead 10GbE link left a `bbrec` running 4 days
(24 MB of zero-rate log), blocking all later tasks. `run_data_recorder.sh`
v0.1.8 adds: SIGHUP trap (SSH drop), NO-DATA kill at T0+45s (log shows zero
received bytes), hard kill at T0+duration+60s. Healthy baseband ≈ 2.0 GB/s.
The CA02/CA03 failures that prompted all this were **hardware** — 6/8 10GbE
ports down on r2171, same on r2172 — not script bugs.

**Late-start false kills fixed in v0.1.10 (2026-09-15)**: the NO-DATA
deadline used to be absolute T0+45s — a worker launched after T0 (engine
RUN pressed mid-task) inherited a deadline already in the past and all its
receivers were killed seconds after launch with a misleading "multicast
link down?" (4U_0614+091, engine RUN at 08:21 for a 07:10 slot). The
deadline is now `launch+45s` when the worker starts after T0; on-time
starts keep T0+45s. HARD TIMEOUT stays absolute (T0+duration+60s) — the
task ends at the scheduled instant regardless of a late start.

**Late RUN = the already-started task records NOTHING, and its row ends
DONE, not ERROR (2026-09-15 NGC6093, 4U_0614+091):** the driver's trigger
loop (run_auto_obs.py ~327-344) fires only when it reaches T0−0.5s; if
RUN happens after T0 it logs `Trigger LATE by ...Ns` and breaks WITHOUT
firing (a late PPS-aligned trigger would mis-stamp data). Unfired boards
stream nothing → the NO-DATA watchdog kills the receivers at launch+45s
(correct kill, not a false one) → driver logs `Task N ERROR: worker ...
exited early` mid-task (row goes red), holds the slot to the scheduled
end, then logs `Task N: Finished.` → last-line-wins flips the row to
DONE. **DONE with worker-exit notes is an empty observation** — since
driver v0.2.6 the CSV status column says so directly (EMPTY/PARTIAL;
the GUI row still ends green DONE, the CSV is the ground truth).

A second death mode (2026-09-01 onward, every PSR task): receivers die
mid-task with `no more storage pool!` — the receiver's internal buffer pool
starves when the NFS `/data7` write path stalls (write rate → 0 while
receiving continues, free pool drains, `.partial` file left behind). PSR/Spec
data goes to `DATA3=/data7` (NFS), NOT `/disk`. The py driver's disk
pre-check follows the backend write path since v0.2.7 (baseband →
`/disk`, PSR/Spec → `/data7`, >95% → SKIPPED with
`Disk Full on <host>:<mount>`; bash driver still checks only /disk —
moot, it refuses v0.2 files) — before that, a 96%-full a02 `/disk`
(2026-09-21) skipped every FITS task on CA03/CA04 even though FITS
never writes there. `df` still can't see a write stall.
**Root cause quantified 2026-09-12**: `run_specrecv()` hardcoded
`subints_per_file=8192` → every PSR `.fits` was 129 GiB (Stokes) / 66 GiB
(2-Pols) — a 55-min task wrote ~1 TiB per antenna (~4 TiB/task) onto the NFS
pool, guaranteeing stalls. Recorder v0.1.9 writes per-mode
**128 (Stokes) / 256 (2-Pols) ≈ 2.17 GB per file** (specrecv2 rows are
exactly 2× specrecv rows: FITS NAXIS1 16,941,132 vs 8,486,988 B, NPOL 4 vs 2,
NBITS 8 — verified on real a01 data; the `_NNNN` 4-digit counter allows
~17.8 h / ~35.6 h tasks at 50 µs). The same v0.1.9 change moved ALL
specrecv/mbspec instrument constants (ntaps=4, log2nchan=20, nbatch,
subints_per_file, FITS 1250/500) into script-local variables — the worker
CLI became `--spec_acc <nacc>` / `--psr_acc <acc>` (single values; was
4-field `--spec_params` / `--psr_params`). **Driver and recorder must deploy
together**: an old driver's 4-field value landing in the new recorder's
`--spec_acc` slot would be read as nacc=4 — silently wrong quota, truncated
scans.
Driver v0.2.1 polls worker liveness every 10 s during the observe phase and
logs `Task N ERROR: worker on {host} exited early (rc=...)` + a 5-line tail
of the worker's `active_*_ant.log` when a worker dies early. The 2026-09-08
`line 329: syntax error near 'done'` in driver logs was NOT a script bug —
scp-overwriting `run_data_recorder.sh` while workers were live corrupted
bash's incremental read (bash resumes at a stale fd offset in the new
content; error cites a phantom line number). Never overwrite the recorder on
a01/a02 while workers run — deploy between tasks, or scp to a temp name and
`mv` (rename is atomic; a running instance keeps its fd).

## Operating rules

- **Never run both drivers simultaneously** — the flock makes it
  structurally impossible now (py driver v0.2.2 and bash driver v0.2.9 both
  take an exclusive `flock` on `~/schedule/.driver.lock` for their whole
  lifetime; a second driver — py or bash, GUI- or terminal-launched — exits
  2 with an `fuser` diagnostic instead of starting). This closes the
  2026-09-08/09 incident class (both actually ran at once for a full day;
  the bash session's board writes clobbered the Python engine's T−20s
  configs). Don't remove either lock block unless both go. GUI ABORT is
  pid-directed (killpg on the launched process, else the filtered
  `pgrep -a -f run_auto_obs` PIDs) — never pattern-kill again.
- ROACH board config belongs in the T−20s window only. The bash driver
  (≤v0.2.7) configured acc_len/cal at **task-iteration start** — hours before
  T0 for late tasks — so launching a session mid-observation stomped the live
  task's registers (2026-09-08 17:13:17: three running 200µs drift scans
  silently became 50µs for their last ~9.7 h; caught by the ROACH monitor's
  acc_len timeline). Fixed in v0.2.8: config now runs right after the wait,
  and `kwrite` checks `!wordwrite ok` replies instead of discarding them.
- Driver choice: `run_auto_obs.py` is required by the GUI and the only one
  that runs time-overlapping antenna-disjoint schedules concurrently
  (bash driver serializes and would skip the later task). `run_auto_obs.sh`
  is the manual terminal fallback; it has the JSON version check.
- **bbrec has no `-w` flag** (verified `-h`: only -m/-d/-t/-f/-l/-h). Watch
  for invented flags — one was accidentally added and caught here before.
- The GUI's status table is driven by regex over the driver's log lines.
  Those line formats are a contract (N is the task uid — see Live queue):
  `--- Task N: ... Started ---`, `Task N: Finished`,
  `Task N ERROR:`/`ABORTED:`/`: CANCELLED.`, and the
  `Loaded N tasks. Engine Start` banner (resets the table). Don't reword
  them in the driver without updating `LogReader` in `obs_controller.py`.
  Anything that must NOT show in the status table uses the lowercase
  `task <uid>` / `[QUEUE]` / `[VALIDATION]` prefixes.
- Driver logs to `~/log/active_driver_session.log` (fixed name; previous
  session rotated to `driver_session_<session start time>.log` — the archive
  timestamp is read from the old file's first line, not the rotation time).
  GUI tails that file, so terminal-launched drivers appear in the GUI too.
- Deploy **order matters**: driver before GUI. New GUI + old driver = blind
  (nothing writes the active log). The uid log contract is joint: deploy
  run_auto_obs v0.2.2 and obs_controller v0.4.4 together (same as the
  earlier v0.2.1/v0.4.1 pairing). ABORT leaves the queue file intact — RUN
  relaunches and the engine resumes remaining tasks (past ones are skipped
  with `check_past=False` validation).
- Driver stdout goes to DEVNULL when GUI-launched; worker progress is only
  visible in `~/log/active_{spec,psr,bb}_<ant>.log` on a01/a02. Driver-side
  RoachController warnings route into the session log via `log_fn=log` — do
  not construct RoachControllers without it.

## Live task queue (since 2026-09-07)

`~/schedule/.active_queue.json` (hidden from `*.json` glob) is the interface:
**GUI is the only writer** (per-client staging state, but every commit is a
read→mutate→drop-finished→write merge under a module-level lock via
`commit_queue_change` — unique `tempfile.mkstemp` tmp + `os.replace`, so
multiple GUI users' edits compose instead of clobbering; each client also
re-syncs its table from disk when the file's (inode, mtime_ns) stamp changes),
**driver is the only reader** (polls inode+mtime each 1s tick). The
engine **stays alive until ABORT** — a drained queue is not an exit. On file
change the driver re-validates (`check_past=False`); an invalid file is
rejected with `[VALIDATION]` lines and the last-good task set is kept. Reconcile
rules: added task → spawns in its 30s window (already past → skipped); removed
pending task → `Task <uid>: CANCELLED.`; removed but in flight (board already
configured/armed) → never yanked, `[QUEUE] ... letting it finish.`. Task
identity is `uid_for(task)` in obs_utils: `<start_time digits>_<sanitized
source>`, `-2`/`-3` suffixes on duplicate (start, source) pairs. Terminal use
`run_auto_obs.py <file>` watches whatever file it's given.

## JSON data format (v0.2.1, since 2026-09-12; v0.2.0 since 2026-09-07)

- `version` stamps compare by **major.minor** everywhere (`get_major_minor`);
  the format bumped to v0.2.0 when `rfgain` (required, dB, 0.5-step,
  −11.5…+20.0) and `dgain` (required with PSR, 0–65535, int or `"0x…"` string;
  accepted-but-ignored without PSR) were added to the task schema, and to
  v0.2.1 for the optional `trigger_only` boolean (scheduler "None (trigger
  only)" backend, 2026-09-12): driver v0.2.3+ still configures+arms the
  ROACH boards at T−20s and fires the trigger at T0, but skips the worker
  disk pre-check and launches NO recorders on a01/a02, holding the
  antennas' slot until end_ts. Exclusive with spec/psr/baseband;
  cal_on/cal_off/rfgain still required (boards are still configured).
  Old stamps load fine (major.minor unchanged) and pre-v0.2.3 drivers
  reject the field fail-closed.
- `run_auto_obs.sh` deliberately stays at `SUPPORTED_DATA_VERSION="v0.1.0"`:
  it CRITICAL-ERRORs and refuses a v0.2 schedule. That's the safety design —
  the bash driver cannot apply gains, so it must not run v0.2 files. Remove
  this paragraph only if someone ports gain support to the bash driver.
- obs_uploader/obs_controller follow `obs_utils.DATA_VERSION` automatically.
- Free-text whitelist (v0.2.x hardening): `observer` must match
  `ID_PATTERN` `^[A-Za-z0-9._:+-]{1,64}$`, `source` `SOURCE_PATTERN`
  `^[A-Za-z0-9._+-]{1,64}$` ('+' needed for pulsar names like B0950+08) —
  these fields land on worker command lines (driver additionally
  `shlex.quote`s everything in `build_worker_cmd`).
- `project_id` is NOT free text (2026-09-15): `PROJECT_ID_PATTERN`
  `^[A-Z]{2}20[2-3][0-9]_[0-9]{2}$` — 2 uppercase letters + year 2020–2039
  + `_` + 2-digit serial, e.g. `CA2026_09` (verified against the live
  queue; rejects `P001`, `FRB2024`, `N2025_6`). Enforced everywhere through
  `verify_schedule`, so one pattern change covers scheduler, uploader,
  controller staging/adds, and the driver's queue-reload validation.

## Deployment

`./sync_scripts.sh` pushes: recorder → a01/a02; everything else → atlas.
Deployed state as of 2026-09-15 ~22:40 (md5-verified repo == atlas; the
20:3x push of controller v0.4.11 / scheduler v0.3.9 / utils
PROJECT_ID_PATTERN went live in that night's 21:48 sche+load+ctrl
restart — the user pressed ABORT first and did NOT press RUN again, so
the engine sat DOWN afterwards with the 00:10 task pending; NEVER run
sync_scripts.sh while recorder workers are live on a01/a02 — push changed
atlas files individually instead, as was done here): driver
v0.2.7 on disk (backend-aware disk pre-check — /disk for baseband,
/data7 for PSR/Spec; activates at the next RUN, since the engine loads
its copy at process start; v0.2.6 EMPTY/PARTIAL summary statuses are
live in the running engine) +
controller v0.4.14 (joint uid log contract — deploy together;
v0.4.9/v0.4.10: a task removed then re-added mid-session kept the red
ERROR its CANCELLED log line had set — v0.4.9 clears the stale status on
add, and v0.4.10 additionally downgrades ERROR→PENDING at render time for
any future-start task, because LogReader replays the active session from
the top on every page load and re-applies old CANCELLED/ERROR lines to
re-added uids;
v0.2.5: daily operator summary CSV `~/log/obs_summary_<YYYY-MM-DD>.csv` —
driver appends one row per task at its terminal state
(DONE/ERROR/CANCELLED/SKIPPED); day = scheduled-start day in Beijing time
(`start_time_cst[:10]`; start_time_cst is Beijing wall clock and atlas runs
CST, so files already split per Beijing calendar day — audited 2026-09-15);
NO rows for
past-skips, which re-fire on every engine restart; dry-run writes nothing;
v0.2.6: slot-end status is EMPTY when every launched worker died early
(nothing recorded — the late-RUN signature), PARTIAL when some did;
the controller toolbar has a date-select + refresh + Summary CSV download
button for these files;
v0.4.7: To-Be-Observed Queue table adds a Project column (project_id) as
column 2, after the uid `#` column — uid stays column 1;
v0.4.11: the Loaded File Review row has a `ui.upload` ("Load local
schedule") that pipes a browser-local .json straight into the staging
review (same verify_schedule flow as the file-select; clears the
file-select after, whose on_change now ignores a falsy value), and each
queue row has a download button (`dltask` slot emit, next to delete)
exporting `<uid>.json` = single-task schedule file `{"version", "schedule": [task]}`
(UI keys stripped) — round-trips into the upload control;
v0.4.12 fix: that upload originally read `await e.content.read()` —
NiceGUI 3.6.1's `UploadEventArguments` has NO `content` attribute, so
every upload toasted `Upload error: 'UploadEventArguments' object has
no attribute 'content'`. Real shape (read from the installed source,
`nicegui/elements/upload.py` + `upload_files.py` in the service venv):
`e.file` is a `FileUpload` dataclass (`.name`, `content_type`,
`await .read() -> bytes`, `.size()`). Copying gotcha: obs_uploader's
`handle_upload` guards BOTH shapes (`hasattr(e,'content')` /
`elif hasattr(e,'file')`) — on this install the content branch is DEAD
code; copy the branch that actually runs, not the first one
(verified end-to-end by curl-POSTing to a scratch NiceGUI app's upload
route; a NiceGUI client that never opens its websocket is pruned within
seconds, so the GET-for-client-id and the POST must run back-to-back);
v0.4.13: the staging upload calls `staging_upload.reset()` after every
read (q-uploader otherwise keeps each uploaded file listed below the
control forever — files aren't stored, content goes straight into
staging), and the staged file's name shows in a small mono label right
of the upload control (`staging_upload_name`, set in
stage_schedule_data, so the file-select path updates it too);
v0.4.14 fix — the 2026-09-19 502 incident: a 4-day-old ctrl process
(Sep 15 22:28 → Sep 19 18:59) hit a 3.0 GB cgroup peak (vs ~150 MB
fresh) and began accept-then-resetting new connections — nginx served
502s 14:23→18:51 while the process itself never died (clean stop).
Leak paths, both in RemoteLogReader (12 readers + 12 `ssh <host> tail
-F` subprocesses per page load): (a) readers whose client was deleted
without on_disconnect having stopped them kept pushing — the RuntimeError
was handled by pushing INTO the dead element, which re-raised and killed
the task with its ssh orphaned (`finally` only cancelled the flusher
task, never killed the process — `tail -F` never exits); pruned
never-connected page loads (flaky-network days) hit exactly this, since
on_disconnect never fired without a websocket; (b) on_disconnect
(v0.4.4 registration) is the WRONG hook anyway: NiceGUI 3.0+ fires it on
EVERY transient websocket drop — including drops the browser recovers
from — so blips stopped readers and froze the log tabs (users reload →
more page loads → more readers). v0.4.14: each reader registers
`ui_log.client.on_delete(stop)` — on_delete fires on ALL deletion paths
(departure after the reconnect window AND pruned never-connected
clients; verified delete() invokes delete_handlers in installed
client.py); pushes route through `_push` (RuntimeError = terminal:
stop loop + kill ssh); `finally` kills the ssh. Pgrep gotcha learned on
the way: `pgrep -f run_auto_obs` matches the CONTROLLER's own 1 s
polling pgrep child (driver_pids()) — an "engine running" answer needs
the exact `python3 .../run_auto_obs` cmdline or `fuser
~/schedule/.driver.lock`, not a bare pattern; and a safety check must
GATE the action (`&&`), not just print before a `;`;
v0.4.5 fix: queue-add validation uses check_past=False — the running
task's past start must not block mid-session adds; v0.4.6 fix: log-tab
scrolling — the Log element has native sticky-bottom and NO
`scrollToBottom` method (the old unawaited `run_method('scrollToBottom')`
was a client-side error 5×/s), pushes are batched at 0.25 s/25 lines so
wheel-up can win the re-snap race; restart pending a no-driver window:
ABORT → `sudo systemctl restart fast-obs-ctrl` → RUN),
bash driver v0.3.0, recorder v0.1.10 on a01/a02 (v0.1.9: 2GB PSR files +
--spec_acc/--psr_acc worker CLI — driver+recorder deployed together;
v0.1.10: late-start NO-DATA deadline = launch+45s),
utils DATA_VERSION v0.2.1
(trigger_only)
(+ ID/SOURCE whitelist patterns + PROJECT_ID_PATTERN), roach_tools v0.1.5,
scheduler v0.3.9 (per-client @ui.page; default Project ID CA2026_01 — P001
became invalid under the strict pattern), uploader v0.2.11 (1 MB upload
cap), monitor v0.2.4
(legend toggles persist: RMS/spec chart rebuilds re-inject the user's
legend.selected map captured via `chart:legendselectchanged` — the 5 s
refresh used to silently reset hidden curves; NiceGUI single-arg events
arrive UNWRAPPED: with `on(..., ['selected'])` the handler's `e.args` IS
`{'selected': {...}}`, not a 1-tuple — `e.args[0]` raises KeyError,
silently swallowed by NiceGUI's global handler, the v0.2.4 first cut's
failure mode; restart wipes the in-memory 12 h UI history),
nginx basic auth (htpasswd) + 5m body cap + index page auth fix. The
2026-09-10 hardening batch (shlex.quote + field whitelists, flock
dual-driver guard, pid-directed ABORT, server-side queue merge, 10-user
hardening) is fully deployed. Restart syntax:
`sudo systemctl restart fast-obs-{sche,load,ctrl,moni}` — plain
`systemctl restart` as obs hits polkit ("Interactive authentication
required"). Restart ONLY the services a change actually touches: sche/load
re-import obs_utils at start, so an obs_utils.py change needs those two
plus any service whose own code changed; the driver picks up new obs_utils
by itself at the next RUN (new process); the monitor reads only
antenna/board constants from obs_utils and does NOT need a restart for
validation changes. Controller restart only when no driver is running
(systemd cgroup kill would take the engine down). Monitor restart wipes
the in-memory 12 h UI history (JSONL unaffected).

### Network entry (as-built 2026-09-09)

nginx on atlas is the only network door: 443/tcp is the sole port in the
firewalld `work` zone; 8080–8083 are firewalled off and all four services
bind 127.0.0.1. `docs/nginx_fast-obs.conf` is the canonical copy of
`/etc/nginx/conf.d/fast-obs.conf` — edit the repo copy, then scp +
`sudo install -m 644 ... /etc/nginx/conf.d/fast-obs.conf` +
`sudo nginx -t` + `sudo systemctl reload nginx`. One-time setup already
done: self-signed pair `/etc/pki/tls/certs/atlas.crt` +
`/etc/pki/tls/private/atlas.key` (10 y, CN=atlas, SAN IP:10.128.3.39), and
SELinux `setsebool -P httpd_can_network_connect on` — without it nginx's
backend connects are silently denied while Enforcing. NiceGUI (3.6.1 live
in the service venv; same mechanism source-verified in 3.16) builds asset
and socket.io URLs from the `X-Forwarded-Prefix` request header — each
location strips its path prefix (trailing-slash `proxy_pass`) and sets
that header; verified end-to-end incl. socket.io handshake. Per-service
cert pairs (`~/observe/certs/*.{crt,key}`) must NOT be created behind the
proxy — a backend serving HTTPS would 502 nginx, which owns TLS.
Gotcha: atlas's shell exports
`http_proxy`/`https_proxy=socks5://10.128.3.20:1080`, so curl on atlas
silently tunnels even 127.0.0.1 requests through SOCKS and fails — use
`curl --noproxy '*'`.
**Basic auth (2026-09-10, live 2026-09-12):** the whole :443 vhost requires
htpasswd creds (`/etc/nginx/.htpasswd_fastobs`, bcrypt; setup + remote-proxy
chaining in docs/https_setup.md) — the controller drives the hardware,
anonymous LAN reach must not be enough. `client_max_body_size` is 5m
(uploader caps its own uploads at 1 MB anyway). nginx gotcha: `auth_basic`
runs in the access phase but `return` runs in the rewrite phase — a
`location` answered by `return` (the old inline index page) BYPASSES auth
(observed live 2026-09-12: index 200 while services 401'd); the index is now
a real file (`/usr/share/nginx/html/fastobs_index.html`, source
docs/fastobs_index.html) served via `try_files`. The bare `/scheduler`-style
308 redirects also bypass auth by the same mechanism — they leak only the
redirect target.
`update_version.sh` selects versioned files that aren't in this folder and
its selections are stale (v0.1.7 recorder / v0.1.5 py driver / v0.2.6 bash)
— do not trust it until updated.

## Schedule semantics

`verify_schedule()` in obs_utils.py rejects time-overlapping tasks that share
an antenna; back-to-back and disjoint-antenna overlaps are legal by design.
The collision check only runs after *all* schema errors are fixed — a task
with a bad mode/RA hides conflict checking for the whole schedule.

## ROACH2 monitor facts (register map recovered from roach2/ code)

- KATCP wire protocol reference: `katcp-0.9.3/` (vendored upstream package;
  escape table identical in 0.6.2 used by the 2013 era). Escaping covers ONLY
  `[\\ \0\n\r\x1b\t]` → `\X` selectors (plus `\@`=empty); `?read` reply is
  `!read ok <escaped-data>` — no offset field; arguments split on `[ \t]+`
  BEFORE unescaping (why escaped payloads never contain raw spaces).
  `RoachBoard._katcp_unescape` is bytes-level and spec-exact (differential-
  tested against core.py's tables); unknown/trailing escapes raise.
- **There is no RMS register.** RMS comes from an ADC time-domain snapshot:
  write 6 then 7 to `zdok0_ctrl` (arm w/ man_trig+man_valid), poll `zdok0_status`
  until bit31 clears (size = value & 0x7fffffff bytes), blob-read `zdok0_bram`
  via KATCP `?read` (escaped binary), signed bytes, groups of 4 alternating
  pol0/pol1 (mbc.py `split_snapshot`). Full scale ≈ 128 codes.
- Counters are double-read ~1.05 s apart inside each 60 s cycle: `pps_counter`
  (alive iff it increments) and `sys_clkcounter` (delta/elapsed = FPGA MHz,
  32-bit-wraparound-safe). `u0_acc_len`, `u0_bit_select` (4×2-bit packed),
  `u0_gain` (lo16=pol0, hi16=pol1), `noisecal_on/off(+_hipart)` (48-bit counts,
  /250e6 = s), `rf_fe_get` for rfgain/enabled.
- obs_monitor.py (atlas :8083, standalone service — survives controller
  restarts; binds 127.0.0.1 and is reached via nginx
  `https://atlas/monitor/` — see Deployment "Network entry"; cert
  auto-detect remains but the cert pair must NOT exist behind the proxy):
  poll cycles start on
  the exact minute (:00) via
  `seconds_to_next_minute`; poll_ts (history/point label) is captured at
  cycle START, before the gather. Per board (3 s timeout, concurrent;
  failures logged as ok=false lines, never silent gaps): health reads +
  spectra (`roach_tools.read_spectra` — arms `u0_x4_vacc_scope_{AA,BB}`
  with ctrl 4→5, blob-reads big-endian int32, caches raw arrays in the
  history point; a spectra failure never red-rows the health table). 12 h
  in-memory history (`HISTORY_WINDOW` deque, one point per minute carrying
  RMS + spectra arrays; a service restart clears it — JSONL log unaffected)
  feeds the RMS chart + spectra charts; spectra arrays are NEVER logged —
  JSONL poll records carry only `spec_ok`/`spec_n_ch` scalars. UI (budgeted
  for 1920x1080 no-scroll; section titles render inside the charts): one
  control row = time slider + board selector (radio, per-client).
  Slider max mirrors `len(HISTORY_WINDOW)` (refresh keeps it in step) —
  hardcoded 720 was the long-standing "slider does not work" bug: the
  in-memory window restarts empty, so after a restart every position
  beyond the stored points resolved to LIVE and drags did nothing
  (2026-09-09). Right edge = LIVE; other positions pin a minute by ts
  (deque shifts would drift an index pin; NiceGUI slider values arrive as
  floats — `int()` them before indexing the deque); pinned minute renders
  an amber markLine on the RMS chart and drives the spectra shown; aged-out
  pins reset to LIVE (server-side `slider.value = X` DOES fire
  on_value_change — `BindableProperty.__set__` fires the handler on any
  changed assignment); RMS x labels are HH:MM,
  no seconds. Spectra axes:
  left log2(P+1) 0–32, right log2(byte+1) 0–8, both labeled `2^{value}`
  (interval 8 / 2). + 1 s link watch on port 7147
  (transition-only `link_down`/`link_up` JSONL events = power-cut forensics).
  The watch uses ONE persistent `?watchdog` connection per board
  (`_LinkProbe`), NOT connect/close pings: every client close makes the
  board's kcs broadcast `received_end_of_file_from_<ip>` informs to all
  clients, and an inform landing mid-reply breaks line framing for the next
  read (spectra reads failed this way on 2026-09-09). `read_spectra` retries
  once on a fresh connection for the same reason.
  Log `~/log/roach_monitor_YYYYMMDD.log` (JSONL, daily rotation). Poller is
  module-level via `app.on_startup` — runs with zero browsers, never
  double-polls with two. Monitor board writes: `zdok0_ctrl` (RMS snapshot)
  and `u0_x4_vacc_scope_{AA,BB}_ctrl` (passive scope taps on the vacc
  output); observation registers — acc_len, gain, cal, `arm` — are never
  written (arm is write-only and never read).

## Deployed data files (edit on the server, not in code)

- `~/observe/rfgain_table.lst` on atlas: per-antenna RF-gain offsets (dB),
  `CA01, <pol0>, <pol1>` per line. **This is measured data, not code** — the
  repo ships zeros; real offsets get filled in on atlas. Loaded when each
  RoachController is created (every task's config window), so edits take
  effect at the next task without restarting anything.

## Testing notes (local machine)

- `nicegui` is not installed locally — `obs_controller.py` can only be
  py_compile'd or imported with a mocked `nicegui` module; real GUI testing
  happens on atlas at `https://atlas/controller/` (nginx proxy).
- `bbrec`/`mbspec`/`specrecv*` exist only on a01/a02 — check `-h` there,
  not locally.
- Running the drivers locally writes to local `~/log/` and (for real runs)
  touches live ROACH registers (acc_len/noisecal — harmless, `arm` is
  untouched). Clean up local `~/log` test artifacts; use `--dry-run`
  wherever possible.
