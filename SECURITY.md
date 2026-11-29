# Security policy

Pandora is a research prototype. **Do not run it on systems or data you care
about, and do not expose its network services to untrusted networks.**

## Reporting a vulnerability

Please open a private security advisory on GitHub
(**Security → Report a vulnerability**) rather than a public issue. Include
steps to reproduce it and the commit you tested.

## Components that are disabled or limited on purpose

| Component | State | Why |
|---|---|---|
| `security/fluid_firewall.py`, `security/quantum_mirror_firewall.py`, `security/antiviral_firewall.py` | Disabled; entry points raise | They flushed or reset host firewalls and could lock a machine out of its network. See `security/FIREWALL_QUARANTINE.md`. |
| `security/launch_av_on_boot.sh` | Disabled | It installed a root systemd service with a placeholder path. |
| `automerge_script.py` | Disabled | It merged into `main` and pushed without human review. |
| `wsl_access_terminal.py` | Binds `127.0.0.1` by default; **unencrypted** | It is a remote shell. Tunnel it over SSH if you need remote access. |
| `assimilate.py` | Binds all interfaces; no authentication | It is a demo chat portal with canned replies. It executes nothing. |

## The authorization gate

The gate (`ethics/authorization.py`) and the file executor (`governed/`) are
the security-relevant core. Their guarantees, and the limits of those
guarantees, are in `assurance/`:

- **Same-process code:** code running in the same process can reach the
  gate's private state. The guarantees hold at the API level.
- **The executor:** it runs with the caller's operating-system permissions.
  It is not isolated as a separate OS user.
- **Persisted state:** the state file's integrity depends on its file
  permissions.
