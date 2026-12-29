#!/usr/bin/env bash
#
# Sheeternetes kubelet — runs on any Docker host and turns it into a "node".
# It heartbeats the Apps Script apiserver, receives the pods it should run,
# and converges local Docker state to match. Requires: bash, curl, jq, docker.
#
# Usage:
#   WEBAPP_URL=https://script.google.com/macros/s/XXXX/exec \
#   TOKEN=CHANGE_ME_super_secret \
#   NODE_NAME=node-a CPU_TOTAL=4000 MEM_TOTAL=8192 \
#   ./kubelet.sh
#
set -euo pipefail

# On-prem: load WEBAPP_URL/TOKEN from a local .skctl.env if present (points at the
# local apiserver, e.g. http://localhost:8787) so `make` targets stay one-liners.
here="$(cd "$(dirname "$0")" && pwd)"
[ -f "$here/.skctl.env" ] && . "$here/.skctl.env"

WEBAPP_URL="${WEBAPP_URL:?set WEBAPP_URL (local apiserver URL, e.g. http://localhost:8787)}"
TOKEN="${TOKEN:-CHANGE_ME_super_secret}"
NODE_NAME="${NODE_NAME:-$(hostname)}"
# Linux: hostname -I; macOS: ipconfig; fall back to loopback if both are empty.
NODE_IP="${NODE_IP:-$(hostname -I 2>/dev/null | awk '{print $1}' || true)}"
NODE_IP="${NODE_IP:-$(ipconfig getifaddr en0 2>/dev/null || true)}"
NODE_IP="${NODE_IP:-127.0.0.1}"
CPU_TOTAL="${CPU_TOTAL:-$(( $(nproc 2>/dev/null || echo 2) * 1000 ))}"   # millicores
MEM_TOTAL="${MEM_TOTAL:-2048}"                                            # MiB
INTERVAL="${INTERVAL:-10}"                                                # seconds

echo "[kubelet] node=$NODE_NAME ip=$NODE_IP cpu=${CPU_TOTAL}m mem=${MEM_TOTAL}Mi -> $WEBAPP_URL"

# Sheetlium: a shared Docker network so pods can reach each other, and each
# deployment name becomes a round-robin DNS alias == a Service (single-daemon;
# real multi-host would need an overlay network).
SK_NET="${SK_NET:-sheeternetes}"
docker network inspect "$SK_NET" >/dev/null 2>&1 || docker network create "$SK_NET" >/dev/null 2>&1 || true
SK_SECRET_DIR="${SK_SECRET_DIR:-${TMPDIR:-/tmp}/sk-secrets}"; mkdir -p "$SK_SECRET_DIR"

# name of the docker container backing a pod
cname() { echo "sk_$1"; }

