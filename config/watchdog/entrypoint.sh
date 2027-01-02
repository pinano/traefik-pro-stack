#!/bin/sh

# =============================================================================
# Watchdog Entrypoint
# =============================================================================
# Translates second-based intervals into cron (minute) expressions and
# generates the root crontab, then launches crond in the foreground.
# Intervals longer than 59 minutes are converted to the "0 */H" form (cron
# minute values must be 0-59; a raw */N with N>60 is an invalid crontab that
# crond can reject as a whole, silencing EVERY check).
# =============================================================================

echo "🔄 Initializing Watchdog Cron configuration..."

CRONTAB_FILE="/etc/crontabs/root"
echo "# Watchdog Auto-Generated Crontab" > "$CRONTAB_FILE"

# add_cron <script> <interval-seconds>
# Minute steps up to 59; longer intervals become hourly steps (max 23h,
# otherwise fall back to the 59-minute step).
add_cron() {
    script=$1
    min=$(( ${2:-300} / 60 ))
    [ "$min" -lt 1 ] && min=1
    if [ "$min" -gt 59 ]; then
        hours=$(( min / 60 ))
        if [ $(( min % 60 )) -eq 0 ] && [ "$hours" -le 23 ]; then
            echo "0 */${hours} * * * ${script}" >> "$CRONTAB_FILE"
            return
        fi
        min=59
    fi
    echo "*/${min} * * * * ${script}" >> "$CRONTAB_FILE"
}

add_cron /check-system.sh  "${WATCHDOG_SYSTEM_CHECK_INTERVAL:-300}"
add_cron /check-traefik.sh "${WATCHDOG_TRAEFIK_CHECK_INTERVAL:-300}"
add_cron /check-dns.sh     "${WATCHDOG_DNS_CHECK_INTERVAL:-21600}"

# Certificates check (Daily at midnight)
echo "0 0 * * * /check-certs.sh" >> "$CRONTAB_FILE"

# CrowdSec checks (Conditional)
if [ "${CROWDSEC_ENABLED:-true}" != "false" ]; then
    add_cron /check-crowdsec.sh "${WATCHDOG_CROWDSEC_CHECK_INTERVAL:-3600}"
else
    echo "⚠️ CrowdSec check is DISABLED."
fi

# Captcha key health: registered unconditionally so the cron line stays
# stable even if captcha_keys.csv appears later without a watchdog recreate
# (the check itself exits immediately when there is nothing to probe).
add_cron /check-captcha.sh "${WATCHDOG_CAPTCHA_CHECK_INTERVAL:-21600}"

echo "✅ Crontab generated successfully:"
cat "$CRONTAB_FILE"
echo ""
echo "🚀 Starting Cron Daemon (crond)..."

# Run crond in foreground with log level 2 (logs to stderr)
exec crond -f -l 2
