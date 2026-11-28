#!/usr/bin/env python3
"""WIT-FM's sonic logo: one three-note motif, re-orchestrated per show (show bible: Station glue).

    a scratchy 78 for Steve, pipe organ for the Count, synths for Wit, air
    horns for Ying & Yang, a ticker bell for Dottie, a stopwatch beep for
    Logan, a school bell for Professor Ex, a music box for Hushworth.

Every version is synthesized here from the same three notes (G, up to D,
down to B), so there are no samples to license and the motif always matches.

    python3 mac/sonic_logo.py --out ~/logos          render every version to audition
    python3 mac/sonic_logo.py --variant organ --out ~/logos
"""

from __future__ import annotations

import argparse
import wave
from pathlib import Path
from typing import Callable, Sequence

RATE = 44100
MOTIF = (67, 74, 71)  # MIDI: G4, D5, B4
HOSTS = {"count": "organ", "steve": "78", "wit": "synth", "ying_yang": "air_horn", "ying": "air_horn",
         "yang": "air_horn", "dottie": "ticker_bell", "logan": "stopwatch", "professor_ex": "school_bell",
         "hushworth": "music_box", "station": "mallet"}


def _np():
    import numpy as np

    return np


def hz(midi: float) -> float:
    return 440.0 * 2 ** ((midi - 69) / 12)


def variant_for(host: str) -> str:
    return HOSTS.get(host, "mallet")


def _env(n: int, attack: float, decay: float | None = None, release: float = 0.05):
    """Attack, then either an exponential decay (struck) or a hold with a release (sustained)."""
    np = _np()
    t = np.arange(n) / RATE
    env = np.minimum(1.0, t / max(attack, 1e-4))
    if decay is not None:
        env = env * np.exp(-np.maximum(0.0, t - attack) / decay)
    tail = int(release * RATE)
    if tail and n > tail:
        env[-tail:] *= np.linspace(1, 0, tail)
    return env


def _partials(freq: float, n: int, partials: Sequence[tuple[float, float, float]], attack: float = 0.004,
              bend: Callable | None = None):
    """Sum of (ratio, amplitude, decay seconds) partials; bend(t) multiplies the pitch over time."""
    np = _np()
    t = np.arange(n) / RATE
    pitch = freq * (bend(t) if bend is not None else 1.0)
    phase = 2 * np.pi * np.cumsum(np.broadcast_to(pitch, t.shape)) / RATE
    out = np.zeros(n)
    for ratio, amp, decay in partials:
        if freq * ratio >= RATE / 2.2:
            continue
        out += amp * np.sin(ratio * phase) * _env(n, attack, decay, release=0.02)
    return out


def _saw(freq: float, n: int, brightness, detune: float = 0.0):
    """A band-limited sawtooth whose brightness (harmonic roll-off) can move over time."""
    np = _np()
    t = np.arange(n) / RATE
    out = np.zeros(n)
    f = freq * 2 ** (detune / 1200)
    for k in range(1, 48):
        if f * k >= RATE / 2.2:
            break
        out += np.sin(2 * np.pi * f * k * t) / k * np.exp(-k / np.maximum(brightness, 0.5))
    return out


def _reverb(signal, seconds: float = 1.2, mix: float = 0.25, seed: int = 9):
    np = _np()
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    ir = rng.standard_normal(n) * np.exp(-np.arange(n) / (seconds * RATE / 5))
    ir /= np.sqrt(np.sum(ir ** 2))
    size = 1 << (len(signal) + n).bit_length()
    wet = np.fft.irfft(np.fft.rfft(signal, size) * np.fft.rfft(ir, size), size)[:len(signal) + n]
    out = np.zeros(len(signal) + n)
    out[:len(signal)] += signal
    return (1 - mix) * out + mix * wet


def _place(notes: Sequence[tuple[float, object]], seconds: float):
    """Mix note signals at their start times into one track."""
    np = _np()
    out = np.zeros(int(seconds * RATE))
    for start, note in notes:
        i = int(start * RATE)
        j = min(len(out), i + len(note))
        out[i:j] += note[:j - i]
    return out


