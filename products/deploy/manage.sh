#!/usr/bin/env bash
# One rootless Quadlet interface for every PaaS-sourced MCP product.
# Usage: manage.sh list | PRODUCT {install|status|smoke|backup|restore|upgrade|uninstall} [options]
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
DEPLOY=$REPO/products/deploy
# shellcheck source=../../../scripts/lib/quadlet-lib.sh
. "$REPO/scripts/lib/quadlet-lib.sh"
# shellcheck source=release-gate.sh
. "$DEPLOY/release-gate.sh"

if [[ ${1:-} == list ]]; then
  python3 "$DEPLOY/shared/catalog.py" list
  exit 0
fi
PRODUCT=${1:-}
ACTION=${2:-}
[[ -n $PRODUCT && -n $ACTION ]] || ql_die "usage: $0 list | PRODUCT {install|status|smoke|backup|restore|upgrade|uninstall}"
shift 2
mapfile -d '' -t META < <(python3 "$DEPLOY/shared/catalog.py" get "$PRODUCT")
((${#META[@]} == 5)) || ql_die "unknown product: $PRODUCT"
PACKAGE=${META[0]}
MODULE=${META[1]}
DEFAULT_PORT=${META[2]}
INSTALLER=${META[4]}
APP=$PRODUCT-mcp-admin
UNIT=$APP.service
VOLUME=${APP//-/_}_data
ENV_FILE=$HOME/.config/$APP/$APP.env
QDIR=${QL_QUADLET_DIR:-$HOME/.config/containers/systemd}
export QL_APP=$APP

if [[ $INSTALLER == headscale ]]; then
  case $ACTION in
    install|smoke|backup|restore|upgrade|uninstall)
      exec "$DEPLOY/headscale/scripts/$ACTION.sh" "$@" ;;
    status)
      [[ -f $ENV_FILE ]] || ql_die "$ENV_FILE not found"
      ql_env_load "$ENV_FILE"
      BIND=$(ql_env_get MCP_ADMIN_BIND)
      PORT=$(ql_env_get MCP_ADMIN_PORT)
      systemctl --user status "$UNIT" --no-pager
      exec curl -fsS "http://$BIND:$PORT/healthz" ;;
    *) ql_die "unknown action $ACTION" ;;
  esac
fi

read_settings() {
  [[ -f $ENV_FILE ]] || ql_die "$ENV_FILE not found; run '$0 $PRODUCT install' first"
  ql_env_load "$ENV_FILE"
  BIND=$(ql_env_get MCP_ADMIN_BIND)
  PORT=$(ql_env_get MCP_ADMIN_PORT)
  python3 "$DEPLOY/shared/validate_env.py" "$BIND" "$PORT" || ql_die "invalid bind settings"
}

case $ACTION in
  install)
    sets=() no_start=0 release_manifest='' source_checkout=''
    while (($#)); do
      case $1 in
        --port) sets+=("MCP_ADMIN_PORT=${2:?--port needs a value}"); shift ;;
        --bind) sets+=("MCP_ADMIN_BIND=${2:?--bind needs an address}"); shift ;;
        --backend-network) sets+=("MCP_BACKEND_NETWORK=${2:?--backend-network needs a network name}"); shift ;;
        --ssrf-mode) sets+=("WEBHOOK_SECURITY_MODE=${2:?--ssrf-mode needs strict, moderate or permissive}"); shift ;;
        --memory) sets+=("MCP_MEMORY_LIMIT=${2:?--memory needs a size such as 1g}"); shift ;;
        --origins) sets+=("MCP_ADMIN_ALLOWED_ORIGINS=${2?--origins needs a comma-separated list (empty clears it)}"); shift ;;
        --origin-mode) sets+=("MCP_ADMIN_ORIGIN_MODE=${2:?--origin-mode needs report-only or enforce}"); shift ;;
        --gateway-connections) sets+=("MCP_GATEWAY_MAX_CONNECTIONS_PER_PROFILE=${2:?--gateway-connections needs 2..1024}"); shift ;;
        --gateway-streams) sets+=("MCP_GATEWAY_MAX_STREAMS_PER_PROFILE=${2:?--gateway-streams needs a number}"); shift ;;
        --gateway-timeout) sets+=("MCP_GATEWAY_POOL_TIMEOUT_SECONDS=${2:?--gateway-timeout needs seconds}"); shift ;;
        --rebuild) ql_die "installer builds are disabled; use a reviewed immutable release image" ;;
        --no-build) : ;;
        --release-manifest) release_manifest=${2:?--release-manifest needs a file}; shift ;;
        --source-checkout) source_checkout=${2:?--source-checkout needs a directory}; shift ;;
        --skip-release-signature) MCP_RELEASE_UNSIGNED=1 ;;
        --no-start) no_start=1 ;;
        --dry-run) export QL_DRY_RUN=1 ;;
        *) ql_die "unknown install option $1" ;;
      esac
      shift
    done
    DRY=${QL_DRY_RUN:-0}
    command -v curl >/dev/null || ql_die "curl not found"
    command -v python3 >/dev/null || ql_die "python3 not found"
    ql_require_rootless
    mcp_release_gate "$APP" "$PRODUCT" "$release_manifest" "$source_checkout"
    IMAGE=$RELEASE_IMAGE_ID
    mcp_release_check_active_collision "$APP" "$UNIT" "$QDIR"
    ql_preflight 4.9
    WORK=$(mktemp -d "${TMPDIR:-/tmp}/$APP-install.XXXXXX")
    ql_cleanup work rm -rf "$WORK"
    # Only a new Odoo installation opts in to the 20-account memory allowance.
    # Existing env files (including legacy ones without a memory key) retain their limit.
    default_memory=1g
    [[ $PRODUCT != odoo ]] || default_memory=3g
    printf 'MCP_ADMIN_BIND=127.0.0.1\nMCP_ADMIN_PORT=%s\nMCP_BACKEND_NETWORK=\nWEBHOOK_SECURITY_MODE=strict\nMCP_MEMORY_LIMIT=%s\n' "$DEFAULT_PORT" "$default_memory" >"$WORK/example.env"
    envsrc=$WORK/$APP.env
    if [[ -f $ENV_FILE ]]; then cp -- "$ENV_FILE" "$envsrc"; else cp -- "$WORK/example.env" "$envsrc"; fi
    chmod 600 "$envsrc"
    for kv in "${sets[@]}"; do
      QL_DRY_RUN=0 ql_env_set "$envsrc" "${kv%%=*}" "${kv#*=}"
    done
    ql_env_load "$envsrc"
    # Units installed before the memory ceiling existed get the default written into their env file.
    if [[ -z $(ql_env_get MCP_MEMORY_LIMIT '') ]]; then
      QL_DRY_RUN=0 ql_env_set "$envsrc" MCP_MEMORY_LIMIT 1g
      ql_env_load "$envsrc"
    fi
    MEMORY=$(ql_env_get MCP_MEMORY_LIMIT)
    runtime=("MCP_MEMORY_LIMIT=$MEMORY")
    for key in MCP_ADMIN_ALLOWED_ORIGINS MCP_ADMIN_ORIGIN_MODE MCP_GATEWAY_MAX_CONNECTIONS_PER_PROFILE \
        MCP_GATEWAY_MAX_STREAMS_PER_PROFILE MCP_GATEWAY_POOL_TIMEOUT_SECONDS; do
      runtime+=("$key=$(ql_env_get "$key" '')")
    done
    python3 "$DEPLOY/shared/validate_env.py" --runtime "${runtime[@]}" || ql_die "invalid runtime settings"
    BIND=$(ql_env_get MCP_ADMIN_BIND)
    PORT=$(ql_env_get MCP_ADMIN_PORT)
    BACKEND_NETWORK=$(ql_env_get MCP_BACKEND_NETWORK '')
    SSRF_MODE=$(ql_env_get WEBHOOK_SECURITY_MODE strict)
    python3 "$DEPLOY/shared/validate_env.py" "$BIND" "$PORT" || ql_die "invalid bind settings"
    [[ $SSRF_MODE == strict || $SSRF_MODE == moderate || $SSRF_MODE == permissive ]] \
      || ql_die "invalid SSRF mode: use strict, moderate or permissive"
    if [[ -n $BACKEND_NETWORK ]]; then
      [[ $BACKEND_NETWORK =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || ql_die "invalid backend network name"
      [[ $BACKEND_NETWORK != "$APP-net" ]] || ql_die "backend network is already attached"
      podman network exists "$BACKEND_NETWORK" || ql_die "backend network $BACKEND_NETWORK does not exist"
    fi
    [[ $BIND == 127.0.0.1 ]] || ql_warn "GUI is reachable on $BIND; use a trusted HTTPS reverse proxy"
    ql_check_container_collision "$APP" "$UNIT"
    published=$(sed -n 's/^PublishPort=//p' "$QDIR/$APP.container" 2>/dev/null || true)
    if [[ $published != "$BIND:$PORT:8080" || $(systemctl --user is-active "$UNIT" 2>/dev/null || true) != active ]] \
      && command -v ss >/dev/null && [[ -n $(ss -ltnH "sport = :$PORT" 2>/dev/null || true) ]]; then
      ql_die "port $PORT is already in use; choose --port"
    fi
    mkdir -p "$WORK/src" "$WORK/out"
    for ext in container volume network; do
      cp -- "$DEPLOY/shared/quadlet/product.$ext" "$WORK/src/$APP.$ext"
    done
    ql_render "$WORK/src" "$envsrc" "$DEPLOY/shared/quadlet/render-vars" "$WORK/out" \
      "PRODUCT=$PRODUCT" "APP=$APP" "IMAGE=$IMAGE" "VOLUME=$VOLUME" "ENV_FILE=$ENV_FILE" \
      "MCP_MEMORY_LIMIT=$MEMORY"
    if [[ -n $BACKEND_NETWORK ]]; then
      sed -i "/^Network=$APP\\.network$/a Network=$BACKEND_NETWORK" "$WORK/out/$APP.container"
    fi
    ql_dryrun "$WORK/out" --verify --ref-dir "$QDIR" || ql_die "Quadlet validation failed"
    for file in "$WORK/out"/*; do
      unit=$(ql_unit_for "$file")
      [[ -z $unit ]] || ql_check_unit_shadow "$unit" "$APP"
    done
    mcp_release_recheck "$APP" "$PRODUCT" "$release_manifest" "$source_checkout"
    ql_enable_linger
    ql_env_ensure "$WORK/example.env" "$ENV_FILE"
    env_changed=0
    if [[ $DRY != 1 ]] && ! cmp -s -- "$envsrc" "$ENV_FILE"; then
      install -m 600 -- "$envsrc" "$ENV_FILE"
      env_changed=1
    fi
    ql_pull_images "$WORK/out"
    ql_secret_ensure "$APP-jwt-secret" random:64
    ql_secret_ensure "$APP-password" random:32
    changed=$(ql_install_files "$WORK/out" "$APP" --prune)
    [[ -z $changed ]] || ql_info "changed: $(tr '\n' ' ' <<<"$changed")"
    if [[ $DRY == 1 ]]; then ql_info "dry-run complete; no deployment changed"; exit 0; fi
    ((env_changed == 0)) || ql_mark_changed "$APP" "$UNIT"
    if ((no_start)); then
      systemctl --user daemon-reload
      ql_info "installed; start with systemctl --user start $UNIT"
      exit 0
    fi
    ql_apply_units "$APP" "$UNIT"
    ql_wait_container_healthy "$APP" 180 || ql_die "$APP did not become healthy"
    "$0" "$PRODUCT" smoke
    ql_info "$PRODUCT MCP is running at http://$BIND:$PORT/"
    ;;
  status)
    read_settings
    systemctl --user status "$UNIT" --no-pager
    curl -fsS "http://$BIND:$PORT/healthz"
    ;;
  smoke)
    read_settings
    python3 "$DEPLOY/shared/smoke.py" "$APP" "http://$BIND:$PORT"
    ;;
  backup|restore|upgrade|uninstall)
    exec "$DEPLOY/shared/lifecycle.sh" "$PRODUCT" "$ACTION" "$@"
    ;;
  *) ql_die "unknown action $ACTION" ;;
esac
