"""Dashboards as code: regenerates grafana/dashboards/*.json.

Run:  python scripts/gen_dashboards.py
The JSON output is committed so `docker compose up` needs no build step; this script is the
source of truth for edits (Grafana UI edits are disabled via allowUiUpdates: false).
"""
from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "grafana" / "dashboards"
DS = {"type": "prometheus", "uid": "vm"}


class Board:
    def __init__(self, uid: str, title: str, tags: list[str], variables: list[dict] | None = None):
        self.uid, self.title, self.tags = uid, title, tags
        self.variables = variables or []
        self.panels: list[dict] = []
        self.y = 0
        self.x = 0
        self.row_h = 0
        self.next_id = 1

    def row(self, title: str) -> None:
        self._newline()
        self.panels.append({"type": "row", "title": title, "id": self._id(), "collapsed": False,
                            "gridPos": {"h": 1, "w": 24, "x": 0, "y": self.y}, "panels": []})
        self.y += 1

    def add(self, panel: dict, w: int, h: int) -> None:
        if self.x + w > 24:
            self._newline()
        panel.update(id=self._id(), datasource=DS, gridPos={"h": h, "w": w, "x": self.x, "y": self.y})
        for t in panel.get("targets", []):
            t.setdefault("datasource", DS)
        self.panels.append(panel)
        self.x += w
        self.row_h = max(self.row_h, h)

    def _newline(self) -> None:
        if self.x:
            self.y += self.row_h
        self.x, self.row_h = 0, 0

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id - 1

    def json(self) -> dict:
        return {
            "uid": self.uid, "title": self.title, "tags": self.tags, "editable": False,
            "schemaVersion": 39, "version": 1, "refresh": "30s", "timezone": "browser",
            "time": {"from": "now-6h", "to": "now"}, "graphTooltip": 1,
            "templating": {"list": self.variables}, "annotations": {"list": []},
            "links": [{"type": "dashboards", "tags": ["netobs"], "asDropdown": True, "title": "Dashboards"}],
            "panels": self.panels,
        }


def q(expr: str, legend: str = "", ref: str = "A", **kw) -> dict:
    return {"refId": ref, "expr": expr, "legendFormat": legend or "__auto", "range": True, **kw}


def thresholds(*steps: tuple[str, float | None]) -> dict:
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for c, v in steps]}


