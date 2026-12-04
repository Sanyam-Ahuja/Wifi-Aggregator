# Working on WiFi Aggregator

- Read `README.md` for user behavior and `docs/architecture.md` before changing routes, namespaces, WARP or cleanup.
- `lib/manager.py` owns device discovery, NetworkManager profiles, the On/Off lifecycle and the health timer. `lib/engine.py` owns namespaces, underlay routes, bootstrap DNS and isolated WARP services. `lib/traffic.py` installs device-wide traffic policy. `lib/connectivity.py` handles NetworkManager connectivity probes.
- Make changes in the checkout. `warp-on` and `warp-off` invoke the root-owned copy under `/var/lib/warp-dual-test`, so running an installed launcher only exercises the revised source after installation.
- Keep changes compatible with active or stale state from earlier installs. Record ownership before modifying networking, serialize lifecycle operations with the existing lock, and preserve explicit Off as the way to cancel recovery and restore the user's network.
- Run `bash -n` on each shell script, `python3 -m compileall -q lib watch-speed.py` and `git diff --check` for local checks. Test installer changes with `DESTDIR="$(mktemp -d)" ./install.sh` to stage files without changing the host.
- A live validation uses `warp-on`, the per-path `VERIFIED ... warp=on` output, `journalctl -u warp-dual-health.service`, and `warp-off` to verify cleanup. Follow the user's instructions for when to change live host networking and distinguish hardware tests from simulated checks.
- Keep WARP registrations, Wi-Fi credentials, runtime state, host snapshots, logs and machine-specific addresses out of commits. Store diagnostics locally and redact secrets before sharing.