# The pod list from a heartbeat reply on stdin, as one line of JSON. Fails unless the
# reply is a single JSON object without "error" whose "pods" is a list of named pods.
# An empty list is a valid answer: this node should run nothing.
pods_from_reply() {
  jq -sce 'if length == 1 and (.[0] | type) == "object" and (.[0] | has("error") | not)
              and (.[0].pods | type) == "array"
              and all(.[0].pods[]; type == "object" and ((.name // "") | tostring) != "")
           then .[0].pods else error("no pod list") end' 2>/dev/null
}

# SheetGate: install a gateway config inside an nginx pod (stdin = config). Keep the
# previous file, `nginx -t`, roll back on failure; record the hash only after a reload.
SG_APPLIED=/etc/nginx/sheetgate.applied
# shellcheck disable=SC2016  # expanded inside the container, not here
SG_LOAD='set -e
conf=/etc/nginx/conf.d/default.conf
cat > /tmp/sheetgate.conf
cp "$conf" /tmp/sheetgate.prev 2>/dev/null || : > /tmp/sheetgate.prev
cp /tmp/sheetgate.conf "$conf"
if ! nginx -t -q; then cp /tmp/sheetgate.prev "$conf"; exit 1; fi
nginx -s reload
echo "$SG_HASH" > "$SG_APPLIED"'

while true; do
  # 1) report the pods we currently run (only ours, by node label), with the host
  #    ports docker actually published and the spec fingerprint they were started from
  running_json="$(
    docker ps --filter "label=sheeternetes.node=$NODE_NAME" \
      --format '{{.Label "sheeternetes.pod"}}|{{.ID}}|{{.Ports}}|{{.Label "sheeternetes.spec"}}' \
    | jq -R -s 'split("\n") | map(select(length>0) | split("|"))
                | map({name: .[0], phase: "Running", container_id: .[1], ports: .[2], spec: .[3]})'
  )"
  [ -z "$running_json" ] && running_json='[]'

  # 2) heartbeat + fetch desired state
  # The last line of $resp is the HTTP status, "000" if there was no reply.
  resp="$(curl -sSL -m 30 -w '\n%{http_code}' -X POST "$WEBAPP_URL" \
    -H 'Content-Type: application/json' \
    -d "$(jq -n \
          --arg t "$TOKEN" --arg n "$NODE_NAME" --arg ip "$NODE_IP" \
          --argjson cpu "$CPU_TOTAL" --argjson mem "$MEM_TOTAL" \
          --argjson pods "$running_json" \
          '{token:$t, node:$n, ip:$ip, cpu_total:$cpu, mem_total:$mem,
            pods:($pods | map(del(.spec)))}')" \
    || true)"
  status="${resp##*$'\n'}"
  reply="${resp%$'\n'*}"

  # Like a real kubelet, change nothing without a valid answer: no reply, an HTTP
  # error, a sign-in page served with status 200 and {"error": ...} say nothing about
  # which pods should run. Keep the containers and ask again on the next tick.
  if [[ "$status" != 2?? ]] || ! desired="$(printf '%s' "$reply" | pods_from_reply)"; then
    echo "[kubelet] no pod list from the apiserver (HTTP ${status:-000}): $(printf '%s' "$reply" | head -c 200 | tr -s '[:space:]' ' ') - keeping running pods, retrying in ${INTERVAL}s" >&2
    sleep "$INTERVAL"
    continue
  fi

  # 3) converge: start Running that are missing, remove Terminating.
  # Read the pod stream on FD 3 so docker commands in the body can't drain it.
  while read -r pod <&3; do
    name="$(echo "$pod"  | jq -r '.name')"
    want="$(echo "$pod"  | jq -r '.desired')"
    cn="$(cname "$name")"

    if [ "$want" = "Running" ]; then
      # spec changed (new ports, image, env...)? recreate. An apiserver that sends no
      # spec_hash (e.g. the Apps Script one) never triggers this.
      want_spec="$(echo "$pod" | jq -r '.spec_hash // ""')"
      have_spec="$(echo "$running_json" | jq -r --arg n "$name" \
        'map(select(.name==$n)) | if length>0 then .[0].spec else "-absent-" end')"
      if [ -n "$want_spec" ] && [ "$have_spec" != "-absent-" ] && [ "$want_spec" != "$have_spec" ]; then
        echo "[kubelet] spec changed for $name — recreating"
        docker rm -f "$cn" >/dev/null 2>&1 || true
      fi
      if ! docker ps -q -f "name=^${cn}$" | grep -q .; then
        image="$(echo "$pod" | jq -r '.image')"
        cmd="$(echo "$pod"   | jq -r '.command // ""')"
        cpu="$(echo "$pod"   | jq -r '.cpu_req // 100')"
        mem="$(echo "$pod"   | jq -r '.mem_req // 64')"
        deploy="$(echo "$pod" | jq -r '.deployment // empty')"
        # SICF native: an image stored IN the spreadsheet. Resolve it to a local
        # docker image (fetch layers from the apiserver, verify digests, docker load).
        case "$image" in
          sicf:*) image="$(python3 "$here/sicf.py" "$WEBAPP_URL" "$TOKEN" "$image")" \
                    || { echo "[kubelet] FAILED to resolve $image"; continue; } ;;
        esac
        # millicores -> docker's fractional --cpus, locale-independent (no awk)
        cpus="$((cpu / 1000)).$(printf '%03d' "$((cpu % 1000))")"
        # Sheetlium: join the shared net; alias = deployment name (the Service)
        net_args=(--network "$SK_NET")
        [ -n "$deploy" ] && net_args+=(--network-alias "$deploy")
        # env: comma-separated K=V pairs from the Deployment
        env_args=()
        env_spec="$(echo "$pod" | jq -r '.env // ""')"
        if [ -n "$env_spec" ] && [ "$env_spec" != "null" ]; then
          oldIFS="$IFS"; IFS=','
          for kv in $env_spec; do [ -n "$kv" ] && env_args+=(-e "$kv"); done
          IFS="$oldIFS"
        fi
        # secret_files: "secretName:/path,..." -> fetch Secret data, write to a node file, mount ro
        sec_args=()
        sec_spec="$(echo "$pod" | jq -r '.secret_files // ""')"
        if [ -n "$sec_spec" ] && [ "$sec_spec" != "null" ]; then
          secrets_json="$(curl -fsSL -m 30 "$WEBAPP_URL?token=$TOKEN&kind=secrets" 2>/dev/null || echo '{"items":[]}')"
          oldIFS="$IFS"; IFS=','
          for m in $sec_spec; do
            sname="${m%%:*}"; spath="${m#*:}"
            [ -z "$sname" ] || [ "$sname" = "$spath" ] && continue
            data="$(echo "$secrets_json" | jq -r --arg n "$sname" '.items[]|select(.name==$n)|.data')"
            [ -z "$data" ] || [ "$data" = "null" ] && { echo "[kubelet] secret '$sname' not found"; continue; }
            sfile="$SK_SECRET_DIR/${name}.${sname}"
            printf '%s' "$data" | base64 -d > "$sfile" 2>/dev/null || echo "[kubelet] bad base64 for secret $sname"
            sec_args+=(-v "$sfile:$spath:ro")
          done
          IFS="$oldIFS"
        fi
        # ports: "host:container/proto,..." as assigned by the scheduler -> docker -p
        # (SK_PUBLISH_ADDR pins the bind address, e.g. 127.0.0.1; default: all addresses)
        port_args=()
        port_spec="$(echo "$pod" | jq -r '.ports // ""')"
        if [ -n "$port_spec" ] && [ "$port_spec" != "null" ]; then
          oldIFS="$IFS"; IFS=','
          for pm in $port_spec; do
            [ -n "$pm" ] && port_args+=(-p "${SK_PUBLISH_ADDR:+$SK_PUBLISH_ADDR:}$pm")
          done
          IFS="$oldIFS"
        fi
        echo "[kubelet] run $name ($image)${port_spec:+ ports $port_spec}"
        docker rm -f "$cn" >/dev/null 2>&1 || true
        # command (if any) is run through a shell so quoting/loops survive
        if [ -n "$cmd" ] && [ "$cmd" != "null" ]; then
          docker run -d --name "$cn" \
            --label sheeternetes=1 --label "sheeternetes.pod=$name" \
            --label "sheeternetes.node=$NODE_NAME" --label "sheeternetes.spec=$want_spec" \
            "${net_args[@]}" ${env_args[@]+"${env_args[@]}"} ${sec_args[@]+"${sec_args[@]}"} \
            ${port_args[@]+"${port_args[@]}"} \
            --cpus "$cpus" --memory "${mem}m" \
            "$image" sh -c "$cmd" >/dev/null || echo "[kubelet] FAILED to start $name"
        else
          docker run -d --name "$cn" \
            --label sheeternetes=1 --label "sheeternetes.pod=$name" \
            --label "sheeternetes.node=$NODE_NAME" --label "sheeternetes.spec=$want_spec" \
            "${net_args[@]}" ${env_args[@]+"${env_args[@]}"} ${sec_args[@]+"${sec_args[@]}"} \
            ${port_args[@]+"${port_args[@]}"} \
            --cpus "$cpus" --memory "${mem}m" \
            "$image" >/dev/null || echo "[kubelet] FAILED to start $name"
        fi
      fi
      # SheetGate: a gateway pod carries its rendered config; hot-load it when the
      # hash differs from the last one nginx accepted (validated first, rolled back on error)
      gw_hash="$(echo "$pod" | jq -r '.gateway_config_hash // ""')"
      if [ -n "$gw_hash" ] && docker ps -q -f "name=^${cn}$" | grep -q .; then
        applied="$(docker exec "$cn" cat "$SG_APPLIED" 2>/dev/null || true)"
        if [ "$applied" != "$gw_hash" ]; then
          if echo "$pod" | jq -r '.gateway_config' \
             | docker exec -i -e SG_HASH="$gw_hash" -e SG_APPLIED="$SG_APPLIED" "$cn" sh -c "$SG_LOAD" \
               >/dev/null 2>"$SK_SECRET_DIR/.sheetgate.err"; then
            echo "[kubelet] gateway $(echo "$pod" | jq -r '.gateway') config $gw_hash loaded into $name"
          else   # (on first boot this can just be nginx still starting; retried next tick)
            echo "[kubelet] gateway config $gw_hash not loaded into $name: $(tail -c 300 "$SK_SECRET_DIR/.sheetgate.err" | tr '\n' ' ')"
          fi
        fi
      fi
    elif [ "$want" = "Terminating" ]; then
      if docker ps -aq -f "name=^${cn}$" | grep -q .; then
        echo "[kubelet] stop $name"
        docker rm -f "$cn" >/dev/null 2>&1 || true
      fi
    fi
  done 3< <(echo "$desired" | jq -c '.[]')

  # 4) garbage-collect pods no longer desired at all (only ours)
  desired_names="$(echo "$desired" | jq -r '.[].name')"
  while read -r have <&3; do
    [ -z "$have" ] && continue
    if ! echo "$desired_names" | grep -qx "$have"; then
      echo "[kubelet] gc $have"
      docker rm -f "$(cname "$have")" >/dev/null 2>&1 || true
    fi
  done 3< <(docker ps --filter "label=sheeternetes.node=$NODE_NAME" --format '{{.Label "sheeternetes.pod"}}')

  sleep "$INTERVAL"
done
