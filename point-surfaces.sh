#!/usr/bin/env bash
# Point the four gateway surfaces at where the servers run, then check each refuses a caller without its key.
#   ./point-surfaces.sh                                      # standalone: read the URLs from both ngrok agents (:4041, :4042)
#   ./point-surfaces.sh <booking> <frontdesk> <stock> <pharmacy>   # base URLs, e.g. the Lab paths
# Needs the fabric CLI signed in to both gateways. FABRIC_A / FABRIC_B name the CLI contexts
# (default: the current context for gateway A, "hollybrook" for gateway B).
set -euo pipefail
cd "$(dirname "$0")"
A=(fabric agent-gateway ${FABRIC_A:+-c "$FABRIC_A"})
B=(fabric agent-gateway -c "${FABRIC_B:-hollybrook}")

if [ $# -eq 4 ]; then
  BK=$1 FD=$2 ST=$3 PH=$4; NGROK=
else
  # Larkspur's ngrok agent is on :4041, Hollybrook's on :4042, two tunnels each.
  url() { curl -s "localhost:$1/api/tunnels" | jq -r --arg n "$2" '.tunnels[]|select(.name==$n).public_url' || true; }
  for _ in $(seq 1 20); do
    BK=$(url 4041 booking) FD=$(url 4041 frontdesk) ST=$(url 4042 stock) PH=$(url 4042 pharmacy); NGROK=1
    [ -n "$BK" ] && [ -n "$FD" ] && [ -n "$ST" ] && [ -n "$PH" ] && break; sleep 1
  done
  [ -n "$BK" ] && [ -n "$FD" ] && [ -n "$ST" ] && [ -n "$PH" ] || { echo "tunnels not up: start both ngrok agents (see README)"; exit 1; }
fi

point() {  # gateway A|B, surface name, target URL
  local G; if [ "$1" = A ]; then G=("${A[@]}"); else G=("${B[@]}"); fi
  "${G[@]}" surfaces update "$2" --set "target.endpoint=$3" 2>&1 | tail -1
  # The canvas keeps its own copy of the endpoint; a dashboard save would restore a stale one.
  local n; n=$("${G[@]}" -o json surfaces get "$2" 2>/dev/null | jq -c --arg u "$3" '.canvas.nodes // empty | [.[] | if .id=="target" then .config.endpoint=$u else . end]')
  [ -n "$n" ] && "${G[@]}" surfaces update "$2" --set "canvas.nodes=$n" 2>&1 | tail -1
  return 0
}
point A "Larkspur Booking MCP" "$BK/mcp"
point A "Larkspur Front Desk" "$FD"
point B "Hollybrook Stock MCP" "$ST/mcp"
point B "Hollybrook Pharmacy" "$PH"

# Each server must refuse a caller without its key, or the gateway is not the only door.
for u in "$BK/mcp" "$FD/" "$ST/mcp" "$PH/"; do
  c=$(curl -s -o /dev/null -w '%{http_code}' "$u"); [ "$c" = 401 ] || { echo "BACK DOOR OPEN: $u ($c)"; exit 1; }
done; echo "back doors closed"

if [ -n "$NGROK" ] && [ -f larkspur/.env ]; then  # the back-door break-it calls the booking server's own URL
  sed -i.bak "s#^BOOKING_SERVER_URL=.*#BOOKING_SERVER_URL=$BK/mcp#" larkspur/.env && rm larkspur/.env.bak
  docker compose up -d reception >/dev/null 2>&1 && echo "reception restarted with BOOKING_SERVER_URL=$BK/mcp"
fi
