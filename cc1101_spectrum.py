#!/usr/bin/env python3
"""
CC1101 text-mode spectrum/frequency analyzer for Linux.

This utility performs a stepped sweep over a frequency range, reads RSSI at
each point, and renders a live ASCII spectrum view in the terminal.
"""

from __future__ import annotations

import argparse
import csv
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

try:
    import spidev  # type: ignore
except ImportError as exc:
    raise SystemExit(
        "Missing dependency: spidev.\n"
        "Install on Linux with: pip install spidev"
    ) from exc


# CC1101 strobes
SRES = 0x30
SRX = 0x34
SIDLE = 0x36
SFRX = 0x3A
SNOP = 0x3D

# CC1101 status/config register access helpers
READ_SINGLE = 0x80
READ_BURST = 0xC0
WRITE_BURST = 0x40

# Registers (subset)
IOCFG2 = 0x00
PKTLEN = 0x06
PKTCTRL1 = 0x07
PKTCTRL0 = 0x08
FSCTRL1 = 0x0B
FREQ2 = 0x0D
FREQ1 = 0x0E
FREQ0 = 0x0F
MDMCFG4 = 0x10
MDMCFG3 = 0x11
MDMCFG2 = 0x12
DEVIATN = 0x15
MCSM0 = 0x18
FOCCFG = 0x19
BSCFG = 0x1A
AGCCTRL2 = 0x1B
AGCCTRL1 = 0x1C
AGCCTRL0 = 0x1D
FREND1 = 0x21
FSCAL3 = 0x23
FSCAL2 = 0x24
FSCAL1 = 0x25
FSCAL0 = 0x26
TEST2 = 0x2C
TEST1 = 0x2D
TEST0 = 0x2E

RSSI = 0x34
PARTNUM = 0x30
VERSION = 0x31
MARCSTATE = 0x35


def mhz_to_freq_word(freq_mhz: float, f_xosc_hz: float = 26_000_000.0) -> int:
    """Convert frequency in MHz to CC1101 FREQ word."""
    freq_hz = freq_mhz * 1_000_000.0
    return int((freq_hz * (2**16)) / f_xosc_hz) & 0xFFFFFF


def rssi_raw_to_dbm(raw: int) -> float:
    """
    Convert CC1101 RSSI register to dBm.
    Datasheet formula approximation:
      RSSI_dec = raw if raw < 128 else raw - 256
      RSSI_dBm = RSSI_dec / 2 - RSSI_offset
    Typical offset is around 74 dB (board/environment dependent).
    """
    signed = raw if raw < 128 else raw - 256
    return (signed / 2.0) - 74.0


@dataclass
class SweepPoint:
    freq_mhz: float
    rssi_dbm: float


