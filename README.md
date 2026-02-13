# CC1101 Terminal Spectrum Analyzer (Linux)

Lightweight CLI spectrum/frequency scanner for TI CC1101 modules.

It sweeps a frequency range, reads CC1101 RSSI values, and renders a live
ASCII graph in the terminal.

## What this is (and is not)

- Uses stepped RSSI sampling, not a true FFT analyzer.
- Good for finding occupied channels / signal hotspots.
- Absolute dBm values are approximate and depend on board/antenna/environment.

## Requirements

- Linux with SPI enabled
- Python 3.8+
- `spidev` package

Install dependency:

```bash
python3 -m pip install spidev
```

## Wiring basics

Connect CC1101 to your Linux SBC SPI pins:

- `VCC`, `GND`
- `MISO`, `MOSI`, `SCLK`
- `CSN` -> SPI chip select (for example `/dev/spidev0.0`)

## Run

```bash
python3 cc1101_spectrum.py --start-mhz 433.0 --stop-mhz 435.0 --step-khz 50
```

Common options:

- `--spi-bus` (default `0`)
- `--spi-dev` (default `0`)
- `--speed-hz` (default `500000`)
- `--settle-ms` (default `8`)
- `--loops` (default `0`, infinite)
- `--sleep-ms` delay between sweeps
- `--csv scan.csv` to log measurements

Example finite sweep:

```bash
python3 cc1101_spectrum.py \
  --start-mhz 868.0 \
  --stop-mhz 870.0 \
  --step-khz 100 \
  --settle-ms 10 \
  --loops 20 \
  --csv output.csv
```

Stop with `Ctrl+C`.

## Notes

- Typical CC1101 usable range is about 300-928 MHz.
- For best results, use step sizes close to your expected channel widths.
- If readings are noisy, increase `--settle-ms` or average externally from CSV.
