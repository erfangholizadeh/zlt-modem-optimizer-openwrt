# ZLT modem optimizer for OpenWrt

[فارسی](README.fa.md)

Finds the fastest network mode, 4G band lock and 4G cell lock for a ZLT X28 modem that runs
[OpenWrt](https://github.com/mralinp/zlt-x28-openwrt).

It is based on [zlt-modem-optimizer](https://github.com/alinajafi-source/zlt-modem-optimizer) by alinajafi-source. The original
talks to the vendor firmware through `/cgi-bin/http.cgi`, which OpenWrt does not have. This version uses SSH and OpenWrt's own
Carrier settings instead.

## Requirements

- ZLT X28 with zlt-x28-openwrt (tried on 1.4.0)
- Python 3.8 or newer, no packages to install
- SSH access to the modem as `root` with a key

## Use

```bash
python3 zlt_optimizer_openwrt.py --check   # only looks, changes nothing
python3 zlt_optimizer_openwrt.py           # runs the tests
```

| Option | Default |
|---|---|
| `--host` | `192.168.70.1` |
| `--key` | the keys `ssh` uses by itself |
| `--known-hosts` | ssh's usual file |
| `--server HOST:PORT` | public speedtest.net servers in Iran; repeat for up to 4 |

## Differences from the original

- Ranks by measured download speed. A signal-only ranking is available and uses no data.
- Keeps 5G allowed while it tests 4G band locks, when 5G is on air.
- Puts a lock above Automatic only when it is at least 15% faster.
- Has no SINR or CQI, because OpenWrt does not report them. The signal score is therefore not comparable with the original's.
- Does not lock 5G bands. The modem cannot lock 5G cells.

## Before you run it

- The internet drops at every step.
- Speed tests use data: about 125 MB per setting at 100 Mbit/s.
- Speeds vary from minute to minute and each setting is measured only twice. Treat close results as equal.
- With a VPN or proxy running on the modem, the test may measure that and not the radio.

## Getting your settings back

- Press `Ctrl-C` during the run, or `r` in the menu at the end.
- If a run was cut short, start the tool again: it restores your settings first.
- In the panel: Network > Interfaces > wan > Carrier > Before auto-tune > Restore.

## Status

One full run (22 settings) finished without errors on one X28. Restoring was tested only on a separate copy of the modem's
settings. Use it at your own risk.

## License

MIT, same as the original. See [LICENSE](LICENSE).