def timeseries(title, targets, unit="", desc="", min_=None, max_=None, th=None, fill=10, stack=False):
    defaults = {"unit": unit, "custom": {"fillOpacity": fill, "lineWidth": 1, "showPoints": "never",
                                         "spanNulls": False,
                                         "stacking": {"mode": "normal" if stack else "none"},
                                         "thresholdsStyle": {"mode": "dashed" if th else "off"}}}
    if min_ is not None:
        defaults["min"] = min_
    if max_ is not None:
        defaults["max"] = max_
    if th:
        defaults["thresholds"] = th
    return {"type": "timeseries", "title": title, "description": desc, "targets": targets,
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"legend": {"displayMode": "table", "placement": "right",
                                   "calcs": ["mean", "max", "lastNotNull"]},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def stat(title, targets, unit="", th=None, decimals=None, desc="", color_mode="background"):
    d = {"unit": unit, "thresholds": th or thresholds(("green", None)), "color": {"mode": "thresholds"}}
    if decimals is not None:
        d["decimals"] = decimals
    for t in targets:
        t["instant"], t["range"] = True, False
    return {"type": "stat", "title": title, "description": desc, "targets": targets,
            "fieldConfig": {"defaults": d, "overrides": []},
            "options": {"colorMode": color_mode, "graphMode": "none", "textMode": "value_and_name",
                        "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "orientation": "auto"}}


def heatmap(title, targets, desc=""):
    # Grafana buckets the raw RTT samples itself (calculate=true): blackbox/telegraf expose
    # per-probe RTT gauges, not histograms, so bucketing happens at query time.
    return {"type": "heatmap", "title": title, "description": desc, "targets": targets,
            "options": {"calculate": True,
                        "calculation": {"yBuckets": {"mode": "count", "value": "30", "scale": {"type": "log", "log": 2}}},
                        "color": {"mode": "scheme", "scheme": "Turbo", "steps": 64, "exponent": 0.5},
                        "cellGap": 1, "yAxis": {"unit": "ms", "axisPlacement": "left"},
                        "tooltip": {"mode": "single", "yHistogram": True},
                        "legend": {"show": True}},
            "fieldConfig": {"defaults": {}, "overrides": []}}


def table(title, targets, overrides, desc=""):
    for t in targets:
        t.update(instant=True, range=False, format="table")
    return {"type": "table", "title": title, "description": desc, "targets": targets,
            "transformations": [{"id": "merge"},
                                {"id": "organize", "options": {"excludeByName": {"Time": True}}}],
            "fieldConfig": {"defaults": {"custom": {"align": "auto"}}, "overrides": overrides},
            "options": {"showHeader": True, "sortBy": [{"displayName": "Target", "desc": False}]}}


def var_query(name, label, query, multi=True):
    return {"name": name, "label": label, "type": "query", "datasource": DS,
            "query": {"query": query, "refId": "v"}, "definition": query, "refresh": 2,
            "multi": multi, "includeAll": True, "allValue": ".*",
            "current": {"selected": True, "text": ["All"], "value": ["$__all"]}, "sort": 1}


SLA_TH = thresholds(("red", None), ("orange", 0.99), ("yellow", 0.995), ("green", 0.999))
LOSS_TH = thresholds(("green", None), ("yellow", 1), ("orange", 5), ("red", 20))
RTT_TH = thresholds(("green", None), ("yellow", 80), ("orange", 150), ("red", 300))


# --------------------------------------------------------------------------- network overview
def network() -> dict:
    b = Board("netobs-network", "Network Overview — Latency, Loss & SLA", ["netobs", "network"],
              [var_query("target", "ICMP target", 'label_values(ping_percent_packet_loss, url)')])

    b.row("Service level")
    b.add(stat("ICMP availability (30d)",
               [q('target:icmp_availability:ratio_30d', "{{target}}")], "percentunit", SLA_TH, 3,
               "Share of successful blackbox ICMP probes over 30 days. SLO 99.5%."), 8, 5)
    b.add(stat("Packet loss now (5m)",
               [q('target:packet_loss:pct_avg5m{url=~"$target"}', "{{url}}")], "percent", LOSS_TH, 1,
               "Telegraf multi-echo ICMP loss, 5m mean."), 8, 5)
    b.add(stat("p95 RTT now (5m)",
               [q('target:rtt_ms:p95_avg5m{url=~"$target"}', "{{url}}")], "ms", RTT_TH, 1), 8, 5)

    b.add(table("ICMP SLA by target", [
        q('target:icmp_availability:ratio_1h', ref="A"),
        q('target:icmp_availability:ratio_1d', ref="B"),
        q('target:icmp_availability:ratio_30d', ref="C"),
        q('(1 - target:icmp_availability:ratio_30d) / 0.005', ref="D"),  # budget burned, SLO 99.5%
    ], [
        {"matcher": {"id": "byName", "options": "target"}, "properties": [{"id": "displayName", "value": "Target"}]},
        {"matcher": {"id": "byName", "options": "provider"}, "properties": [{"id": "displayName", "value": "Provider"}]},
        *[{"matcher": {"id": "byName", "options": f"Value #{r}"},
           "properties": [{"id": "displayName", "value": n}, {"id": "unit", "value": "percentunit"},
                          {"id": "decimals", "value": 3}, {"id": "thresholds", "value": SLA_TH},
                          {"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}}]}
          for r, n in (("A", "1h"), ("B", "24h"), ("C", "30d"))],
        {"matcher": {"id": "byName", "options": "Value #D"},
         "properties": [{"id": "displayName", "value": "Error budget used (30d)"}, {"id": "unit", "value": "percentunit"},
                        {"id": "decimals", "value": 1}, {"id": "max", "value": 1}, {"id": "min", "value": 0},
                        {"id": "thresholds", "value": thresholds(("green", None), ("orange", 0.5), ("red", 0.9))},
                        {"id": "custom.cellOptions", "value": {"type": "gauge", "mode": "basic"}}]},
    ], "Availability per target over three windows plus 30-day error budget burned (SLO 99.5%)."), 24, 7)

    b.row("Packet loss")
    b.add(timeseries("Packet loss % (multi-echo, telegraf)",
                     [q('ping_percent_packet_loss{url=~"$target"}', "{{url}}")], "percent",
                     "Per-interval loss from N echoes per target (PING_COUNT).", 0, None, LOSS_TH, 20), 12, 8)
    b.add(timeseries("Probe failure rate (blackbox ICMP, 5m)",
                     [q('1 - avg_over_time(probe_success{job="blackbox_icmp"}[5m])', "{{target}}")],
                     "percentunit", "Single-echo probes; coarse, but independent of telegraf.", 0, 1, None, 20), 12, 8)

    b.row("Latency")
    b.add(heatmap("RTT heatmap (all targets)",
                  [q('ping_average_response_ms{url=~"$target"}', "{{url}}")],
                  "Distribution of mean RTT per interval; banding shows path changes, smear shows jitter."), 12, 9)
    b.add(timeseries("RTT percentiles", [
        q('ping_percentile50_response_ms{url=~"$target"}', "p50 {{url}}", "A"),
        q('ping_percentile95_response_ms{url=~"$target"}', "p95 {{url}}", "B"),
    ], "ms", "", 0, None, RTT_TH, 0), 12, 9)
    b.add(timeseries("Jitter (stddev of RTT)",
                     [q('ping_standard_deviation_ms{url=~"$target"}', "{{url}}")], "ms", "", 0), 12, 7)
    b.add(timeseries("Blackbox ICMP RTT", [
        q('probe_icmp_duration_seconds{phase="rtt", job="blackbox_icmp"} * 1000', "{{target}}")],
        "ms", "Independent cross-check from the blackbox exporter.", 0), 12, 7)

    b.row("Application-layer probes")
    b.add(stat("HTTP / DNS / TCP probe status",
               [q('probe_success{job=~"blackbox_(http|dns|tcp)"}', "{{job}} {{target}}")], "",
               thresholds(("red", None), ("green", 1)), 0, color_mode="background"), 24, 4)
    b.panels[-1]["fieldConfig"]["defaults"]["mappings"] = [
        {"type": "value", "options": {"0": {"text": "DOWN"}, "1": {"text": "UP"}}}]
    b.add(timeseries("HTTP phases", [
        q('sum by (target, phase) (probe_http_duration_seconds{job="blackbox_http"})', "{{target}} {{phase}}")],
        "s", "DNS resolve, connect, TLS, processing, transfer.", 0, stack=True, fill=40), 12, 8)
    b.add(timeseries("DNS lookup time", [
        q('probe_dns_lookup_time_seconds{job="blackbox_dns"}', "{{target}}")], "s", "", 0), 12, 8)
    b.add(stat("TLS cert days left",
               [q('(probe_ssl_earliest_cert_expiry{job="blackbox_http"} - time()) / 86400', "{{target}}")],
               "d", thresholds(("red", None), ("orange", 14), ("green", 30)), 0), 24, 4)
    return b.json()


# --------------------------------------------------------------------------- host runtime
def host() -> dict:
    b = Board("netobs-host", "Host Runtime", ["netobs", "host"],
              [var_query("host", "Host", "label_values(system_uptime, host)")])
    h = 'host=~"$host"'
    b.add(stat("Uptime", [q(f'system_uptime{{{h}}}', "{{host}}")], "s", None, 0, color_mode="none"), 6, 4)
    b.add(stat("Load 1m / cores", [q(f'system_load1{{{h}}} / system_n_cpus{{{h}}}', "{{host}}")], "percentunit",
               thresholds(("green", None), ("orange", 0.8), ("red", 1.2)), 2), 6, 4)
    b.add(stat("Memory used", [q(f'mem_used_percent{{{h}}}', "{{host}}")], "percent",
               thresholds(("green", None), ("orange", 80), ("red", 92)), 1), 6, 4)
    b.add(stat("Root FS used", [q(f'disk_used_percent{{{h}, path="/"}}', "{{host}}")], "percent",
               thresholds(("green", None), ("orange", 80), ("red", 90)), 1), 6, 4)
    b.add(timeseries("CPU", [
        q(f'cpu_usage_user{{{h}, cpu="cpu-total"}}', "user", "A"),
        q(f'cpu_usage_system{{{h}, cpu="cpu-total"}}', "system", "B"),
        q(f'cpu_usage_iowait{{{h}, cpu="cpu-total"}}', "iowait", "C"),
        q(f'cpu_usage_steal{{{h}, cpu="cpu-total"}}', "steal", "D"),
    ], "percent", "", 0, 100, None, 30, stack=True), 12, 8)
    b.add(timeseries("Memory", [
        q(f'mem_used{{{h}}}', "used", "A"), q(f'mem_cached{{{h}}}', "cached", "B"),
        q(f'mem_buffered{{{h}}}', "buffered", "C"), q(f'mem_free{{{h}}}', "free", "D"),
    ], "bytes", "", 0, None, None, 30, stack=True), 12, 8)
    b.add(timeseries("Network throughput", [
        q(f'rate(net_bytes_recv{{{h}, interface!~"lo|veth.*|docker.*|br-.*"}}[1m]) * 8', "rx {{interface}}", "A"),
        q(f'-rate(net_bytes_sent{{{h}, interface!~"lo|veth.*|docker.*|br-.*"}}[1m]) * 8', "tx {{interface}}", "B"),
    ], "bps", "Received up, sent down.", None, None, None, 15), 12, 8)
    b.add(timeseries("Disk I/O", [
        q(f'rate(diskio_read_bytes{{{h}}}[1m])', "read {{name}}", "A"),
        q(f'-rate(diskio_write_bytes{{{h}}}[1m])', "write {{name}}", "B"),
    ], "Bps", "", None, None, None, 15), 12, 8)
    b.add(timeseries("Filesystem usage", [q(f'disk_used_percent{{{h}}}', "{{path}}")], "percent", "", 0, 100,
                     thresholds(("green", None), ("red", 90)), 0), 12, 7)
    b.add(timeseries("Processes", [
        q(f'processes_running{{{h}}}', "running", "A"), q(f'processes_blocked{{{h}}}', "blocked", "B"),
        q(f'processes_zombies{{{h}}}', "zombies", "C")], "short", "", 0), 12, 7)
    return b.json()


# --------------------------------------------------------------------------- stack health
def stack() -> dict:
    b = Board("netobs-stack", "Observability Stack Health", ["netobs", "stack"])
    b.add(stat("Scrape targets", [q('up{job="stack"}', "{{component}}")], "",
               thresholds(("red", None), ("green", 1)), 0), 24, 4)
    b.panels[-1]["fieldConfig"]["defaults"]["mappings"] = [
        {"type": "value", "options": {"0": {"text": "DOWN"}, "1": {"text": "UP"}}}]
    b.add(timeseries("Ingestion rate (samples/s)", [
        q('sum(rate(vm_rows_inserted_total[1m])) by (type)', "{{type}}")], "short", "", 0), 12, 8)
    b.add(timeseries("Active series / storage", [
        q('sum(vm_cache_entries{type="storage/hour_metric_ids"})', "active series", "A"),
        q('sum(vm_data_size_bytes)', "data size bytes", "B")], "short", "", 0), 12, 8)
    b.add(timeseries("vmagent remote-write", [
        q('sum(rate(vmagent_remotewrite_rows_pushed_after_relabel_total[1m]))', "rows/s pushed", "A"),
        q('sum(vmagent_remotewrite_pending_data_bytes)', "pending bytes", "B")], "short",
        "Pending bytes > 0 for long = VictoriaMetrics unreachable; vmagent is buffering to disk.", 0), 12, 8)
    b.add(timeseries("Alerts firing (vmalert)", [
        q('sum by (alertname) (ALERTS{alertstate="firing"})', "{{alertname}}")], "short", "", 0, stack=True), 12, 8)
    b.add(timeseries("Telegram dispatcher", [
        q('increase(dispatcher_messages_sent_total[5m])', "sent", "A"),
        q('increase(dispatcher_messages_dry_run_total[5m])', "dry-run", "B"),
        q('increase(dispatcher_send_retries_total[5m])', "retries", "C"),
        q('increase(dispatcher_messages_failed_total[5m])', "failed", "D"),
        q('increase(dispatcher_messages_dropped_total[5m])', "dropped (queue full)", "E"),
        q('dispatcher_queue_depth', "queue depth", "F")], "short", "Per 5m.", 0), 24, 8)
    return b.json()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    boards = {"network-overview.json": network(), "host-runtime.json": host(), "stack-health.json": stack()}
    for name, board in boards.items():
        (OUT / name).write_text(json.dumps(board, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {name}: {len(board['panels'])} panels")


if __name__ == "__main__":
    main()