class CC1101:
    def __init__(
        self,
        spi_bus: int,
        spi_device: int,
        max_speed_hz: int = 500_000,
        spi_mode: int = 0,
    ) -> None:
        self.spi = spidev.SpiDev()
        self.spi.open(spi_bus, spi_device)
        self.spi.max_speed_hz = max_speed_hz
        self.spi.mode = spi_mode
        self.spi.bits_per_word = 8

    def close(self) -> None:
        self.spi.close()

    def strobe(self, cmd: int) -> int:
        # Response byte includes CHIP_RDYn and status bits.
        return self.spi.xfer2([cmd])[0]

    def write_reg(self, addr: int, value: int) -> None:
        self.spi.xfer2([addr & 0x3F, value & 0xFF])

    def write_burst(self, addr: int, data: List[int]) -> None:
        self.spi.xfer2([(addr & 0x3F) | WRITE_BURST] + [d & 0xFF for d in data])

    def read_reg(self, addr: int, status_reg: bool = False) -> int:
        header = (addr & 0x3F) | (READ_BURST if status_reg else READ_SINGLE)
        out = self.spi.xfer2([header, 0x00])
        return out[1]

    def reset(self) -> None:
        # Conservative reset sequence.
        self.strobe(SIDLE)
        time.sleep(0.001)
        self.strobe(SRES)
        time.sleep(0.005)

    def setup_for_rssi_scan(self) -> None:
        """
        Configure a stable RX setup for RSSI sweeping.
        Values are based on common SmartRF defaults and tuned for wide scanning.
        """
        self.strobe(SIDLE)

        # Disable packet automation effects and keep radio behavior simple.
        self.write_reg(IOCFG2, 0x29)    # GDO2 high impedance in serial mode
        self.write_reg(PKTLEN, 0xFF)
        self.write_reg(PKTCTRL1, 0x04)  # Append status, no address check
        self.write_reg(PKTCTRL0, 0x05)  # Variable packet length, CRC enable

        # IF + modem settings for broad receive behavior.
        self.write_reg(FSCTRL1, 0x06)
        self.write_reg(MDMCFG4, 0x2D)
        self.write_reg(MDMCFG3, 0x3B)
        self.write_reg(MDMCFG2, 0x73)
        self.write_reg(DEVIATN, 0x00)

        # Stay in IDLE after RX completion; manual control.
        self.write_reg(MCSM0, 0x18)
        self.write_reg(FOCCFG, 0x1D)
        self.write_reg(BSCFG, 0x1C)
        self.write_reg(AGCCTRL2, 0xC7)
        self.write_reg(AGCCTRL1, 0x00)
        self.write_reg(AGCCTRL0, 0xB2)
        self.write_reg(FREND1, 0xB6)

        # Frequency synthesizer calibration values.
        self.write_reg(FSCAL3, 0xEA)
        self.write_reg(FSCAL2, 0x2A)
        self.write_reg(FSCAL1, 0x00)
        self.write_reg(FSCAL0, 0x1F)

        # Recommended test settings.
        self.write_reg(TEST2, 0x81)
        self.write_reg(TEST1, 0x35)
        self.write_reg(TEST0, 0x09)

        self.strobe(SFRX)
        self.strobe(SIDLE)

    def set_frequency_mhz(self, freq_mhz: float) -> None:
        fw = mhz_to_freq_word(freq_mhz)
        self.write_burst(FREQ2, [(fw >> 16) & 0xFF, (fw >> 8) & 0xFF, fw & 0xFF])

    def read_rssi_dbm(self, settle_ms: float) -> float:
        self.strobe(SIDLE)
        self.strobe(SFRX)
        self.strobe(SRX)
        time.sleep(max(0.0, settle_ms) / 1000.0)
        raw = self.read_reg(RSSI, status_reg=True)
        self.strobe(SIDLE)
        return rssi_raw_to_dbm(raw)

    def probe(self) -> Tuple[int, int]:
        partnum = self.read_reg(PARTNUM, status_reg=True)
        version = self.read_reg(VERSION, status_reg=True)
        return partnum, version


def frange(start: float, stop: float, step: float) -> List[float]:
    values: List[float] = []
    f = start
    # Include stop if it lands on step boundary.
    while f <= stop + (step * 0.25):
        values.append(round(f, 6))
        f += step
    return values


def render_spectrum(points: List[SweepPoint], width: int = 48) -> str:
    if not points:
        return "(no points)"

    min_dbm = min(p.rssi_dbm for p in points)
    max_dbm = max(p.rssi_dbm for p in points)
    span = max(1.0, max_dbm - min_dbm)

    lines = []
    for p in points:
        frac = (p.rssi_dbm - min_dbm) / span
        bar_len = max(1, int(frac * width))
        bar = "#" * bar_len
        lines.append(f"{p.freq_mhz:9.3f} MHz | {p.rssi_dbm:7.2f} dBm | {bar}")

    header = (
        f"RSSI range: {min_dbm:.2f} .. {max_dbm:.2f} dBm "
        f"(peak @ {max(points, key=lambda x: x.rssi_dbm).freq_mhz:.3f} MHz)"
    )
    return header + "\n" + "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="CC1101 Linux terminal spectrum/frequency analyzer."
    )
    parser.add_argument("--spi-bus", type=int, default=0, help="SPI bus number")
    parser.add_argument("--spi-dev", type=int, default=0, help="SPI device/CS number")
    parser.add_argument(
        "--speed-hz", type=int, default=500_000, help="SPI clock speed in Hz"
    )
    parser.add_argument(
        "--start-mhz", type=float, required=True, help="Sweep start frequency (MHz)"
    )
    parser.add_argument(
        "--stop-mhz", type=float, required=True, help="Sweep stop frequency (MHz)"
    )
    parser.add_argument(
        "--step-khz",
        type=float,
        default=200.0,
        help="Sweep step size in kHz (default: 200)",
    )
    parser.add_argument(
        "--settle-ms",
        type=float,
        default=8.0,
        help="Per-point RX settle/read delay in milliseconds",
    )
    parser.add_argument(
        "--loops",
        type=int,
        default=0,
        help="Number of full sweeps (0 means infinite)",
    )
    parser.add_argument(
        "--sleep-ms",
        type=float,
        default=0.0,
        help="Delay between full sweeps in milliseconds",
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=None,
        help="Optional CSV output file for each measurement point",
    )
    return parser.parse_args()


