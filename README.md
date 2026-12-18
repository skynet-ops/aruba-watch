# aruba-watch: 5 GHz rxf0ovfl collector and auto-remediation for Aruba Central APs

Works with **Classic Central** and **New Central** (HPE GreenLake). Pick the platform in Settings.
You can limit the analysis to specific **groups** (Classic) or **sites** (New Central).

Every 2 hours, aruba-watch reads the **rxf0ovfl** counter of the **5 GHz radio** on every AP in Aruba Central.
When the counter **keeps rising across consecutive samples**, it does three things:

1. runs a capture command set from the repository and stores the output,
2. reboots the AP through the Central API,
3. runs a post-reboot command set about 15 minutes later.

A dashboard colours each AP by its state.

### Detection: "deaf radio" signature (default)
Each check runs `show ap debug radio-info <radio>` and `show ap debug radio-stats <radio>` on the 5 GHz radio, in one session.
It then compares seven counters with the previous check. A radio **matches** the signature when **all** of these hold:

| Counter | Must |
|---|---|
| rxf0ovfl | increase (by at least `rxf0ovfl_min_increase`) |
| Rx Good Frames | not increase |
| Rx Frames Received | increase, and the whole increase is bad frames (Received = Good + Bad) |
| Rx Bad Frames | increase |
| Rx Total Data Frames Recvd | not increase |
| Rx Total Mgmt Frames Recvd | not increase |
| Tx Beacons Transmitted | keep increasing (the radio looks alive but receives nothing good) |

One match turns the AP amber (WATCH). `consecutive_matches` matches in a row (default 2) confirm it: the AP turns red (TRIGGERED), and the capture and reboot follow.
A busy AP whose rxf0ovfl rises while good traffic keeps flowing does **not** match.
The AP detail window shows each condition with its change, plus the per-check history of all seven counters.
To use the older rule instead, set `detection: rising`.

### Detection: rising (optional)
| Sample history (2 h apart) | Result |
|---|---|
| 50 → 100 → 150 → 200 | **TRIGGERED** (3 rises in a row): capture, reboot, post-check |
| 50 → 50 → 50 → 50 | **OK**: an old non-zero value that never moves is ignored |
| 50 → 53 → 53 | **WATCH** for one sample, then back to OK |
| 400 → 0 | Counter reset (reboot or clear): the streak goes back to 0 |

Only the *change* between samples matters. The absolute value never triggers an alert.

## Quick start

```bash
pip install -r requirements.txt
cp config.example.yaml config.yaml      # mode: mock -> fake APs, try the dashboard first
python app.py -c config.yaml            # http://localhost:8080  (admin / change-me)
```

Click **Poll now** a few times to simulate cycles. In mock mode some APs leak +50 per sample.

## Connecting to your Central tenant
**The easy way:** open the dashboard, go to the **Settings** tab, and paste in the API gateway URL, client ID, client secret, access token and refresh token.
Set Mode to `central` and click **Save & test connection**.
The test checks the login, how many APs are visible, and whether the rxf0ovfl show command exists in Central's command list.
Changes are written to `config.yaml` (the previous version is kept as `config.yaml.bak`) and take effect without a restart.
Secrets are never shown again in the browser: leave a secret field blank to keep the saved value.
Detection, reboot, e-mail and output-folder settings are on the same tab.

The manual way, by editing `config.yaml`:


1. In Central, go to **Organization > Platform Integration > REST API** and create an API client and token.
   Copy the API gateway URL, client ID, client secret, access token and refresh token into `config.yaml`, then set `mode: central`.
   Central rotates refresh tokens, so the latest pair is saved to `token.json`. Keep that file, and keep it private.
2. **Counter command (verified on a live New Central tenant, AOS 10.8, AP-735):** `rxf0ovfl` is printed by `show ap debug radio-info <radio>`, not by `radio-stats`.
   That is the default. The output is large (about 2 MB per AP), but only the counter is kept. On other models or firmware, confirm it once:
   **Confirm the counter command on one AP.** In Central, go to **Tools > Commands** (troubleshooting).
   Find the show command that prints `rxf0ovfl` on your firmware. It is usually under `show ap debug radio-stats <radio>`.
   Put that command in `command_template`. If the line format differs, adjust `regex`.
   The **Browse Central command catalog** button on the dashboard lists every command your tenant supports.
