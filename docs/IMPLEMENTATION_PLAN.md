# MLX Monitoring — Remediation Implementation Plan

Scope: every verified and partially verified finding from the review validation
dated 2026-11-28. Opinion-only suggestions that require product decisions
(consolidating exporters into one process, migrating dual labels) are recorded
but not changed here.

Authoritative code lives in `cluster/mlx_monitoring_bundle/`. The smaller
`cluster/*.py` files are stale copies and are not modified.

## Ground rules

- Failing tests are written before implementation for every code change.
- All changes are additive: metric names, labels, defaults and endpoints are
  preserved. New signals are new series, never mutations of existing series.
- No AI attribution in commits, issues, branch names or docs.
- Tests write JUnit/coverage output to `test-reports/`; the directory stays
  gitignored.

## Phase 1 — Telemetry correctness and explicit degradation

| ID | Change | Files | Tests |
|----|--------|-------|-------|
| H1 | Replace silent `0`/NaN powermetrics readings with explicit availability gauges and a degraded counter. Keep `ioreg` fallback for GPU memory/util, `pmset` for thermal pressure. | `edge/exporters/mlx_hw_telemetry.py` | `tests/test_monitoring_bundle.py` |
| H2 | Add swap usage from `vm.swapusage` with defensive parsing; absent on non-Darwin. | `edge/exporters/mlx_hw_telemetry.py` | `tests/test_monitoring_bundle.py` |
| H3 | KV cache parser: parse-failure counter, last-good-parse timestamp, stats-available gauge; stop publishing zero as if it were a real reading. | `edge/exporters/mlx_kv_cache_agent.py` | `tests/test_monitoring_bundle.py` |
| H4 | Log tailer unclassified-line counter so format drift is visible. | `edge/exporters/mlx_server_log_tailer.py` | `tests/test_monitoring_bundle.py` |

Acceptance: a powermetrics failure is visible as a metric, not only as a log
line; a change to the server log format raises a counter instead of quietly
publishing zeros.

## Phase 2 — Proxy safety and error taxonomy

| ID | Change | Files | Tests |
|----|--------|-------|-------|
| P1 | Redact prompt/completion payloads sent to Opik by default; opt-in via `MLX_OPIK_CAPTURE_CONTENT=true`. Keep token counts and metadata. | `edge/exporters/mlx_metrics_proxy.py`, `cluster/mlx_monitoring_bundle/README.md` | `tests/test_proxy_rewrite.py` |
| P2 | Tokenizer/chat-template failures increment `mlx_token_count_fallback_total{reason}` and emit a degraded log. | `edge/exporters/mlx_metrics_proxy.py` | `tests/test_proxy_rewrite.py` |
| P3 | Proxy-local rejections increment `mlx_proxy_reject_total{reason}`; `mlx_error_total` keeps its existing labels. | `edge/exporters/mlx_metrics_proxy.py` | `tests/test_proxy_rewrite.py` |
| P4 | Quality/logprob scoring is sampled via `MLX_QUALITY_SAMPLE_RATE`; default lowered from 1.0 to 0.25 and documented. | `edge/exporters/mlx_metrics_proxy.py`, README | `tests/test_confidence.py` |
| P5 | `mlx_proxy_last_request_timestamp_seconds` for freshness of the proxy signals. | `edge/exporters/mlx_metrics_proxy.py` | `tests/test_proxy_rewrite.py` |

Acceptance: no user content leaves the proxy by default; every fallback and
rejection has a counter; scoring cost is configurable.

## Phase 3 — Deployment and central stack

