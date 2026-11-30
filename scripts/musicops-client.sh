#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
MusicOps HTTP client

Environment:
  MUSICOPS_BASE_URL       Public MusicOps HTTPS origin
  MUSICOPS_API_TOKEN      Bearer token obtained through the approved handoff

Commands:
  help
  catalog [ACTION] [--full]
  contract ACTION
  get PATH
  action ACTION INPUT_JSON REQUEST_ID

Examples:
  musicops-client.sh catalog
  musicops-client.sh contract library.search
  musicops-client.sh get /health/ready
  musicops-client.sh action library.search '{"query":"Artist Song"}' search-001

The helper sends authenticated HTTP requests and does not access local library
files. Use the live contract before an unfamiliar action.
EOF
}

die() {
  printf 'musicops-client: %s\n' "$1" >&2
  exit 2
}

require_environment() {
  [[ -n "${MUSICOPS_BASE_URL:-}" ]] || die 'MUSICOPS_BASE_URL is required'
  [[ -n "${MUSICOPS_API_TOKEN:-}" ]] || die 'MUSICOPS_API_TOKEN is required'
}

request() {
  local method="$1"
  local path="$2"
  local body="${3:-}"
  local -a args=(-fsS -X "$method" -H "Authorization: Bearer $MUSICOPS_API_TOKEN")
  if [[ -n "$body" ]]; then
    args+=(-H 'Content-Type: application/json' --data "$body")
  fi
  curl "${args[@]}" "${MUSICOPS_BASE_URL%/}$path"
}

urlencode() {
  jq -nr --arg value "$1" '$value | @uri'
}

command_name="${1:-help}"
shift || true

case "$command_name" in
  help|-h|--help)
    usage
    ;;
  catalog)
    require_environment
    name=""
    full=false
    for argument in "$@"; do
      case "$argument" in
        --full) full=true ;;
        --*) die "unknown catalog option: $argument" ;;
        '') ;;
        *) [[ -z "$name" ]] || die 'catalog accepts at most one action name'; name="$argument" ;;
      esac
    done
    path='/actions'
    if [[ -n "$name" ]]; then
      path="/actions?name=$(urlencode "$name")"
    fi
    if [[ "$full" == true ]]; then
      if [[ "$path" == *'?'* ]]; then path+='&full=true'; else path+='?full=true'; fi
    fi
    request GET "$path"
    ;;
  contract)
    require_environment
    [[ $# -eq 1 ]] || die 'contract requires ACTION'
    request GET "/actions?name=$(urlencode "$1")&full=true"
    ;;
  get)
    require_environment
    [[ $# -eq 1 ]] || die 'get requires PATH'
    [[ "$1" == /* ]] || die 'get PATH must begin with /'
    request GET "$1"
    ;;
  action)
    require_environment
    [[ $# -eq 3 ]] || die 'action requires ACTION INPUT_JSON REQUEST_ID'
    jq -e . >/dev/null <<< "$2" || die 'INPUT_JSON must be valid JSON'
    body="$(jq -cn --arg action "$1" --argjson input "$2" --arg request_id "$3" '{action:$action,input:$input,request_id:$request_id}')"
    request POST /operations "$body"
    ;;
  *)
    die "unknown command: $command_name"
    ;;
esac
