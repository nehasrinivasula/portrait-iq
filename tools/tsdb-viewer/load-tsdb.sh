#!/bin/sh
# SCRUM-131 TSDB viewer loader (Linux/macOS). Takes a prometheus_tsdb archive
# exported by SCRUM-105, extracts it, brings up the offline Prometheus+Grafana
# compose stack, and opens Grafana at the starter dashboard over the capture
# window.
#
#   ./load-tsdb.sh <path-to>/prometheus_tsdb.tar.gz        # or .tar.zst
#   ./load-tsdb.sh --down                                  # tear down + delete extracted blocks
#
# Teardown removes the extracted (unmasked, PHI-bearing) blocks -- do it when done.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
DATA="$HERE/data"
TSDB_DIR="$DATA/tsdb"          # where the extracted TSDB is mounted from (compose reads $TSDB_DIR)
COMPOSE="docker compose"
PROM=http://127.0.0.1:9090
GRAF=http://127.0.0.1:3000

die() { echo "ERROR: $*" >&2; exit 1; }

teardown() {
    echo "== bringing the stack down and deleting extracted blocks"
    (cd "$HERE" && TSDB_DIR="$TSDB_DIR" $COMPOSE down -v) || true
    rm -rf "$DATA"
    echo "== done. The extracted TSDB under $DATA is gone."
}

[ "${1:-}" = "--down" ] && { teardown; exit 0; }
ARCHIVE="${1:-}"
[ -n "$ARCHIVE" ] || die "usage: $0 <archive.tar.gz|.tar.zst>   (or --down)"
[ -f "$ARCHIVE" ] || die "not a file: $ARCHIVE"
command -v docker >/dev/null || die "docker is required"
command -v curl >/dev/null || die "curl is required"

# --- 1. clean extract dir ---------------------------------------------------
rm -rf "$DATA"; mkdir -p "$TSDB_DIR"

# --- 2. extract (.gz handled by tar; .zst piped through zstd) ---------------
echo "== extracting $(basename "$ARCHIVE")"
case "$ARCHIVE" in
    *.zst)
        command -v zstd >/dev/null || die "zstd is required for .zst archives (brew install zstd / apt install zstd)"
        zstd -dc "$ARCHIVE" | tar -xf - -C "$TSDB_DIR" ;;
    *.gz|*.tgz)
        tar -xzf "$ARCHIVE" -C "$TSDB_DIR" ;;
    *.tar)
        tar -xf "$ARCHIVE" -C "$TSDB_DIR" ;;
    *) die "unknown archive type: $ARCHIVE (expected .tar.gz or .tar.zst)" ;;
esac

# --- 3. find the real TSDB root (the dir with wal/ or a block) --------------
# The SCRUM-105 archive wraps the data dir as prometheus-db/; some may hold the
# blocks directly. Normalise: if the TSDB lives one level down, pull it up so it
# sits at $TSDB_DIR (what compose mounts at /prometheus).
find_tsdb_root() {
    for d in "$TSDB_DIR" "$TSDB_DIR"/prometheus-db "$TSDB_DIR"/prometheus "$TSDB_DIR"/*; do
        [ -d "$d" ] || continue
        if [ -d "$d/wal" ] || [ -d "$d/chunks_head" ] || ls "$d"/*/meta.json >/dev/null 2>&1; then
            echo "$d"; return 0
        fi
    done
    return 1
}
ROOT=$(find_tsdb_root) || die "no TSDB found in the archive (expected wal/, chunks_head/ or NNN/meta.json)"
if [ "$ROOT" != "$TSDB_DIR" ]; then
    echo "== TSDB is under $(basename "$ROOT"); moving it to the mount root"
    tmp="$DATA/.tsdb.$$"; mv "$ROOT" "$tmp"; rm -rf "$TSDB_DIR"; mv "$tmp" "$TSDB_DIR"
fi
# The source archive is tarred from a LIVE data dir, so it carries a stale lock
# file and the running query log -- remove them so the replay Prometheus starts
# clean (a stale lock otherwise reads as "already in use").
rm -f "$TSDB_DIR/lock" "$TSDB_DIR/queries.active"
# Prometheus (uid 65534 in the image) must be able to read/write the copy.
chmod -R u+rwX "$TSDB_DIR" 2>/dev/null || true
echo "== TSDB ready at $TSDB_DIR"
ls -1 "$TSDB_DIR" | sed 's/^/     /'

# --- 4. bring up the offline stack ------------------------------------------
echo "== starting Prometheus + Grafana (offline)"
(cd "$HERE" && TSDB_DIR="$TSDB_DIR" $COMPOSE up -d)

# --- 5. wait for both to be ready -------------------------------------------
wait_ok() {  # url label
    i=0
    until curl -fs -o /dev/null "$1" 2>/dev/null; do
        i=$((i + 1)); [ $i -le 60 ] || { echo "   $2 did not come up in time"; return 1; }
        sleep 1
    done
    echo "   $2 ready"
}
echo "== waiting for services"
wait_ok "$PROM/-/ready" "Prometheus" || die "Prometheus not ready (see: $COMPOSE logs prometheus)"
wait_ok "$GRAF/api/health" "Grafana" || die "Grafana not ready (see: $COMPOSE logs grafana)"

# --- 6. compute the capture window (ms): min block minTime .. max of block/head maxTime
#        blocks come from meta.json; the live head comes from status/tsdb.
scan_blocks() {  # prints "<minMs> <maxMs>" across all block meta.json, or nothing
    mins=$(grep -rho '"minTime":[0-9]*' "$TSDB_DIR" 2>/dev/null | grep -o '[0-9]*' | sort -n | head -1)
    maxs=$(grep -rho '"maxTime":[0-9]*' "$TSDB_DIR" 2>/dev/null | grep -o '[0-9]*' | sort -n | tail -1)
    [ -n "$mins" ] && echo "$mins $maxs"
}
head_min=$(curl -fs "$PROM/api/v1/status/tsdb" | grep -o '"minTime":[0-9]*' | grep -o '[0-9]*' | head -1 || true)
head_max=$(curl -fs "$PROM/api/v1/status/tsdb" | grep -o '"maxTime":[0-9]*' | grep -o '[0-9]*' | head -1 || true)
set -- $(scan_blocks || true)
blk_min="${1:-}"; blk_max="${2:-}"

lo=""; hi=""
for v in "$blk_min" "$head_min"; do
    [ -n "$v" ] || continue
    if [ -z "$lo" ] || [ "$v" -lt "$lo" ]; then lo="$v"; fi
done
for v in "$blk_max" "$head_max"; do
    [ -n "$v" ] || continue
    if [ -z "$hi" ] || [ "$v" -gt "$hi" ]; then hi="$v"; fi
done

URL="$GRAF/d/tsdb-node-health"
if [ -n "$lo" ] && [ -n "$hi" ]; then
    # pad 2% so the edges aren't flush against the panel border
    pad=$(( (hi - lo) / 50 )); [ "$pad" -gt 0 ] || pad=60000
    URL="$URL?from=$((lo - pad))&to=$((hi + pad))"
    echo "== capture window: $lo .. $hi (ms)"
else
    echo "== could not determine the capture window; opening with Grafana's default range"
fi

# --- 7. open the browser ----------------------------------------------------
echo
echo "########################################################"
echo "  Grafana:    $URL"
echo "  Prometheus: $PROM   (Explore / ad-hoc PromQL)"
echo "  Tear down:  $0 --down   (deletes the extracted blocks)"
echo "########################################################"
if command -v open >/dev/null 2>&1; then open "$URL"        # macOS
elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL" >/dev/null 2>&1 || true   # Linux
fi
