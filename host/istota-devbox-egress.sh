#!/bin/bash
# Re-apply the devbox egress rules in DOCKER-USER: no devbox reaches link-local
# and cloud metadata, the Azure host agent, RFC 1918 or CGNAT addresses. The
# private-range block, the host-loopback block, the browser's rules, the VPN's, the
# tunnel's and the proxied listener's rule, further down, are the stack's other DOCKER-USER rules, kept here so one script
# owns the chain. The VM's-own-addresses rules are the one part in INPUT.
#
# Ported from the Ansible role's istota-devbox-iptables.sh.j2, with the same
# rules and the same three properties, each found on a live host:
#
#   - Position: `-I DOCKER-USER 1`, never `-A`. A user-defined chain stops at
#     its first terminal rule, and a stock dockerd before v28 seeds DOCKER-USER
#     with `-j RETURN`, so an appended rule is listed by `iptables -S` and never
#     evaluated (ISSUE-295).
#   - Convergence: each rule is deleted wherever it sits and re-inserted at the
#     front, so a host whose rules were appended by an older script is repaired
#     rather than reported fine by a presence check.
#   - `-w 5` on every call. dockerd programs iptables at start and this unit is
#     ordered after docker.service, so the xtables lock is contended here.
#
# Plain file, not a template: the subnet comes from the environment
# (ISTOTA_DEVBOX_SUBNET, from /srv/app/istota/host.env through the unit), and
# defaults to `[devbox] network_subnet`'s default. The two must agree, or
# every rule here is scoped to a range no container uses.
set -euo pipefail

is_ipv4() {
    local IFS=.
    local -a octets
    [[ "$1" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]] || return 1
    read -r -a octets <<< "$1"
    for octet in "${octets[@]}"; do
        [ "$((10#$octet))" -le 255 ] || return 1
    done
}

# An address is_ipv4 accepted, its octets without leading zeros, for comparing two.
canonical_ipv4() {
    local IFS=.
    local -a octets
    read -r -a octets <<< "$1"
    echo "$((10#${octets[0]})).$((10#${octets[1]})).$((10#${octets[2]})).$((10#${octets[3]}))"
}

is_port() {
    [[ "$1" =~ ^[1-9][0-9]{0,4}$ ]] && [ "$1" -le 65535 ]
}

# What no devbox and no browser reaches, and with HOST_PRIVATE_BLOCK no container.
PRIVATE_RANGES="169.254.0.0/16 168.63.129.16/32 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10"

DEVBOX_SUBNET_DEFAULT="172.30.0.0/24"
devbox_failed=0
SUBNET="${ISTOTA_DEVBOX_SUBNET:-$DEVBOX_SUBNET_DEFAULT}"
# A value iptables refuses would stop the script here, ahead of every other rule.
if ! [[ "$SUBNET" =~ ^[0-9.]+/[0-9]{1,2}$ ]] || ! is_ipv4 "${SUBNET%/*}" || [ "$((10#${SUBNET#*/}))" -gt 32 ]; then
    echo "ISTOTA_DEVBOX_SUBNET is an IPv4 CIDR, not '${SUBNET}'; using ${DEVBOX_SUBNET_DEFAULT}" >&2
    devbox_failed=1
    SUBNET="$DEVBOX_SUBNET_DEFAULT"
fi

remove_rules_commented() {
    iptables -w 5 -S "${2:-DOCKER-USER}" | { grep -F -- "--comment \"$1\"" || true; } \
        | sed 's/^-A /-D /' | while read -r rule; do
            # iptables' own output, re-read as arguments (the comment is quoted).
            eval "iptables -w 5 ${rule}"
        done
}

BROWSER_SUBNET_DEFAULT="172.29.0.0/24"
# An identifier, not a description: this exact string is how the script finds its
# own rules. A new value would strand every open rule on an upgrade, with its
# RETURN above the DROPs. Held by tests/test_host_units.py.
BROWSER_GRANT_COMMENT="istota-browser-grant: an address of a name in [browser] private_hosts"
browser_failed=0