3. Leave `dry_run: true` for the first day. APs are still flagged and captured, and the log shows "would reboot", but nothing is rebooted.
   Once the red tiles match what you expect, set `dry_run: false`.

### How the 5 GHz radio is found
With `band: "5"`, each AP's radio list in Central (`/monitoring/v1/aps/{serial}`) is checked for its 5 GHz radio.
On most models that is radio 0, but some models number their radios differently.
If the lookup fails, the collector falls back to `radios: ["0"]`.

## New Central
1. In HPE GreenLake, go to **Manage Workspace > Personal API clients > Create personal API client** and select your Central instance.
   Copy the client ID and secret.
2. In the dashboard, open **Settings**, set Platform to `new`, then enter your cluster's API base URL (for example `https://us5.api.central.arubanetworks.com`), the client ID and the secret.
   Access tokens are requested automatically from GreenLake. There is no refresh token to look after.
3. Under **Target APs**, click **Choose sites…**, tick the sites and click **Save selection**.

New Central calls used:

| Purpose | Call |
|---|---|
| Access token | `POST https://sso.common.cloud.hpe.com/as/token.oauth2` (client credentials) |
| Sites (target picker) | `GET /network-monitoring/v1/sites-health` |
| APs per site | `GET /network-monitoring/v1/aps?filter=siteId eq '<id>'` |
| Radios / band | `GET /network-monitoring/v1/aps/{serial}/radios` |
| Show commands | `POST /network-troubleshooting/v1/aps/{serial}/showCommands`, then `GET .../showCommands/async-operations/{task-id}` (max 20 commands per request) |
| Reboot | `POST /network-troubleshooting/v1/aps/{serial}/reboot` |

New Central takes show commands as plain text, and they must start with `show `. Command IDs (`id:115`) work only in Classic.

## Choosing which APs to analyse
In **Settings > Target APs**, click **Choose groups…** (Classic) or **Choose sites…** (New Central).
The list is loaded live from Central. Tick the groups or sites you want and click **Save selection**.
APs outside the selection are hidden and never touched. **Watch ALL APs** clears the selection.
The selection is stored in `config.yaml` under `targets:`.

## Central APIs used (Classic Central API gateway)
| Purpose | Call |
|---|---|
| Token refresh | `POST /oauth2/token` |
| Groups (target picker) | `GET /configuration/v2/groups` |
| AP inventory and status | `GET /monitoring/v2/aps?group=<group>` (paged) |
| Radio list (band lookup) | `GET /monitoring/v1/aps/{serial}` |
| Run show commands | `POST /troubleshooting/v1/devices/{serial}`, then poll `GET ...?session_id=` and finish with `DELETE` |
| Command catalog | `GET /troubleshooting/v1/commands?device_type=IAP` |
| Reboot | `POST /device_management/v1/device/{serial}/action/reboot` |

Calls are throttled to stay under Central's limit of about 7 per second. Retries are automatic on 401 (after a token refresh), on 429 and on 5xx.
Daily API budget: each cycle makes about 1 show-command session per AP, plus roughly 3–6 polling calls.
For 500 APs that is around 3–4k calls per cycle, about 40k per day. Check this against your tenant's daily limit.
If you need fewer calls, raise `interval_minutes` or narrow the AP list with `filters`.

## Top rising APs (every cycle)
After each check, the APs whose 5 GHz rxf0ovfl went up since the previous check are ranked by the size of the increase.
The command set `quick-radio-check` is run on the top 5. Outputs appear in the Outputs tab with trigger `auto-top-rising` and are saved to the outputs folder.
The Events tab lists which APs were picked. If no AP rose, nothing runs.
Change the count or the command set in **Settings > Top rising APs**, or under `collector.top_rising` in `config.yaml`.
This feature only runs show commands, with no reboots. It costs about 5 extra show-command runs per cycle.

## Command repository
Open the **Command repository** tab to create, edit or delete named command sets. Use one show command per line, or `id:<command_id>`.
To run a set on many APs at once, shift-click or long-press tiles to select them, pick the set, then click **Run set on selected**.
Every output, whether automatic or manual, appears in the **Outputs** tab. Each one can be downloaded as a .txt file.
The automatic flow uses `capture_set` (before the reboot) and `post_reboot_set` (after it).