def validate_args(args: argparse.Namespace) -> None:
    if args.start_mhz >= args.stop_mhz:
        raise SystemExit("Error: --start-mhz must be smaller than --stop-mhz")
    if args.step_khz <= 0:
        raise SystemExit("Error: --step-khz must be > 0")
    if args.start_mhz < 300.0 or args.stop_mhz > 928.0:
        raise SystemExit("Error: CC1101 frequency range is roughly 300..928 MHz")


def main() -> None:
    args = parse_args()
    validate_args(args)

    step_mhz = args.step_khz / 1000.0
    freqs = frange(args.start_mhz, args.stop_mhz, step_mhz)
    if len(freqs) < 2:
        raise SystemExit("Error: sweep has too few points, decrease --step-khz")

    should_stop = False

    def handle_sigint(_sig: int, _frame: object) -> None:
        nonlocal should_stop
        should_stop = True

    signal.signal(signal.SIGINT, handle_sigint)

    radio = CC1101(
        spi_bus=args.spi_bus,
        spi_device=args.spi_dev,
        max_speed_hz=args.speed_hz,
    )

    csv_file = None
    csv_writer: Optional[csv.writer] = None
    try:
        if args.csv is not None:
            args.csv.parent.mkdir(parents=True, exist_ok=True)
            csv_file = args.csv.open("a", newline="", encoding="utf-8")
            csv_writer = csv.writer(csv_file)
            if args.csv.stat().st_size == 0:
                csv_writer.writerow(["timestamp", "loop", "freq_mhz", "rssi_dbm"])

        radio.reset()
        radio.setup_for_rssi_scan()
        partnum, version = radio.probe()

        loop_idx = 0
        while not should_stop and (args.loops == 0 or loop_idx < args.loops):
            points: List[SweepPoint] = []
            for f in freqs:
                if should_stop:
                    break
                radio.set_frequency_mhz(f)
                rssi = radio.read_rssi_dbm(args.settle_ms)
                points.append(SweepPoint(freq_mhz=f, rssi_dbm=rssi))
                if csv_writer is not None:
                    csv_writer.writerow(
                        [datetime.utcnow().isoformat(), loop_idx, f, round(rssi, 2)]
                    )

            # Clear screen + home cursor.
            sys.stdout.write("\x1b[2J\x1b[H")
            sys.stdout.write(
                "CC1101 Spectrum Analyzer (text mode)\n"
                f"SPI: bus={args.spi_bus} dev={args.spi_dev} speed={args.speed_hz}Hz\n"
                f"Chip: PARTNUM=0x{partnum:02X} VERSION=0x{version:02X}\n"
                f"Sweep: {args.start_mhz:.3f}..{args.stop_mhz:.3f} MHz "
                f"step {args.step_khz:.1f} kHz, settle {args.settle_ms:.1f} ms\n"
                f"Loop: {loop_idx + 1} (Ctrl+C to stop)\n\n"
            )
            sys.stdout.write(render_spectrum(points) + "\n")
            sys.stdout.flush()

            loop_idx += 1
            if args.sleep_ms > 0:
                time.sleep(args.sleep_ms / 1000.0)
    finally:
        if csv_file is not None:
            csv_file.close()
        radio.close()
        print("\nStopped.")


if __name__ == "__main__":
    main()