| ID | Change | Files | Tests |
|----|--------|-------|-------|
| C1 | `MLX_MONITORING_DIR` honoured as an env override instead of hardcoded `$HOME/mlx-monitoring`. | `scripts/deploy.sh` | `tests/test_monitoring_bundle.py` |
| C2 | `--dry-run` on `validate` and `setup-edge`: render/validate every artifact without writing files or starting services. | `scripts/deploy.sh` | `tests/test_monitoring_bundle.py` |
| C3 | Runbook URLs rendered from `RUNBOOK_BASE_URL`; placeholder omitted when unset. Template is the source, generated file is the deploy artifact. | `scripts/deploy.sh`, `central/config/vmalert-rules.yml.template`, `central/config/vmalert-rules.yml` | `tests/test_monitoring_bundle.py` |
| C4 | vmagent remote_write accepts optional auth headers and compression from env; defaults unchanged. | `edge/mlx_monitoring_bundle.py`, `edge/vmagent-edge/vmagent.yml` | `tests/test_monitoring_bundle.py` |
| C5 | `deploy.sh pin-images` resolves and writes registry digests; no invented digests are committed. | `scripts/deploy.sh`, README | `tests/test_monitoring_bundle.py` |
| C6 | Recording rules for p95 TTFT, token rate and error budget. (The compose file already mounts the rendered rules file; no change needed there.) | `central/config/vmalert-rules.yml`, `observability/vmalert/rules.yml` | `tests/test_monitoring_bundle.py` |
| C7 | Disk-pressure alerts for central VictoriaMetrics/ClickHouse and retention documentation. | `central/config/vmalert-rules.yml.template`, `central/config/vmalert-rules.yml`, README | `tests/test_monitoring_bundle.py` |

Acceptance: all config comes from env or generated files; no placeholder URLs
in rendered rules; recording rules load without vmalert errors.

## Phase 4 — Dashboards, docs and test coverage

| ID | Change | Files | Tests |
|----|--------|-------|-------|
| D1 | Correct dashboard counts in README (18 + 19 provisioned, not 17). | `cluster/mlx_monitoring_bundle/README.md` | none (doc) |
| D2 | Add an on-call/executive dashboard with actionable panels and active alerts. | `central/dashboards/cluster/`, `central/dashboards/mlx-monitoring/` | `tests/test_monitoring_bundle.py` |
| D3 | Add a single-node dashboard set. | same folders | `tests/test_monitoring_bundle.py` |
| D4 | Add heuristic-signal caveats to the quality dashboards. | `central/dashboards/cluster/quality.json`, `central/dashboards/mlx-monitoring/quality-confidence.json` | `tests/test_monitoring_bundle.py` |
| D5 | Extend the in-process fake-upstream test to assert scrape output and remote_write rendering. | `tests/test_proxy_rewrite.py`, `tests/test_monitoring_bundle.py` | existing suites |
| D6 | Document PII/redaction, sampling cost, scrape self-metrics and IST default. | `cluster/mlx_monitoring_bundle/README.md`, `docs/METRIC_AUDIT_AND_TROUBLESHOOTING.md` | none (doc) |

## Explicitly out of scope (decision required)

- Merging process telemetry into the hardware exporter (behavioural contract
  change: ports, scrape jobs, dashboards).
- Migrating from dual `device`/`macbook` labels to a single label (query and
  alert contract change).
- Replacing `powermetrics` power readings with an unrooted source: no reliable
  non-root CPU/ANE/package power source was identified. The fix is explicit
  unavailability signalling, not fabricated values.

## Unresolved hardcoded defaults (recorded, not changed)

These were flagged in validation but are deployment/config decisions, not code
defects. They are recorded here so they are not mistaken for omissions:

| Default | Location | Decision |
|---------|----------|----------|
| `OTLP_VERIFY_TLS=false` | `edge/mlx_monitoring_bundle.py:274` | Retained. Flipping the default would break existing edge nodes until the central collector has a trusted certificate. Set `OTLP_VERIFY_TLS=true` in `edge.env` after provisioning the cert. `-remoteWrite.tlsSkipVerify=true` is added only for `https` while this is false. |
| Grafana timezone `Asia/Kolkata` in every dashboard, `GF_USERS_DEFAULT_TIMEZONE=Asia/Kolkata` | `central/dashboards/**`, `central/docker-compose.central.yml` | Intentional and retained. IST display is required; the backend still stores UTC. |
| `192.168.1.64` node/central addresses | `edge/config/nodes.yml:10-19` | Retained: this is the operator's live config, not a shipped default. `nodes.yml.template` is the clean starting point. Sanitize before sharing the bundle. |

## Test gate

After implementation, run the unit suites and share the report:

```
python3 -m pytest tests/ -q --junitxml=test-reports/unit/results.xml
```