## Saved outputs and e-mail
- **Folder:** every command output, automatic or manual, is also written as a text file with a header (AP, site, model, IP, command set, trigger, status, times, counter value).
  Example path: `outputs/2026-12-11/AP-HQ-01_CNK6433012_pre-reboot-capture_auto-pre-reboot_064102_run12.txt`.
  The folder is set by `outputs.folder`. Under Docker it ends up in `./data/outputs` on the host.
- **E-mail on reboot:** turn on `email.enabled` and fill in the SMTP settings.
  Each reboot, automatic or manual, sends a mail with the reason, the AP details, the last 5 GHz counter samples, and the pre-reboot capture as a .txt attachment.
  A second mail carries the post-reboot check output (`send_post_check`).
  Failed sends are retried 3 times and then logged in the Events tab.
  To get a mail for "would reboot" while dry-run is on, set `notify_on_dry_run: true`.
- The **Send test e-mail** button in the Events tab checks your SMTP settings.
  For Microsoft 365 or Gmail, use an app password or an SMTP relay. SMTP AUTH may need to be enabled for the sending mailbox.

## Dashboard colours
🔴 TRIGGERED (rising every sample, pulsing) · 🟡 WATCH (rising, below the threshold) · 🟢 OK · 🔵 REBOOTED (cooldown) · ⚫ Offline · 🟣 Collection error.
Click a tile to see the sample history with each change, or to reboot or reset that AP manually.

## Running 24x7
- **Docker (recommended):**
  ```bash
  mkdir data && cp config.example.yaml data/config.yaml
  # edit data/config.yaml, then:
  docker compose up -d
  ```
  `restart: unless-stopped` brings the service back after crashes and host reboots.
  The healthcheck combined with `autoheal` restarts the container if it hangs.
- **systemd:** see the comments in `aruba-watch.service` (`Restart=always`, starts at boot).
- **Restarts are safe.** All state lives in SQLite (WAL mode): samples, streaks, cooldowns, pending post-reboot checks and outputs.
  The 2-hour schedule lines up with the last completed cycle, so a restart neither skips a cycle nor polls twice.
- **Monitoring:** `GET /healthz` (no login needed) returns 200 when healthy.
  It returns 503 if the scheduler stalls or if no cycle has completed for more than 2 intervals. Point Nagios, Zabbix or Uptime Kuma at it.
- Run **one** instance only, because it holds the scheduler. The web server is waitress, multi-threaded in a single process.

## Clients and uptime
Each tile shows the AP's connected clients and its uptime. Both come from Central's AP list.
That list is refreshed at start-up, at every check, and every `inventory_refresh_minutes` (default 15) in between.
Each refresh costs one cheap call per selected group or site, with no show commands. Classic Central needs `calculate_client_count=true` on the AP list to return client counts, and the script sends it.
New Central uses `clientCount` and `uptimeInMillis`. Classic uses `client_count` and `uptime`.

## Zero-client reboot rule
An AP is rebooted **only when it has no connected clients** (`max_clients_for_reboot: 0`).
The count is read **live** from Central immediately before the reboot, for both automatic and manual reboots.
- If clients are connected, the reboot is postponed. The tile shows "reboot waits for 0 clients", and the AP is checked again every cycle until it is empty.
- The pre-reboot capture runs once per cooldown window, not on every retry.
- If the client count can't be read, the AP is not rebooted (fail safe).
- Dry run applies the same rule, so its log shows whether a reboot would have been sent or postponed.

## Safety limits (config `remediation`)
- `dry_run`: capture only, no reboot.
- `cooldown_hours`: the same AP is not actioned twice within this window.
- `max_reboots_per_cycle`: caps reboots per cycle. Any extra APs wait for the next cycle.
- `require_capture_before_reboot`: if the capture fails, the AP is not rebooted.
- `exclude_serials`: these APs are never rebooted automatically.
- Basic auth on the dashboard. Change the password and put the dashboard behind HTTPS (a reverse proxy).

## Files
`app.py` (web, API and scheduler) · `notify.py` (output folder and e-mail) · `settings.py` (Settings tab) · `collector.py` (sampling, detection, remediation) · `central.py` (Central client and mock) · `db.py` (SQLite) · `templates/dashboard.html`