def _motif(make: Callable[[float, int, int], object], onsets: Sequence[float], lengths: Sequence[float],
           seconds: float, transpose: float = 0.0):
    notes = []
    for k, (midi, start, length) in enumerate(zip(MOTIF, onsets, lengths)):
        notes.append((start, make(hz(midi + transpose), int(length * RATE), k)))
    return _place(notes, seconds)


def organ():
    stops = [(0.5, 0.45, 9.0), (1, 1.0, 9.0), (2, 0.55, 9.0), (3, 0.3, 9.0), (4, 0.25, 9.0), (6, 0.12, 9.0),
             (8, 0.1, 9.0)]
    def note(f, n, k):
        return _partials(f, n, stops, attack=0.05) * _env(n, 0.05, release=0.25)
    return _reverb(_motif(note, (0.0, 0.32, 0.64), (0.34, 0.34, 1.1), 1.9, transpose=-12), seconds=2.2, mix=0.35)


def seventy_eight():
    np = _np()
    rng = np.random.default_rng(78)
    def note(f, n, k):
        wow = lambda t: 1 + 0.004 * np.sin(2 * np.pi * 0.7 * t)  # noqa: E731
        return _partials(f, n, [(1, 1.0, 9.0), (3, 0.45, 9.0), (5, 0.25, 9.0), (7, 0.12, 9.0)],
                         attack=0.02, bend=wow) * _env(n, 0.02, release=0.08)
    music = _motif(note, (0.15, 0.4, 0.65), (0.24, 0.24, 0.8), 1.7)
    spectrum = np.fft.rfft(music)  # the horn of a gramophone: no lows, no highs
    freqs = np.fft.rfftfreq(len(music), 1 / RATE)
    spectrum[(freqs < 300) | (freqs > 3500)] *= 0.05
    music = np.fft.irfft(spectrum, len(music))
    hiss = rng.standard_normal(len(music)) * 0.02
    crackle = np.zeros(len(music))
    crackle[rng.integers(0, len(music), 40)] = rng.uniform(-0.5, 0.5, 40)
    return music + hiss + crackle


def synth():
    np = _np()
    def note(f, n, k):
        sweep = 2 + 18 * np.exp(-np.arange(n) / RATE / 0.25)  # the filter opens on each note
        return (_saw(f, n, sweep, -7) + _saw(f, n, sweep, 7)) * _env(n, 0.01, release=0.12)
    lead = _motif(note, (0.0, 0.22, 0.44), (0.2, 0.2, 0.7), 1.3)
    bass = _motif(lambda f, n, k: np.sin(2 * np.pi * (f / 4) * np.arange(n) / RATE) * _env(n, 0.01, 0.4),
                  (0.0, 0.22, 0.44), (0.2, 0.2, 0.7), 1.3)
    return _reverb(lead + 0.6 * bass, seconds=0.8, mix=0.2)


def air_horn():
    np = _np()
    def note(f, n, k):
        scoop = lambda t: 2 ** (-0.5 / 12 * np.exp(-t / 0.05))  # noqa: E731
        t = np.arange(n) / RATE
        pitch = f * scoop(t)
        phase = 2 * np.pi * np.cumsum(pitch) / RATE
        tone = sum(np.sin(k2 * phase) / k2 for k2 in range(1, 14))
        return np.tanh(2.5 * tone) * _env(n, 0.02, release=0.06)
    return _motif(note, (0.0, 0.28, 0.56), (0.22, 0.22, 0.6), 1.3) + 0.5 * _motif(
        note, (0.0, 0.28, 0.56), (0.22, 0.22, 0.6), 1.3, transpose=7)


