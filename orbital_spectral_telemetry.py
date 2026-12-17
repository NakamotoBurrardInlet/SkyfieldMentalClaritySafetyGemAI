"""
Continuous Orbital & Spectral Telemetry Sequencing Pipeline (Pydroid 3 / Cross-Platform).

Features:
- Runs continuously in a never-stopping loop until stopped by the user (Ctrl+C / Stop button)
- Uses writable local directory instead of read-only '/tmp' on Android/Pydroid 3
- Logs every frame to .log, .mccos (JSONL), and .db (SQLite)
- Bounded in-memory history (last 50 frames) to prevent memory growth over long runs
- Clean shutdown with final session synthesis
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from google import genai
from google.genai import types
import mne
import numpy as np
from pydantic import BaseModel, Field
from scipy import signal
from skyfield.api import EarthSatellite, Loader, wgs84

# Optional import guard for pyfreq
try:
    import pyfreq  # type: ignore[import-not-found]
    HAS_PYFREQ = True
except ImportError:
    HAS_PYFREQ = False


SAMPLE_TLE_LINE1 = "1 25544U 98067A   26350.50000000  .00016717  00000-0  10270-3 0  9993"
SAMPLE_TLE_LINE2 = "2 25544  51.6400 120.0000 0007417  80.0000 280.0000 15.50000000480005"
TOKEN_SEED = "ee.MH4Dzz21.12192"

BANDS_HZ: dict[str, tuple[float, float]] = {
    "delta": (0.5, 4.0),
    "theta": (4.0, 8.0),
    "alpha": (8.0, 12.0),
    "smr": (12.0, 15.0),
    "beta": (15.0, 30.0),
}


def resolve_writable_dir(subdir: str = "telemetry_out") -> Path:
    """Return a writable directory safe for Android/Pydroid 3 and desktop OSes."""
    candidates = [
        Path.cwd() / subdir,
        Path.home() / subdir,
        Path(tempfile.gettempdir()) / subdir,
    ]
    for path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
            test_file = path / ".write_test"
            test_file.write_text("ok", encoding="utf-8")
            test_file.unlink()
            return path
        except OSError:
            continue
    raise RuntimeError("Could not find a writable directory for telemetry output.")


@dataclass(frozen=True)
class PressurizedVectorToken:
    """Normalized state vector and compact token derived from telemetry metrics."""

    seed_id: str
    pressure_scalar: float
    vector_components: list[float]
    token_hash: str


@dataclass(frozen=True)
class TelemetryFrame:
    """Single bounded step through the sequencing pipeline."""

    timestamp_utc: str
    step: int
    elevation_deg: float
    visible: bool
    band_powers: dict[str, float]
    alpha_beta_ratio: float
    stability_score: float
    vector_token: PressurizedVectorToken


class WellnessSynthesis(BaseModel):
    """Structured output schema for Gemini analytical synthesis."""

    signal_stability_assessment: str = Field(
        description="Objective assessment of EEG band-power stability and SNR."
    )
    orbital_context: str = Field(
        description="Summary of satellite elevation and visibility trends."
    )
    wellness_safety_indicators: list[str] = Field(
        description="Key environmental and behavioral health safety observations."
    )
    mean_pressure_scalar: float = Field(
        description="Mean pressurized vector scalar across evaluated frames."
    )


class TelemetryRecorder:
    """Persists telemetry frames to .log, .mccos (JSONL), and .db (SQLite)."""

    def __init__(self, out_dir: Path, base_name: str = "telemetry") -> None:
        self.out_dir = out_dir
        self.log_path = out_dir / f"{base_name}.log"
        self.mccos_path = out_dir / f"{base_name}.mccos"
        self.db_path = out_dir / f"{base_name}.db"
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS telemetry_frames (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp_utc TEXT NOT NULL,
                    step INTEGER NOT NULL,
                    elevation_deg REAL NOT NULL,
                    visible INTEGER NOT NULL,
                    delta REAL NOT NULL,
                    theta REAL NOT NULL,
                    alpha REAL NOT NULL,
                    smr REAL NOT NULL,
                    beta REAL NOT NULL,
                    alpha_beta_ratio REAL NOT NULL,
                    stability_score REAL NOT NULL,
                    pressure_scalar REAL NOT NULL,
                    token_hash TEXT NOT NULL,
                    vector_json TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def record(self, frame: TelemetryFrame) -> None:
        # 1. Human-readable .log
        log_line = (
            f"[{frame.timestamp_utc}] STEP={frame.step:05d} | "
            f"ELEV={frame.elevation_deg:+6.2f} deg | VIS={str(frame.visible):<5} | "
            f"A/B={frame.alpha_beta_ratio:.3f} | STAB={frame.stability_score:.3f} | "
            f"SCALAR={frame.vector_token.pressure_scalar:.4f} | "
            f"TOKEN={frame.vector_token.token_hash}\n"
        )
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(log_line)

        # 2. Structured .mccos (NDJSON / JSON Lines)
        with self.mccos_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(frame)) + "\n")

        # 3. SQLite .db
        bp = frame.band_powers
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO telemetry_frames (
                    timestamp_utc, step, elevation_deg, visible,
                    delta, theta, alpha, smr, beta,
                    alpha_beta_ratio, stability_score,
                    pressure_scalar, token_hash, vector_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    frame.timestamp_utc,
                    frame.step,
                    frame.elevation_deg,
                    int(frame.visible),
                    bp["delta"],
                    bp["theta"],
                    bp["alpha"],
                    bp["smr"],
                    bp["beta"],
                    frame.alpha_beta_ratio,
                    frame.stability_score,
                    frame.vector_token.pressure_scalar,
                    frame.vector_token.token_hash,
                    json.dumps(frame.vector_token.vector_components),
                ),
            )
            conn.commit()


def build_pressurized_vector_token(
    elevation_deg: float,
    stability_score: float,
    band_powers: dict[str, float],
    seed_id: str = TOKEN_SEED,
) -> PressurizedVectorToken:
    """
    Generate a pressurized vector token using:
        P = 21.35 * (y * z + 21)
    where y = normalized elevation in [-1, 1], z = stability score in [0, 1].
    """
    y = float(np.clip(elevation_deg / 90.0, -1.0, 1.0))
    z = float(np.clip(stability_score, 0.0, 1.0))
    pressure_scalar = round(21.35 * (y * z + 21.0), 4)

    raw_vec = np.array(
        [
            band_powers["delta"],
            band_powers["theta"],
            band_powers["alpha"],
            band_powers["smr"],
            band_powers["beta"],
            y,
            z,
        ],
        dtype=np.float64,
    )
    norm = float(np.linalg.norm(raw_vec))
    unit_vec = raw_vec / norm if norm > 1e-12 else raw_vec
    scaled_vec = [round(float(v), 5) for v in unit_vec]

    canonical = json.dumps(
        {"seed": seed_id, "scalar": pressure_scalar, "vector": scaled_vec},
        sort_keys=True,
    )
    token_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]

    return PressurizedVectorToken(
        seed_id=seed_id,
        pressure_scalar=pressure_scalar,
        vector_components=scaled_vec,
        token_hash=f"{seed_id}.{token_hash}",
    )


def render_bar(value: float, max_value: float, width: int = 18) -> str:
    """Render a compact ASCII bar safe for mobile/narrow terminals."""
    ratio = 0.0 if max_value <= 0 else min(max(value / max_value, 0.0), 1.0)
    filled = int(round(ratio * width))
    return "#" * filled + "-" * (width - filled)


def print_frame_dashboard(frame: TelemetryFrame) -> None:
    """Print an informative textual dashboard block for the current loop step."""
    bp = frame.band_powers
    max_bp = max(bp.values()) if bp else 1.0
    vis_label = "ABOVE HORIZON" if frame.visible else "BELOW HORIZON"
    divider = "=" * 62

    print(f"\n{divider}")
    print(f"  STEP {frame.step:05d} (RUNNING)  |  UTC: {frame.timestamp_utc}")
    print(f"  ORBITAL                |  Elev: {frame.elevation_deg:+7.2f} deg  [{vis_label}]")
    print(divider)
    print("  SPECTRAL BAND POWERS (Welch PSD):")
    for band in ("delta", "theta", "alpha", "smr", "beta"):
        val = bp[band]
        bar = render_bar(val, max_bp, width=18)
        print(f"    {band.upper():<6} : {val:8.5f}  |{bar}|")
    print("-" * 62)
    print(
        f"  METRICS    |  Alpha/Beta: {frame.alpha_beta_ratio:.3f}  |  "
        f"Stability: {frame.stability_score:.3f}"
    )
    print(f"  SCALAR     |  P = 21.35*(y*z + 21) = {frame.vector_token.pressure_scalar:.4f}")
    print(f"  VECTOR [7] |  {frame.vector_token.vector_components}")
    print(f"  TOKEN HASH |  {frame.vector_token.token_hash}")
    print("  STATUS     |  Saved to .log / .mccos / .db  (Ctrl+C to stop)")
    print(divider)


class OrbitalFrequencySequencer:
    """Computes orbital geometry, spectral stability metrics, and vector tokens."""

    def __init__(
        self,
        data_dir: Path,
        lat_deg: float = 49.2827,
        lon_deg: float = -123.1207,
        elevation_m: float = 50.0,
        sfreq_hz: float = 250.0,
    ) -> None:
        skyfield_dir = data_dir / "skyfield-data"
        skyfield_dir.mkdir(parents=True, exist_ok=True)
        self.loader = Loader(str(skyfield_dir))
        self.ts = self.loader.timescale()
        self.observer = wgs84.latlon(
            latitude_degrees=lat_deg,
            longitude_degrees=lon_deg,
            elevation_m=elevation_m,
        )
        self.satellite = EarthSatellite(
            SAMPLE_TLE_LINE1, SAMPLE_TLE_LINE2, "ISS-REF", self.ts
        )
        self.sfreq_hz = sfreq_hz

    def sample_orbital_elevation(self) -> tuple[float, bool]:
        now = self.ts.now()
        topocentric = (self.satellite - self.observer).at(now)
        alt, _, _ = topocentric.altaz()
        elev_deg = float(alt.degrees)
        return elev_deg, elev_deg > 0.0

    def synthesize_clean_eeg(self, duration_s: float = 4.0, seed: int = 42) -> mne.io.RawArray:
        rng = np.random.default_rng(seed)
        n_samples = int(self.sfreq_hz * duration_s)
        t = np.arange(n_samples) / self.sfreq_hz
        clean_signal = (
            1.8 * np.sin(2.0 * np.pi * 10.0 * t)
            + 1.1 * np.sin(2.0 * np.pi * 13.5 * t)
            + 0.4 * rng.standard_normal(n_samples)
        )
        info = mne.create_info(ch_names=["EEG-P01"], sfreq=self.sfreq_hz, ch_types=["eeg"])
        return mne.io.RawArray(clean_signal[np.newaxis, :], info, verbose=False)

    def compute_spectral_metrics(
        self, raw: mne.io.RawArray
    ) -> tuple[dict[str, float], float, float]:
        data = raw.get_data()[0]
        freqs, psd = signal.welch(
            data,
            fs=self.sfreq_hz,
            nperseg=min(len(data), int(self.sfreq_hz * 2)),
        )
        band_powers: dict[str, float] = {}
        for name, (low, high) in BANDS_HZ.items():
            mask = (freqs >= low) & (freqs <= high)
            power = float(np.trapezoid(psd[mask], freqs[mask])) if np.any(mask) else 0.0
            band_powers[name] = round(power, 5)

        alpha_p = max(band_powers["alpha"], 1e-9)
        beta_p = max(band_powers["beta"], 1e-9)
        smr_p = band_powers["smr"]

        alpha_beta_ratio = round(alpha_p / beta_p, 3)
        stability_score = round(
            float(
                np.clip(
                    (alpha_p + 0.8 * smr_p) / (alpha_p + smr_p + beta_p + 1e-6),
                    0.0,
                    1.0,
                )
            ),
            3,
        )
        return band_powers, alpha_beta_ratio, stability_score

    def step_frame(self, step_idx: int) -> TelemetryFrame:
        elev_deg, visible = self.sample_orbital_elevation()
        raw = self.synthesize_clean_eeg(seed=42 + step_idx)
        band_powers, ratio, stability = self.compute_spectral_metrics(raw)
        vector_token = build_pressurized_vector_token(
            elevation_deg=elev_deg,
            stability_score=stability,
            band_powers=band_powers,
        )
        ts_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return TelemetryFrame(
            timestamp_utc=ts_utc,
            step=step_idx,
            elevation_deg=round(elev_deg, 2),
            visible=visible,
            band_powers=band_powers,
            alpha_beta_ratio=ratio,
            stability_score=stability,
            vector_token=vector_token,
        )


def summarize_with_gemini(frames: list[TelemetryFrame], total_steps: int) -> str:
    if not frames:
        return "No frames recorded before shutdown."

    payload = [asdict(f) for f in frames]
    mean_pressure = float(np.mean([f.vector_token.pressure_scalar for f in frames]))

    if not os.environ.get("GEMINI_API_KEY"):
        mean_stab = float(np.mean([f.stability_score for f in frames]))
        return json.dumps(
            {
                "mode": "local_fallback",
                "total_steps_recorded": total_steps,
                "recent_window_evaluated": len(frames),
                "mean_spectral_stability": round(mean_stab, 3),
                "mean_pressure_scalar": round(mean_pressure, 4),
                "pyfreq_available": HAS_PYFREQ,
                "note": "Set GEMINI_API_KEY to enable Gemini structured synthesis.",
            },
            indent=2,
        )

    client = genai.Client()
    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=(
                "Analyze these recent simulated orbital, EEG band-power, and pressurized "
                "vector token telemetry frames for signal stability, clarity, and environmental "
                "wellness/safety indicators. Keep it strictly objective and technical:\n"
                f"{json.dumps(payload)}"
            ),
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=WellnessSynthesis,
            ),
        )
        return response.text or "No text returned by model."
    finally:
        client.close()


async def run_continuous_loop(
    out_dir: Path,
    interval_s: float = 1.0,
    bind_host: str = "127.0.0.1",
    port: int = 8765,
    max_memory_frames: int = 50,
) -> tuple[list[TelemetryFrame], int, TelemetryRecorder]:
    sequencer = OrbitalFrequencySequencer(data_dir=out_dir)
    recorder = TelemetryRecorder(out_dir=out_dir, base_name="telemetry")
    recent_frames: deque[TelemetryFrame] = deque(maxlen=max_memory_frames)
    clients: set[asyncio.StreamWriter] = set()
    step_idx = 0

    print(f"Starting CONTINUOUS Orbital & Spectral Telemetry Loop on {bind_host}:{port}")
    print(f"Output directory : {out_dir}")
    print(f"  .log   file    : {recorder.log_path}")
    print(f"  .mccos file    : {recorder.mccos_path}")
    print(f"  .db    file    : {recorder.db_path}")
    print("Press Ctrl+C (or the Stop button in Pydroid 3) to exit cleanly.\n")

    async def handle_client(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        clients.add(writer)
        try:
            while True:
                await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            pass
        finally:
            clients.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle_client, host=bind_host, port=port)
    try:
        while True:
            step_idx += 1
            frame = sequencer.step_frame(step_idx)
            recent_frames.append(frame)
            recorder.record(frame)
            print_frame_dashboard(frame)

            line = (json.dumps(asdict(frame)) + "\n").encode("utf-8")
            for writer in list(clients):
                try:
                    writer.write(line)
                    await writer.drain()
                except Exception:
                    clients.discard(writer)

            await asyncio.sleep(interval_s)
    except (asyncio.CancelledError, KeyboardInterrupt):
        print("\n[Shutdown requested by user — closing loopback server...]")
    finally:
        for writer in list(clients):
            writer.close()
        server.close()
        await server.wait_closed()

    return list(recent_frames), step_idx, recorder


def main() -> None:
    out_dir = resolve_writable_dir("telemetry_out")
    frames: list[TelemetryFrame] = []
    total_steps = 0
    recorder: TelemetryRecorder | None = None

    try:
        frames, total_steps, recorder = asyncio.run(
            run_continuous_loop(out_dir=out_dir, interval_s=1.0)
        )
    except KeyboardInterrupt:
        print("\n[Stopped cleanly by user.]")

    if recorder is not None:
        summary = summarize_with_gemini(frames, total_steps=total_steps)
        print("\n" + "=" * 62)
        print("  FINAL SESSION SYNTHESIS")
        print("=" * 62)
        print(summary)
        print("\nSaved files:")
        print(f"  - {recorder.log_path}")
        print(f"  - {recorder.mccos_path}")
        print(f"  - {recorder.db_path}")


if __name__ == "__main__":
    main()