browser_subnet="${ISTOTA_BROWSER_SUBNET:-$BROWSER_SUBNET_DEFAULT}"
if ! [[ "$browser_subnet" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.0/24$ ]] \
        || ! is_ipv4 "${browser_subnet%/24}"; then
    echo "ISTOTA_BROWSER_SUBNET is a x.y.z.0/24, not '${browser_subnet}'; using ${BROWSER_SUBNET_DEFAULT}" >&2
    browser_failed=1
    browser_subnet="$BROWSER_SUBNET_DEFAULT"
fi
browser_addr="${browser_subnet%.0/24}.2"
# docker/docker-compose.vpn.yml's container, on the same network.
vpn_addr="${browser_subnet%.0/24}.3"

# The firewall's half of a browser grant, which lives only in the config: the
# addresses those names resolve to now, from istota-stack, which reads it.
# Adds before it removes and writes nothing unchanged, because istota-browser-grants
# runs this on a timer and the rest of this script would open a gap each tick. An
# address that moved is dropped until the next run, and a name that will not resolve
# grants nothing.
refresh_browser_grants() {
    local stack="${ISTOTA_STACK_BIN:-/usr/local/sbin/istota-stack}" answer="" wanted="" entry current rule
    if [ -x "$stack" ]; then
        answer="$("$stack" browser-grant-addresses)" \
            || { echo "could not read the browser's private hosts; granting none" >&2; answer=""; }
    fi
    local gateway=""
    if [ -n "${HOST_GATEWAY_ADDR:-}" ] && is_ipv4 "$HOST_GATEWAY_ADDR"; then
        gateway="$(canonical_ipv4 "$HOST_GATEWAY_ADDR")"
    fi
    for entry in $answer; do
        if ! is_ipv4 "$entry"; then
            echo "browser-grant-addresses printed '${entry}', not an address; ignoring it" >&2
        elif [ -n "$gateway" ] && [ "$(canonical_ipv4 "$entry")" = "$gateway" ]; then
            # A grant names no port, so this would open every port on the Mac's loopback (#953).
            echo "browser-grant-addresses printed the host gateway; the browser may not reach it" >&2
        else
            wanted="${wanted} ${entry}/32"
        fi
    done
    current="$(iptables -w 5 -S DOCKER-USER | { grep -F -- "--comment \"${BROWSER_GRANT_COMMENT}\"" || true; })"
    for entry in $wanted; do
        grep -qF -- " -d ${entry} " <<<"$current" || iptables -w 5 -I DOCKER-USER 1 -s "$browser_addr" -d "$entry" \
            -m comment --comment "$BROWSER_GRANT_COMMENT" -j RETURN
    done
    while read -r rule; do
        [ -n "$rule" ] || continue
        entry="$(sed -n 's/.* -d \([0-9.\/]*\) .*/\1/p' <<<"$rule")"
        case " ${wanted} " in
            *" ${entry} "*) ;;
            *) eval "iptables -w 5 ${rule/#-A /-D }" ;;
        esac
    done <<<"$current"
}

if [ "${1:-}" = "--browser-grants" ]; then
    refresh_browser_grants
    exit 0
fi

