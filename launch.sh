#!/bin/bash
# Pandora Universal Startup - Cubic/USB Optimized

cd "$(dirname "$0")"
# The boot chain no longer starts security/launch_av_on_boot.sh or
# security/fluid_firewall.py. The first installed a root systemd service with
# a placeholder path; the second flushed the host's iptables chains and set
# DROP policies without loopback or SSH rules. Neither is a reviewed security
# control (see security/ and assurance/findings.json PAN-029, PAN-031).
# Starting host-firewall or antivirus services is a decision for the
# machine's administrator, not for this script.

# Main AIOS startup sequence
cd startup
python3 health_monitor.py --boot || {
    echo "System health fault! Launching safe mode."
    python3 safe_mode.py
    exit 1
}
python3 pandora_launcher.py || {
    echo "Orchestrator error! Safe mode fallback."
    python3 safe_mode.py
}