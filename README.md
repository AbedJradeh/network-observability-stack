# Network Observability Stack

Synthetic probing, host telemetry, availability/SLO reporting and Telegram alerting in one `docker compose up -d`.
Every dashboard, datasource and alert rule is provisioned from files. Nothing gets clicked together in a UI.

```
cp .env.example .env        # set GRAFANA_ADMIN_PASSWORD; Telegram is optional
docker compose up -d        # or: make up
./scripts/smoke-test.sh     # verifies every data path and the alert path end to end
make test                   # unit + alert-rule tests + config lint, no running stack needed
```

**Status:** single-site lab stack. CI boots it on every push and runs the smoke test; it is not a multi-site or HA deployment.

Grafana: <http://localhost:3000>. The home dashboard is **Network Overview**. All published ports bind to `127.0.0.1`.

## Data path

```mermaid
flowchart LR
  subgraph Edge["Edge / probe targets (public)"]
    T1["1.1.1.1 · 8.8.8.8 · 9.9.9.9 · 208.67.222.222"]
    T2["HTTPS endpoints"]
    T3["DNS resolvers / TCP 443, 853"]
  end

  subgraph Collect["Collection"]
    BB["blackbox-exporter<br/>ICMP · HTTP · DNS · TCP"]
    TG["telegraf<br/>multi-echo ping · host runtime"]
    VA["vmagent<br/>scrape + relabel + disk buffer"]
  end

  subgraph Store["Storage"]
    VM[("VictoriaMetrics<br/>TSDB, 90d")]
  end

  subgraph Alert["Alerting"]
    VAL["vmalert<br/>recording + alert rules"]
    AM["Alertmanager<br/>group · inhibit · repeat"]
    TD["telegram-dispatcher<br/>rate limit · backoff · queue"]
    TGM(["Telegram"])
  end

  GF["Grafana<br/>provisioned dashboards"]
  SP["SmokePing (optional profile)"]

  T1 & T2 & T3 -.probe.-> BB
  T1 -.N echoes.-> TG
  VA -- "GET /probe?target=..." --> BB
  VA -- "remote_write" --> VM
  TG -- "Influx line protocol /write" --> VM
  VA -- "self-scrape /metrics" --> VAL & AM & TD & GF
  VM --> GF
  VM <-- "query / write recording rules" --> VAL
  VAL -- alerts --> AM
  AM -- "webhook (internal network only)" --> TD
  TD -- "sendMessage (HTTPS)" --> TGM
  T1 -.fping.-> SP
```

| Hop | Protocol | Failure behaviour |
|---|---|---|
| vmagent → blackbox | HTTP `/probe` multi-target | probe failure is data (`probe_success=0`), not a scrape error |
| vmagent → VictoriaMetrics | Prometheus remote_write | buffered to disk (512 MB cap) and replayed when VM returns |
| telegraf → VictoriaMetrics | Influx line protocol | in-memory buffer of 20k metrics |
| vmalert → VictoriaMetrics | PromQL/MetricsQL query, remote_write for rule state | alert state is restored after a restart (`-remoteRead.url`) |
| Alertmanager → dispatcher | webhook v4 JSON | Alertmanager retries non-2xx; the dispatcher always answers 200 once a payload is accepted (see below) |
| dispatcher → Telegram | HTTPS Bot API | token bucket, deterministic exponential backoff, honours `retry_after`, bounded queue |

## Why each component