# --- The local network (HOST_PRIVATE_BLOCK=1, off by default) ---
#
# Drops what a container opens to a private range, except the addresses in
# HOST_PRIVATE_ALLOW and port 53: Docker's resolver asks a non-loopback upstream
# from the container's address, and that upstream is often the local router.
# Only what leaves the compose bridges matches (`-i br-+ ! -o br-+`), so the
# containers' traffic to each other and to a published port passes, and so does the
# VM's own. The replies' RETURN is for a client or proxy on the local network, and
# matches the direction so that a connection a container opened before the block, or
# to an address since taken off the list, is dropped too.
#
# First of the DOCKER-USER sets, so it ends up behind the others, which decide
# before it: an entry here opens nothing to a devbox, to the browser or on the
# host gateway, and the ports in HOST_LOOPBACK_ALLOW and the browser's grants need
# no entry. The list is read whole before a rule changes. One that cannot be read
# allows nothing and an unknown switch value blocks, and both fail the unit. IPv4
# only, as the stack's networks are.
PRIVATE_COMMENT="istota-private: containers open private addresses only as listed"
private_failed=0
private_block="${HOST_PRIVATE_BLOCK:-0}"
# Written when a bad value here is all that failed the unit: the sets the browser and
# a proxied nginx rely on are in, so istota-stack does not take those two down.
EGRESS_GATED_MARK="${ISTOTA_EGRESS_GATED_MARK:-/run/istota-egress-gated-rules-in}"
private_allowed=()

if [ "$private_block" != "0" ]; then
    if [ "$private_block" != "1" ]; then
        echo "HOST_PRIVATE_BLOCK is 0 or 1, not '${private_block}'; blocking" >&2
        private_failed=1
    fi
    read -r -a entries <<< "$(printf '%s' "${HOST_PRIVATE_ALLOW:-}" | tr ',\n' '  ')"
    # bash before 4.4 calls an empty array unbound.
    for entry in ${entries[@]+"${entries[@]}"}; do
        if ! [[ "$entry" =~ ^([0-9.]+)(/([0-9]{1,2}))?(:([0-9]+))?$ ]]; then
            private_failed=1
        else
            address="${BASH_REMATCH[1]}" prefix="${BASH_REMATCH[3]:-32}" port="${BASH_REMATCH[5]}"
            if is_ipv4 "$address" && [ "$((10#$prefix))" -ge 1 ] && [ "$((10#$prefix))" -le 32 ] \
                    && { [ -z "$port" ] || is_port "$port"; }; then
                private_allowed+=("$(canonical_ipv4 "$address")/$((10#$prefix)) ${port}")
                continue
            fi
            private_failed=1
        fi
        echo "HOST_PRIVATE_ALLOW: '${entry}' is not ADDRESS[/PREFIX][:PORT] in IPv4; allowing none" >&2
        private_allowed=()
        break
    done
fi

private_rule() {
    iptables -w 5 -I DOCKER-USER 1 -i br-+ ! -o br-+ "$@" -m comment --comment "$PRIVATE_COMMENT"
}
rm -f "$EGRESS_GATED_MARK"
remove_rules_commented "$PRIVATE_COMMENT"
if [ "$private_block" != "0" ]; then
    for dest in $PRIVATE_RANGES; do
        private_rule -d "$dest" -j DROP
    done
    for entry in ${private_allowed[@]+"${private_allowed[@]}"}; do
        read -r dest port <<< "$entry"
        if [ -n "$port" ]; then
            private_rule -d "$dest" -p tcp --dport "$port" -j RETURN
        else
            private_rule -d "$dest" -j RETURN
        fi
    done
    private_rule -p udp --dport 53 -j RETURN
    private_rule -p tcp --dport 53 -j RETURN
    private_rule -m conntrack --ctdir REPLY -j RETURN
fi

ensure_drop() {
    local dest="$1"
    local comment="$2"
    while iptables -w 5 -C DOCKER-USER -s "$SUBNET" -d "$dest" \
            -m comment --comment "$comment" -j DROP 2>/dev/null; do
        iptables -w 5 -D DOCKER-USER -s "$SUBNET" -d "$dest" \
            -m comment --comment "$comment" -j DROP
    done
    iptables -w 5 -I DOCKER-USER 1 -s "$SUBNET" -d "$dest" \
        -m comment --comment "$comment" -j DROP
}

