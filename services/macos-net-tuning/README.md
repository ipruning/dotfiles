# macos-net-tuning runbook

Use this runbook when managing machine-wide macOS TCP/socket buffer sysctl tuning:

- `kern.ipc.maxsockbuf = 33554432` (32 MiB)
- `net.inet.tcp.autorcvbufmax = 16777216` (16 MiB)
- `net.inet.tcp.autosndbufmax = 16777216` (16 MiB)

The single-file CLI installs itself and a generated one-shot LaunchDaemon (`RunAtLoad=true`, no resident process). It needs Python 3.11 or newer: mise's stable `python/latest` path when present, otherwise `python3` on `PATH`. The LaunchDaemon runs `/usr/sbin/sysctl -w` once at boot to match the 16 MiB BDP ceiling on high-bandwidth long-RTT links.

## Lifecycle

Preview the exact target and paths before authorizing the system-wide change:

```zsh
services/macos-net-tuning/macos-net-tuning install
services/macos-net-tuning/macos-net-tuning install --apply
macos-net-tuning status --json
```

Without `--apply`, `install` and `uninstall` only print their targets. `--apply` requires sudo. Success means the executable and LaunchDaemon are installed, the daemon is loaded, and `status` reports `values_satisfied: true`.

## Rollback and removal

Install and uninstall back up both managed files before changing them. A failed transaction attempts to restore the files, prior loaded state, and prior effective sysctl values. If rollback itself fails, the diagnostic names a retained backup directory; keep that directory until the host is repaired.

```zsh
macos-net-tuning uninstall
macos-net-tuning uninstall --apply
```

Successful uninstall removes the executable and LaunchDaemon. Current effective sysctl values remain active until the next reboot.

## Maintenance

After changing the module, verify the generated plist, effective-value readback, transaction rollback, and removal path through the public suite:

```zsh
services/macos-net-tuning/macos-net-tuning-test
services/macos-net-tuning/macos-net-tuning install
macos-net-tuning status --json
```
