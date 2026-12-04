#!/system/bin/sh
# Event script invoked by toybox dhcp (-s /system/bin/dhcp-script.sh).
# Env vars provided by toybox dhcp: interface, ip, subnet, router, dns.

EVENT="${1:-}"
IFACE="${interface:-wlan0}"

case "$EVENT" in
    deconfig)
        ifconfig "$IFACE" 0.0.0.0 up 2>/dev/null || true
        ;;
    bound|renew)
        if [ -n "${ip:-}" ]; then
            if [ -n "${subnet:-}" ]; then
                ifconfig "$IFACE" "$ip" netmask "$subnet" up
            else
                ifconfig "$IFACE" "$ip" up
            fi
        fi

        if [ -n "${router:-}" ]; then
            GW="${router%% *}"
            if [ -n "$GW" ] && [ -x /system/bin/set_default_gw ]; then
                /system/bin/set_default_gw "$IFACE" "$GW"
            fi
        fi

        if [ -n "${dns:-}" ]; then
            mkdir -p /etc
            : > /etc/resolv.conf
            FIRST_DNS=""
            for d in $dns; do
                echo "nameserver $d" >> /etc/resolv.conf
                [ -z "$FIRST_DNS" ] && FIRST_DNS="$d"
            done
            if [ -n "$FIRST_DNS" ]; then
                setprop net.dns1 "$FIRST_DNS" 2>/dev/null || true
            fi
        fi
        ;;
esac

exit 0