# The whole link-local /16: AWS serves instance DNS at 169.254.169.253 and ECS
# task credentials at 169.254.170.2 as well as metadata at .169.254.
ensure_drop "169.254.0.0/16" "istota-devbox: block link-local (incl. cloud metadata)"
# Azure's host agent, neither link-local nor RFC 1918.
ensure_drop "168.63.129.16/32" "istota-devbox: block Azure host agent"
ensure_drop "10.0.0.0/8" "istota-devbox: block 10.0.0.0/8"
ensure_drop "172.16.0.0/12" "istota-devbox: block 172.16.0.0/12"
ensure_drop "192.168.0.0/16" "istota-devbox: block 192.168.0.0/16"
# RFC 6598 carrier-grade NAT, and the range Tailscale hands out: on a VM that
# joins a tailnet the devbox would otherwise masquerade straight into it.
ensure_drop "100.64.0.0/10" "istota-devbox: block 100.64.0.0/10"

# --- The host's loopback (HOST_LOOPBACK_BLOCK=1, the local VM) ---
#
# Lima forwards its host gateway (HOST_GATEWAY_ADDR) to the Mac's loopback, so
# without this every container reaches the user's local databases and admin
# consoles. Dropped for every container, except the TCP ports in
# HOST_LOOPBACK_ALLOW (a model server on the Mac) and port 53: Lima serves DNS
# at the gateway itself, and a container on the default bridge (an image
# build's RUN step) resolves through it. The VM's own traffic is not forwarded
# and is not filtered.
#
# These rules land in front of the devbox drops, so their RETURNs exclude the
# devbox subnet, which then meets the drop below or its own. One comment on
# every rule, removed as a set first. Anything this cannot read fails the unit
# after applying what it can: an unreadable allow list allows no port, and an
# unknown switch value blocks. IPv4 only.
LOOPBACK_COMMENT="istota-host-loopback: containers reach the host gateway on allowed ports only"
loopback_failed=0

iptables -w 5 -S DOCKER-USER | { grep -F -- "--comment \"${LOOPBACK_COMMENT}\"" || true; } \
    | sed 's/^-A /-D /' | while read -r rule; do
        eval "iptables -w 5 ${rule}"
    done

loopback_block="${HOST_LOOPBACK_BLOCK:-0}"
if [ "$loopback_block" != "0" ] && [ -n "$loopback_block" ]; then
    if [ "$loopback_block" != "1" ]; then
        echo "HOST_LOOPBACK_BLOCK is 0 or 1, not '${loopback_block}'; blocking" >&2
        loopback_failed=1
    fi
    gateway="${HOST_GATEWAY_ADDR:-}"
    if ! is_ipv4 "$gateway"; then
        echo "HOST_LOOPBACK_BLOCK needs HOST_GATEWAY_ADDR, an IPv4 address, not '${gateway}'" >&2
        loopback_failed=1
    else
        allowed=""
        for port in $(printf '%s' "${HOST_LOOPBACK_ALLOW:-}" | tr ',' ' '); do
            if ! is_port "$port"; then
                echo "HOST_LOOPBACK_ALLOW: '${port}' is not a TCP port; allowing none" >&2
                loopback_failed=1
                allowed=""
                break
            fi
            allowed="${allowed} ${port}"
        done
        loopback_rule() {
            iptables -w 5 -I DOCKER-USER 1 -d "$gateway" "$@" -m comment --comment "$LOOPBACK_COMMENT"
        }
        loopback_rule -j DROP
        for port in $allowed; do
            loopback_rule ! -s "$SUBNET" -p tcp --dport "$port" -j RETURN
        done
        loopback_rule ! -s "$SUBNET" -p udp --dport 53 -j RETURN
        loopback_rule ! -s "$SUBNET" -p tcp --dport 53 -j RETURN
    fi
fi

# --- The browser (#884) ---
#
# The egress proxy in the browser container depends on Chrome honouring its flags,
# and code that escapes Chrome's sandbox could open its own sockets. These hold
# without Chrome's help. Scoped to the browser's one address, never the network:
# the daemon is on that network too and can take its default route through it.
# The replies' RETURN comes first because DOCKER-USER runs ahead of Docker's own
# conntrack accept, and the API answers the daemon and its published ports.
# After the loopback block, so these land in front of its RETURNs.
BROWSER_COMMENT="istota-browser: the browser reaches no private range but its grants"