**VictoriaMetrics instead of Prometheus.** It uses roughly 5-10× less RAM and disk per active series for the same data (VM's published benchmarks; on a probe box this is the deciding cost). It speaks the Prometheus query API, so Grafana and all PromQL work unchanged. It also ingests Influx line protocol natively, which lets Telegraf write directly without a second TSDB or a `prometheus_client` scrape hop. Running Prometheus *and* VM side by side would duplicate storage for no gain, so this stack runs one TSDB.

**vmagent as the scraper, separate from storage.** Scraping and storage fail independently. When VM is down or being upgraded, vmagent keeps probing and spools to disk, so a storage restart leaves no gap in the latency graphs. vmagent also hot-reloads `file_sd` target lists: add a target to `vmagent/targets/icmp.json` and it is probed within 30 s with no restart.

**Blackbox exporter and Telegraf ping both measure ICMP. That is deliberate.** Blackbox sends **one** echo per scrape. Its "loss" is the average of 0/1 outcomes, which is too coarse to see 2 % loss without hours of samples. Telegraf sends `PING_COUNT` echoes per 15 s interval and reports true percent loss, RTT percentiles and jitter (stddev). Blackbox stays as the independent cross-check and the SLA source: if Telegraf dies, `TelegrafNoData` fires while availability keeps being measured. Blackbox also covers what Telegraf ping can't: HTTP phase timing, TLS expiry, DNS resolution and TCP connect.

**vmalert + Alertmanager instead of Grafana-managed alerts.** Rules live in version-controlled YAML (`vmalert/rules/`), can be tested in CI, and keep evaluating when Grafana is down. Alertmanager supplies grouping, inhibition (a dead target suppresses its own latency and SLO alerts, and critical suppresses warning for the same target) and repeat intervals. Grafana's alerting duplicates these with state locked in its database.

**A dedicated dispatcher instead of Alertmanager's built-in `telegram_configs`.** Alertmanager's Telegram receiver has no rate limiting and treats a 429 like any other error. During a flapping uplink, one alert group per target × N targets quickly trips Telegram's ~20 msg/min group limit, and the receiver then loses messages. The dispatcher (`alerts/dispatcher.py`, stdlib only, ~60 MB image) adds:

- **Token bucket**, `DISPATCH_RATE_PER_MIN` with `DISPATCH_BURST`, applied before every send.
- **Deterministic exponential backoff**: `min(cap, base·2ⁿ)` with no jitter, so the retry schedule is reproducible in logs and tests (1, 2, 4, 8, 16 s by default). On a 429 the delay becomes `max(backoff, retry_after)`.
- **Retry classification.** 5xx and network errors are retried. Other 4xx (bad token, bad chat id) fail at once: retrying them only burns the rate budget.
- **Bounded queue with counted load shedding.** It always returns 200 to Alertmanager once a payload validates. A 5xx would make Alertmanager re-send the same group, which amplifies exactly the flood that caused the backpressure.
- **Trust-boundary validation.** 1 MiB body cap, schema check, and HTML-escaping of every label and annotation, because label values reach Telegram's HTML parse mode. Output is truncated on a line boundary under Telegram's 4096-char limit.
- **Own `/metrics`**: sent, retries, failed, dropped, 429s, queue depth. vmagent scrapes it, and `AlertDispatchFailing` watches it.
- **Dry-run when no token is set**, so the full alert path works out of the box and messages show up in `docker compose logs telegram-dispatcher`.
- **Tight sandbox.** The container is `read_only` with `cap_drop: ALL` and runs as a non-root uid. Its port is not published, so only Alertmanager on the internal bridge can reach it.

**SmokePing is an optional profile, not a core component.** Its RRD storage and CGI UI sit outside the Grafana/VM data model, and Telegraf's multi-echo ping already gives the same loss and percentile view in Grafana. It is included for operators who want the classic smoke graph: `docker compose --profile smokeping up -d` serves it at <http://localhost:8080/smokeping/>.

## Zero-touch provisioning

| What | Source of truth | Loaded by |
|---|---|---|
| Datasources (VictoriaMetrics `uid: vm`, Alertmanager) | `grafana/provisioning/datasources/` | Grafana at start |
| Dashboards | `scripts/gen_dashboards.py` → `grafana/dashboards/*.json` | Grafana file provider, re-read every 30 s; UI edits disabled |
| Scrape jobs | `vmagent/scrape.yml` | vmagent, re-checked every 30 s |
| Probe targets | `vmagent/targets/*.json`, `telegraf/telegraf.conf` | vmagent file_sd (hot) / telegraf restart |
| Probe modules | `blackbox/blackbox.yml` | blackbox at start |
| Recording + alert rules | `vmalert/rules/*.yml` | vmalert at start (`docker compose kill -s HUP vmalert` to reload) |
| Routing, grouping, inhibition | `alertmanager/alertmanager.yml` | Alertmanager at start |

Dashboards are generated, not hand-edited JSON. Change `scripts/gen_dashboards.py`, then run `python scripts/gen_dashboards.py` and commit both files.

## Dashboards

**Network Overview: Latency, Loss & SLA**
- ICMP availability over 30 days per target, coloured against the 99.5 % SLO.
- SLA table with 1 h / 24 h / 30 d availability and a gauge of 30-day error budget burned, `(1 − availability) / 0.005`.
- Packet loss: Telegraf multi-echo vs. blackbox probe-failure rate, side by side.
- RTT heatmap with log₂ buckets computed in Grafana from raw samples. Both exporters expose RTT gauges, not histograms, so buckets are built at query time.
- p50/p95 RTT, jitter, and blackbox RTT as an independent cross-check.
- HTTP phase breakdown (DNS / connect / TLS / processing / transfer), DNS lookup time, TLS days-to-expiry.

**Host Runtime**: uptime, load per core, CPU by mode (user/system/iowait/steal), memory composition, throughput (rx up, tx down), disk I/O, filesystem usage, process states.

**Observability Stack Health**: `up` for every component, VM ingestion rate and active series, vmagent pending remote-write bytes (non-zero means it is buffering), firing alerts, dispatcher counters.

## Screenshots

![Network Overview dashboard: ICMP availability, packet loss and latency](docs/screenshots/network-overview.png)

![Host Runtime dashboard: CPU, memory, network and disk](docs/screenshots/host-runtime.png)

![Stack Health dashboard: scrape targets, ingestion and Telegram dispatcher](docs/screenshots/stack-health.png)

These three come from a CI run a few minutes after boot and show the last 5 minutes.

Captured from the provisioned dashboards by `scripts/capture-screenshots.sh` (headless Chromium/Edge, Grafana kiosk mode, last 6 h by default):

```
GRAFANA_ANONYMOUS=true docker compose up -d grafana   # read-only Viewer, temporary
./scripts/capture-screenshots.sh                       # writes docs/screenshots/*.png
GRAFANA_ANONYMOUS=false docker compose up -d grafana
```

Every CI run uploads fresh captures as the `dashboard-screenshots` artifact.

Let the stack collect for at least an hour first, or the 1 h SLA and RTT heatmap are mostly empty.

## Alerts

| Alert | Condition | Severity |
|---|---|---|
| ProbeTargetDown | any blackbox probe failing 2 m | critical |
| PacketLossCritical / Warning | multi-echo loss > 20 % for 2 m / > 5 % for 5 m | critical / warning |
| LatencyHigh | 5 m mean RTT > 150 ms for 10 m | warning |
| LatencyRegression | p95 > 2× its own 6 h baseline **and** > 30 ms for 10 m | warning |
| IcmpSloBurn | 1 h availability < 99.5 % | warning |
| DnsLookupSlow | resolver latency > 500 ms for 10 m | warning |
| TlsCertExpiringSoon | < 14 days | warning |
| HostCpuSaturated / MemoryPressure / DiskFilling / Rebooted | 90 % / 92 % / 90 % / uptime < 10 m | warning / info |
| ScrapeTargetDown | a stack component unscrapeable 2 m | critical |
| TelegrafNoData | no ping series for 5 m | critical |
| AlertDispatchFailing | dispatcher failed any message in 15 m | critical |

`LatencyRegression` compares each target to its own baseline instead of a global threshold. A 30 ms floor stops anycast jitter (3 → 7 ms) from paging.

## Telegram setup

1. Message @BotFather, run `/newbot`, and copy the token.
2. Add the bot to your group and send any message. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `chat.id` (it is negative for groups).
3. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`, then run `docker compose up -d telegram-dispatcher`.

The token exists only in the dispatcher's environment. It is not in Alertmanager's config and is never logged.

## Adapting to your network

- **Targets.** Edit `vmagent/targets/*.json` (hot-reloaded) and `[[inputs.ping]] urls` in `telegraf/telegraf.conf`. Use labels (`provider`, `tier`, `pop`) to group panels.
- **Multiple probe sites.** Run the stack (or only vmagent + blackbox + telegraf) at each site with a distinct `PROBE_SITE`, and point their remote-write at one central VictoriaMetrics.
- **Network devices.** Add a `snmp_exporter` job or Telegraf `inputs.snmp`. The storage and alerting paths stay unchanged.
- **Subnet clash.** If `172.28.0.0/24` overlaps a local route, change `OBS_SUBNET`.

## Debugging notes

- **Flaky 413 test (2 of 6 runs failed with WinError 10053).** The handler answered 413 to an oversized body without
  reading it; closing a socket with unread data makes the kernel send RST instead of FIN, so the client sometimes lost
  the response. Fix: drain the body up to `DRAIN_CAP_BYTES` (8 MiB) before replying, close without draining above that.
  8 of 8 runs green afterwards.
- **Slowloris.** `BaseHTTPRequestHandler` has no socket timeout by default, so a client that sends a header claiming
  100 bytes and then stalls pins a handler thread forever. Fix: `Handler.timeout = 10`; covered by
  `test_stalled_client_is_dropped`.

## Known limitations

- **Dispatcher has no auth.** It is not published on the host, but any container on the `obs` network can POST to `/alert`. Keep untrusted containers off that network.
- **Unprivileged ICMP.** Telegraf's native ping needs `NET_RAW` (granted) or a permissive `net.ipv4.ping_group_range`. If ping series never appear, `TelegrafNoData` fires and the smoke test fails the ping path.
- **Single node.** VictoriaMetrics, vmalert and Alertmanager are single instances. vmagent buffers to disk through a VM outage (512 MB cap), but an Alertmanager outage delays notifications until it restarts.

## Testing

```
make unit          # dispatcher: backoff, token bucket, 429 Retry-After, escaping, slowloris, HTTP e2e (17 tests)
make rules-test    # promtool check + alert-rule unit tests (vmalert/tests/rules.test.yml) + vmalert -dryRun
make am-check      # amtool check-config on routing and inhibition
make leak-check    # no RFC1918 addresses or Telegram-token-shaped strings in tracked files
make smoke         # live stack: health, 6 data paths, provisioning, alert path
make screenshots   # dashboard PNGs into docs/screenshots/
```

The alert-rule tests feed synthetic series and assert the exact alerts, labels and rendered Telegram text:
30% loss pages critical after 2m, 3% loss stays quiet, a 3 -> 7 ms p95 jump stays under the 30 ms regression floor
while 10 -> 80 ms fires, silent Telegraf pages, dispatcher failures page immediately.
A threshold edit that breaks paging fails CI, not production.

### CI

`.github/workflows/ci.yml` runs on every push and PR:

1. **static**: unit tests, dashboard drift (`gen_dashboards.py` output must equal the committed JSON), promtool, amtool,
   `docker compose config`, shellcheck, leak-check.
2. **e2e**: boots the real stack on a fresh runner with a random admin password, runs `smoke-test.sh`, captures the three
   dashboards with headless Chrome and uploads them as the `dashboard-screenshots` artifact. Logs are dumped on failure.

GitHub-hosted runners drop most outbound ICMP, so in CI the ICMP panels show 100% loss. The data path is still proven
(series exist and alerts evaluate); the latency numbers in CI screenshots are not representative.

## Layout

```
docker-compose.yml          orchestration, image pins, healthchecks
.env.example                every tunable, no secrets
vmagent/                    scrape.yml + targets/*.json (file_sd)
blackbox/blackbox.yml       icmp_v4, http_2xx, dns_a, tcp_connect
telegraf/telegraf.conf      multi-echo ping + host inputs -> VM /write
vmalert/rules/              recording.yml, network.yml, host-stack.yml
vmalert/tests/              promtool alert-rule unit tests
alertmanager/               routing, grouping, inhibition
alerts/                     Telegram dispatcher (Dockerfile, dispatcher.py, tests/)
grafana/                    provisioning/ + generated dashboards/
smokeping/Targets           optional profile
scripts/                    gen_dashboards.py, smoke-test.sh, capture-screenshots.sh
Makefile                    one entry point for every check
.github/workflows/ci.yml    static checks + live e2e with screenshot artifact
```

## License

All rights reserved. Published for portfolio review only; see [LICENSE](LICENSE).
