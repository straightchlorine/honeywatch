#!/usr/bin/env bash
# Stress a worktree's API with k6 while sessions are written, all under prod's limits.
#
#   stress.sh <worktree> [stress|smoke]
#
# Needs the bench Postgres, migrated with that worktree (bench.sh up, restore, prepare).
# Prints waiting times per number of visitors and per page. Exits 1 when a request or a
# write fails, a list comes back without its folds, Postgres is killed for memory, or a
# counter on sessions does not match its child rows. nginx is left out, so every visit
# reaches the API: prod's 10 s cache makes the same traffic lighter.
set -euo pipefail

HERE="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
[ -d "${1:-}/api" ] || { sed -n 2,11p "$0"; exit 1; }
TREE="$(cd "$1" && pwd)"
PROFILE="${2:-stress}"
PORT="${BENCH_API_PORT:-5061}"
eval "$("$HERE/bench.sh" env)"
API="$BENCH_NAME-api"
OUT="$HERE/results/stress-$(date +%Y%m%d-%H%M%S)-$(basename "$TREE").json"
mkdir -p "$HERE/results"

docker build -q -t "$API" "$TREE/api" >/dev/null
"$HERE/bench.sh" restart    # a new cgroup, so the memory numbers are this run's

CGROUP="/sys/fs/cgroup/system.slice/docker-$(docker inspect -f '{{.Id}}' "$BENCH_NAME").scope"
PEAK="$(mktemp)"
watch_memory() {
  local top=0 now
  while now=$(awk '/^(anon|shmem) /{s+=$2} END{print int(s/1048576)}' "$CGROUP/memory.stat"); do
    if [ "$now" -gt "$top" ]; then top=$now; echo "$top" >"$PEAK"; fi
    sleep 0.3
  done
}
watch_memory 2>/dev/null & memory=$!

(cd "$TREE/ingestor" && PYTHONPATH=. exec uv run -q python "$HERE/ingest.py") & ingest=$!

cleanup() {
  kill "$memory" "$ingest" 2>/dev/null || true
  docker rm -f "$API" >/dev/null 2>&1 || true
  rm -f "$PEAK"
}
trap cleanup EXIT

# The limits and hardening of the api service in docker-compose.prod.yml.
docker run -d --name "$API" --memory 512m --cpus 1.0 --pids-limit 100 --read-only --tmpfs /tmp \
  --cap-drop ALL --security-opt no-new-privileges -p "127.0.0.1:$PORT:5000" \
  -e ENVIRONMENT=production -e FLASK_SECRET_KEY=bench-only-0123456789abcdef0123456789abcdef \
  -e POSTGRES_USER=honeywatch_api -e POSTGRES_PASSWORD=bench -e POSTGRES_DB="$POSTGRES_DB" \
  -e POSTGRES_HOST="$(docker inspect -f '{{.NetworkSettings.Networks.bridge.IPAddress}}' "$BENCH_NAME")" \
  "$API" >/dev/null

for _ in $(seq 60); do curl -sf -o /dev/null "localhost:$PORT/health/ready" && break; sleep 0.5; done
curl -sf -o /dev/null "localhost:$PORT/health/ready" || { docker logs --tail 20 "$API" >&2; exit 1; }

failed=0
k6 run -q -e "BASE_URL=http://127.0.0.1:$PORT" -e "PROFILE=$PROFILE" -e "OUT=$OUT" "$HERE/k6/load.js" || failed=1

kill "$ingest" && wait "$ingest" || failed=1
killed=$(awk '/^oom_kill /{print $2}' "$CGROUP/memory.events")
echo "Postgres memory: peak $(cat "$PEAK") MB without file cache, processes killed: $killed"

wrong=$("$HERE/bench.sh" psql -tA <<'SQL'
select count(*) from sessions s
left join (select session_id, count(*) n, count(*) filter (where success) ok
           from auth_attempts group by 1) a on a.session_id = s.id
left join (select session_id, count(*) n from commands group by 1) c on c.session_id = s.id
left join ssh_clients v on v.session_id = s.id
where (s.n_auth_attempts, s.n_auth_success, s.n_commands, s.client_version)
      is distinct from (coalesce(a.n, 0), coalesce(a.ok, 0), coalesce(c.n, 0), v.client_version);
SQL
)
echo "sessions with a wrong counter: $wrong"
"$HERE/bench.sh" psql -c "delete from sessions where sensor = 'bench'"

if [ "$failed" = 1 ] || [ "$killed" != 0 ] || [ "$wrong" != 0 ]; then echo "FAILED"; exit 1; fi
echo "passed; details in $OUT"