remove_rules_commented "$BROWSER_COMMENT"
remove_rules_commented "$BROWSER_GRANT_COMMENT"

browser_rule() {
    iptables -w 5 -I DOCKER-USER 1 -s "$browser_addr" "$@" -m comment --comment "$BROWSER_COMMENT"
}
for dest in $PRIVATE_RANGES; do
    browser_rule -d "$dest" -j DROP
done
iptables -w 5 -I DOCKER-USER 1 -s "$browser_addr" -m conntrack --ctstate ESTABLISHED,RELATED \
    -m comment --comment "$BROWSER_COMMENT" -j RETURN
refresh_browser_grants

# --- The VPN for web reads ---
#
# gluetun lets its proxy connect to its local network, so code that got out of
# Chrome could ask it for the daemon's address. These hold it to public addresses,
# which costs it nothing: it connects to its WireGuard server alone, resolves inside
# the tunnel, and the tunnel's own addresses never cross this chain (measured).
# After the loopback block, whose DNS RETURNs it does not need, and after the
# browser's drops, which would match its own way to the proxy. The daemon is not
# matched. Written with the VPN off too: turning it on runs only --browser-grants,
# and Docker gives this address to nothing else.
VPN_COMMENT="istota-vpn: the browser reaches the VPN proxy, and the VPN no private range"

remove_rules_commented "$VPN_COMMENT"

vpn_rule() {
    iptables -w 5 -I DOCKER-USER 1 "$@" -m comment --comment "$VPN_COMMENT"
}
for dest in $PRIVATE_RANGES; do
    vpn_rule -s "$vpn_addr" -d "$dest" -j DROP
done
vpn_rule -s "$vpn_addr" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
vpn_rule -s "$browser_addr" -d "$vpn_addr" -p tcp --dport 8888 -j RETURN

# --- The public address's tunnel ---
#
# A route in Cloudflare's dashboard can name any address, and cloudflared connects
# to it. It is held to the internet, a resolver (Docker's asks a non-loopback one
# from the container's address) and nginx's public listener. That last rule is for
# a kernel that sends a bridge's own traffic through this chain; where one does not,
# nginx's port 80 is reachable too, which serves the same app. Matched on the bridge,
# whose name docker/docker-compose.tunnel.yml fixes: the address is Docker's to pick,
# and nginx, the one other container there, has no reason to connect out of it.
# After the loopback block, so these land in front of its RETURNs. Written with no
# tunnel too, since setting one up does not run this script.
TUNNEL_BRIDGE="br-istota-tun"
TUNNEL_COMMENT="istota-tunnel: the tunnel reaches nginx and the internet, and no private range"

remove_rules_commented "$TUNNEL_COMMENT"

tunnel_rule() {
    iptables -w 5 -I DOCKER-USER 1 -i "$TUNNEL_BRIDGE" "$@" -m comment --comment "$TUNNEL_COMMENT"
}
for dest in $PRIVATE_RANGES; do
    tunnel_rule -d "$dest" -j DROP
done
tunnel_rule -p udp --dport 53 -j RETURN
tunnel_rule -p tcp --dport 53 -j RETURN
tunnel_rule -o "$TUNNEL_BRIDGE" -p tcp --dport 8080 -j RETURN
tunnel_rule -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN

# --- The VM's own addresses (#903) ---
#
# Traffic to an address the VM holds is delivered through INPUT and never meets
# DOCKER-USER, so the browser and a devbox reached every listener on the VM
# (measured, on eth0 and on each bridge's gateway). Nothing they run needs one: the
# devbox's sockets are Unix ones, and Docker's resolver asks a loopback upstream from
# the VM's namespace. It asks any other upstream from the container's address
# (measured), so a resolver on a non-loopback address of the VM is cut off too.
# Everything either opens is dropped, on any address and protocol, and a browser
# grant does not open it. The VPN's address is held the same way. Replies to what the
# VM opened pass. The daemon is not matched. Only compose bridges match (`br-+`): with no devbox nothing here holds its
# subnet, and a real host in that range still reaches the VM over eth0. A published
# port needs nothing here: it is rewritten before FORWARD, and the private-range
# drops above see the container's address (measured).
# No apostrophe: iptables lists one as \', and this string has to find the rule again.
# Nor a changed word, for the same reason, though it leaves out the VPN.
VM_REACH_COMMENT="istota-vm-reach: a browser or devbox opens nothing to an address of this VM"

remove_rules_commented "$VM_REACH_COMMENT" INPUT

for source in "$SUBNET" "$browser_addr" "$vpn_addr"; do
    iptables -w 5 -I INPUT 1 -i br-+ -s "$source" -m conntrack ! --ctstate ESTABLISHED,RELATED \
        -m comment --comment "$VM_REACH_COMMENT" -j DROP
done
# The tunnel's container by the same rule, under its own comment.
remove_rules_commented "$TUNNEL_COMMENT" INPUT
iptables -w 5 -I INPUT 1 -i "$TUNNEL_BRIDGE" -m conntrack ! --ctstate ESTABLISHED,RELATED \
    -m comment --comment "$TUNNEL_COMMENT" -j DROP

# --- The proxied listener (INGRESS=proxied) ---
#
# Only the upstream proxy may reach the published nginx port: with
# `trusted_proxy_hops = 2` a client that reached nginx directly could forge the
# X-Forwarded-For the hop arithmetic reads, which defeats the per-IP login
# throttle. nginx's `allow`/`deny` is the readable rule; this one stays true if
# the template is edited. In DOCKER-USER, not INPUT, because a published port
# bypasses INPUT, and matched on conntrack's original destination, because by
# FORWARD the packet has been rewritten to the container's address and port.
# Every rule carries one comment, so a changed UPSTREAM_PROXY removes the old
# set before the new one is written. IPv4 only, like the rules above.
PROXIED_COMMENT="istota-proxied: only UPSTREAM_PROXY reaches the listener"

iptables -w 5 -S DOCKER-USER | { grep -F -- "--comment \"${PROXIED_COMMENT}\"" || true; } \
    | sed 's/^-A /-D /' | while read -r rule; do
        # iptables' own output, re-read as arguments (the comment is quoted).
        eval "iptables -w 5 ${rule}"
    done

if [ "${INGRESS:-}" = "proxied" ]; then
    listen_addr="${LISTEN_ADDR:?INGRESS=proxied needs LISTEN_ADDR}"
    listen_port="${LISTEN_PORT:-8080}"
    upstreams="$(printf '%s' "${UPSTREAM_PROXY:-}" | tr ',' ' ')"
    if [ -z "${upstreams// /}" ]; then
        echo "INGRESS=proxied needs UPSTREAM_PROXY" >&2
        exit 1
    fi
    match=(-p tcp -m conntrack --ctorigdst "$listen_addr" --ctorigdstport "$listen_port" --ctdir ORIGINAL)
    iptables -w 5 -I DOCKER-USER 1 "${match[@]}" -m comment --comment "$PROXIED_COMMENT" -j DROP
    for upstream in $upstreams; do
        iptables -w 5 -I DOCKER-USER 1 -s "$upstream" "${match[@]}" \
            -m comment --comment "$PROXIED_COMMENT" -j RETURN
    done
fi

[ "$loopback_failed" = 0 ] && [ "$browser_failed" = 0 ] && [ "$devbox_failed" = 0 ] || exit 1
if [ "$private_failed" != 0 ]; then
    : > "$EGRESS_GATED_MARK"
    exit 1
fi