def ticker_bell():
    np = _np()
    rng = np.random.default_rng(5)
    bell = [(1, 1.0, 1.2), (2.76, 0.5, 0.6), (5.4, 0.3, 0.3), (8.93, 0.18, 0.15)]
    music = _motif(lambda f, n, k: _partials(f * 2, n, bell), (0.3, 0.5, 0.7), (1.2, 1.2, 1.4), 2.2)
    ticks = np.zeros(len(music))
    for i in range(8):  # the ticker tape running before the bell
        start = int((0.02 + i * 0.03) * RATE)
        ticks[start:start + 60] += rng.uniform(0.2, 0.35) * np.exp(-np.arange(60) / 8.0)
    return music + ticks


def stopwatch():
    np = _np()
    def note(f, n, k):
        t = np.arange(n) / RATE
        return np.sign(np.sin(2 * np.pi * f * 4 * t)) * 0.4 * _env(n, 0.002, release=0.01)
    music = _motif(note, (0.12, 0.26, 0.4), (0.08, 0.08, 0.22), 0.9)
    click = np.zeros(len(music))
    click[:200] = np.random.default_rng(1).uniform(-0.6, 0.6, 200) * np.exp(-np.arange(200) / 30.0)
    return music + click


def school_bell():
    bell = [(1, 1.0, 1.0), (2.0, 0.6, 0.7), (3.0, 0.35, 0.5), (4.2, 0.25, 0.3), (5.4, 0.15, 0.2)]
    return _reverb(_motif(lambda f, n, k: _partials(f * 2, n, bell, attack=0.002), (0.0, 0.25, 0.5),
                          (1.0, 1.0, 1.5), 2.1), seconds=1.0, mix=0.2)


def music_box():
    np = _np()
    rng = np.random.default_rng(3)
    def note(f, n, k):
        tine = [(1, 1.0, 0.9), (4.2, 0.25, 0.15), (2, 0.1, 0.4)]
        return _partials(f * 4 * (1 + rng.uniform(-0.002, 0.002)), n, tine, attack=0.001)
    return _reverb(_motif(note, (0.0, 0.38, 0.76), (1.2, 1.2, 1.6), 2.5), seconds=1.6, mix=0.3)


def mallet():
    return _reverb(_motif(lambda f, n, k: _partials(f, n, [(1, 1.0, 0.6), (4, 0.3, 0.12), (10, 0.08, 0.04)]),
                          (0.0, 0.2, 0.4), (0.8, 0.8, 1.2), 1.7), seconds=0.9, mix=0.2)


VARIANTS: dict[str, Callable] = {"organ": organ, "78": seventy_eight, "synth": synth, "air_horn": air_horn,
                                 "ticker_bell": ticker_bell, "stopwatch": stopwatch, "school_bell": school_bell,
                                 "music_box": music_box, "mallet": mallet}


def render(variant: str, dest: Path, peak: float = 0.7) -> Path:
    """One version of the logo as a 16-bit/44.1 kHz stereo WAV."""
    np = _np()
    if variant not in VARIANTS:
        raise KeyError(f"no logo called {variant!r}; have {', '.join(VARIANTS)}")
    signal = np.asarray(VARIANTS[variant](), dtype=np.float64)
    blocks = np.abs(signal[:len(signal) // 1024 * 1024]).reshape(-1, 1024).max(axis=1)
    loud = np.nonzero(blocks > blocks.max() * 10 ** (-45 / 20))[0]  # trim the reverb tail below -45 dB
    if len(loud):
        signal = signal[:min(len(signal), (loud[-1] + 1) * 1024 + int(0.25 * RATE))]
    fade = min(len(signal), int(0.08 * RATE))
    signal[-fade:] *= np.linspace(1, 0, fade)
    signal *= peak / max(1e-9, float(np.abs(signal).max()))
    pcm = (np.clip(signal, -1, 1) * 32767).astype("<i2")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dest), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(np.repeat(pcm[:, None], 2, axis=1).tobytes())
    return dest


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render WIT-FM's sonic logo")
    parser.add_argument("--variant", choices=sorted(VARIANTS), action="append")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    for variant in args.variant or sorted(VARIANTS):
        print(render(variant, args.out / f"logo_{variant}.wav"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
