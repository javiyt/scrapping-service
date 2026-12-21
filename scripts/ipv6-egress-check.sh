#!/usr/bin/env bash
# =============================================================================
# ipv6-egress-check.sh — Detect (and optionally repair) broken IPv6 egress.
# =============================================================================
# Usage:
#   ./scripts/ipv6-egress-check.sh            # report IPv6 egress health
#   ./scripts/ipv6-egress-check.sh --fix      # disable IPv6 on NM connections
#   ./scripts/ipv6-egress-check.sh --restore  # re-enable IPv6 (method auto)
#
# Environment:
#   IPV6_PROBE_URL      dual-stack URL used for the egress probe
#                       (default: https://www.cloudflare.com)
#   IPV6_PROBE_TIMEOUT  probe timeout in seconds (default: 8)
#
# Background (2026-12-20 Raspberry Pi incident): the host advertised an IPv6
# default route via Router Advertisement but only received ULA addresses
# (fd00::/8 — not routable on the public Internet, no global 2000::/3 prefix).
# IPv6 egress was a blackhole: every dual-stack request that tried AAAA first
# hung until its connect budget expired (~132 failed fetches, zero successes
# for dual-stack feeds), while IPv4 worked fine.  Clients without happy
# eyeballs (httpx/httpcore, Firefox, ...) cannot recover on their own, so the
# reliable mitigation is to stop using broken IPv6 — or to give the router a
# real IPv6 prefix.
#
# Run this on the *host* (it inspects host networking).  Inside a container
# with host networking it sees the same state; with bridge networking it sees
# the container's own (usually IPv4-only) netns.
#
# Exit codes (check mode):
#   0 — IPv6 egress healthy, or no IPv6 egress configured at all
#   1 — broken IPv6 egress detected (announced route, no working path)
# =============================================================================

set -euo pipefail

PROBE_URL="${IPV6_PROBE_URL:-https://www.cloudflare.com}"
PROBE_TIMEOUT="${IPV6_PROBE_TIMEOUT:-8}"

header() {
    echo ""
    echo "═══════════════════════════════════════════════════════════════"
    echo "  $1"
    echo "═══════════════════════════════════════════════════════════════"
}

# A global unicast address (2000::/3) starts with hex digit 2 or 3.
# ULA (fd00::/8) and link-local (fe80::/10) addresses do NOT count — they
# are exactly the kind that make IPv6 look "configured" while egress is dead.
has_global_ipv6() {
    local addrs
    addrs="$(ip -6 addr show 2>/dev/null || true)"
    [[ $addrs =~ inet6\ (2|3)[0-9a-f]*: ]]
}

has_default_route_v6() {
    local routes
    routes="$(ip -6 route show default 2>/dev/null || true)"
    [ -n "$routes" ]
}

probe_ipv6() {
    curl -6 -sS -o /dev/null -m "$PROBE_TIMEOUT" "$PROBE_URL" >/dev/null 2>&1
}

run_check() {
    header "IPv6 egress check"

    if ! has_global_ipv6 && ! has_default_route_v6; then
        echo "  ✓ No IPv6 addressing and no IPv6 default route"
        echo "    → IPv4-only egress; nothing to break"
        return 0
    fi

    if has_global_ipv6; then
        echo "  · Global IPv6 address (2000::/3): yes"
    else
        echo "  · Global IPv6 address (2000::/3): NO (only ULA/link-local)"
    fi
    if has_default_route_v6; then
        echo "  · IPv6 default route: yes"
    else
        echo "  · IPv6 default route: no"
    fi

    if probe_ipv6; then
        echo "  ✓ IPv6 egress probe to $PROBE_URL succeeded (≤${PROBE_TIMEOUT}s)"
        return 0
    fi

    echo "  ✗ IPv6 egress probe to $PROBE_URL failed within ${PROBE_TIMEOUT}s"
    echo ""
    echo "  Broken IPv6 egress: an IPv6 path is announced but traffic"
    echo "  blackholes.  Clients that prefer AAAA (httpx, Firefox, ...) hang"
    echo "  until their connect budget expires instead of falling back to IPv4."
    echo ""
    echo "  Mitigation:  scripts/ipv6-egress-check.sh --fix"
    echo "               (disables IPv6 on active NetworkManager connections;"
    echo "                may briefly interrupt the network — and your SSH"
    echo "                session if you are remote.  Needs NM write access;"
    echo "                prefix with sudo if polkit requires it.)"
    echo "  Proper fix:  give the router a real IPv6 prefix (global 2000::/3)"
    echo "               instead of advertising a default route with only ULA."
    return 1
}

# Set ipv6.method on active NetworkManager ethernet/wireless connections.
# Handles the \: escaping that nmcli -t applies to names containing colons.
set_ipv6_method() {
    local method="$1"
    header "Set ipv6.method=$method on active NM connections"

    if ! command -v nmcli >/dev/null 2>&1; then
        echo "  ✗ nmcli not found — this host does not use NetworkManager"
        return 1
    fi

    local line name type changed=0
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        name="${line%%:*}"
        type="${line##*:}"
        name="${name//\\:/:}"
        case "$type" in
            802-3-ethernet|802-11-wireless)
                echo "  · $name → ipv6.method $method"
                nmcli con mod "$name" "ipv6.method" "$method"
                # Reactivate so the new method applies without a reboot.
                # This can briefly drop the network (and an SSH session
                # running this script).
                if nmcli con up "$name" >/dev/null 2>&1; then
                    echo "    ✓ reactivated"
                else
                    echo "    ✗ reactivate failed — reconnect manually or reboot"
                fi
                changed=1
                ;;
        esac
    done < <(nmcli -t -f NAME,TYPE con show --active 2>/dev/null)

    if [ "$changed" -eq 0 ]; then
        echo "  · No active ethernet/wireless connections found — nothing to do"
        return 0
    fi

    echo ""
    run_check
}

case "${1:-}" in
    --fix)
        set_ipv6_method disabled
        ;;
    --restore)
        set_ipv6_method auto
        ;;
    "")
        run_check
        ;;
    *)
        echo "Usage: $0 [--fix|--restore]" >&2
        exit 2
        ;;
esac