# TSDB Viewer (SCRUM-131)

View an exported `prometheus_tsdb` archive (from the SCRUM-105 diagnostic) as
time-series graphs in Grafana — **fully offline**, on an analyst workstation.

Grafana can't read raw TSDB blocks; it only talks to a datasource. So this bundle
stands up a **throwaway, read-only Prometheus** that serves the extracted blocks,
and a **provisioned Grafana** pointed at it. Nothing leaves the machine.

## What you need

- Docker (or Podman) with Compose — Docker Desktop, Podman Desktop, etc.
- The two images, available locally. On a machine **with** internet they pull
  automatically. For an **air-gapped** analyst box, load them from the bundle:
  ```sh
  docker load -i images/prometheus-v3.5.0.tar
  docker load -i images/grafana-12.3.0.tar
  ```
  (Create those with `docker save` on a connected machine — see "Building the
  offline bundle" below.)
- A `prometheus_tsdb.tar.gz` (or `.tar.zst`) exported by the tool.

Versions are pinned to **Prometheus 3.5.0** and **Grafana 12.3.0** to match the
lab stack, so the blocks replay. (A replay Prometheus must be >= the version that
wrote the blocks.)

## Use it

```sh
./load-tsdb.sh /path/to/prometheus_tsdb.tar.gz
```

This extracts the archive, brings up Prometheus + Grafana, waits for both, and
opens Grafana at the starter dashboard **with the time range set to the capture
window** (the #1 "why is it blank" cause is Grafana's default "last 6h" against
weeks-old data — the loader fixes this by deep-linking `from`/`to`).

- Grafana: <http://localhost:3000> — lands on **Captured TSDB — Node & Cluster
  Health** (CPU / memory / disk / load, plus target/pod/restart/node-ready stats).
  Anonymous Editor, so you can add ad-hoc PromQL panels and use Explore.
- Prometheus: <http://localhost:9090> — for raw PromQL / `Explore`.

When finished:

```sh
./load-tsdb.sh --down
```

This stops the containers **and deletes the extracted blocks**. Do it — the
extracted TSDB is as sensitive as the archive (see Security).

## Security / PHI

- The archive is **unmasked** (binary metric labels: host, pod, device, site
  names — row 15 in `docs/PHI-PII-COLLECTION-POINTS.md`). The viewer therefore
  handles PHI-bearing data.
- Both services bind to **localhost only**; Grafana never phones home (update /
  plugin / news checks disabled), Prometheus has no scrape targets and no
  `remote_write`. Nothing is transmitted.
- Teardown deletes the extracted blocks. Don't leave `./data/` around.
- This reads an existing artifact, so it's **not** a new PHI collection point —
  but it is a place PHI-bearing data is handled; cross-reference row 15.

## How it fits together

```
archive ──extract──▶ ./data/tsdb ──mount──▶ Prometheus :9090 ◀──proxy── Grafana :3000
                     (blocks+wal)           --retention 10y            provisioned DS + dashboard
                                            --no scrape                (uid: captured-tsdb)
```

- `prometheus/prometheus.yml` — minimal, no scrape_configs.
- `grafana/provisioning/datasources/datasource.yml` — the `captured-tsdb`
  Prometheus datasource (core, no plugin download).
- `grafana/provisioning/dashboards/dashboards.yml` — the file provider.
- `grafana/dashboards/tsdb-node-health.json` — the starter dashboard; its panels
  hard-code `datasource.uid = captured-tsdb` and reuse the PromQL from the
  SCRUM-105 health collector (`backend/app/collectors/grafana.py`).

## Building the offline bundle (on a connected machine)

```sh
mkdir -p images
docker pull prom/prometheus:v3.5.0 && docker save prom/prometheus:v3.5.0 -o images/prometheus-v3.5.0.tar
docker pull grafana/grafana:12.3.0 && docker save grafana/grafana:12.3.0 -o images/grafana-12.3.0.tar
```
Then copy the whole `tsdb-viewer/` folder (with `images/`) to the analyst box.

## Notes / limits

- **Windows:** `load-tsdb.ps1` (parity) is TODO; on Windows use WSL or run the
  compose + deep-link steps by hand for now.
- **Footprint:** the lab retains ~60 GiB. A *full* export plus its extracted copy
  can need ~2x that free. Prefer a **windowed** export (`24h`/`7d`) unless you
  truly need the whole history.
- **zstd archives** need the `zstd` CLI on the loader host.
