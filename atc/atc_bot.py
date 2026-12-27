"""ATC trainer: listen on SRS, STT, rules-based reply, TTS, transmit back.

Frequency, tower name and active runway come from airspace.json (per airfield);
CLI flags override them.

Usage:
    uv run atc_bot.py [--airfield Kutaisi] [--airspace airspace.json]
                      [--host IP] [--port 5002] [--freq 270.0] [--name ATC]
                      [--eam atc] [--stt-model small.en] [--voice en_US-amy-medium]
                      [--ground-voice en_US-ryan-medium]
                      [--control-voice en_US-lessac-medium]
                      [--stingray-voice en_US-joe-medium]
                      [--atis-voice en_GB-alan-medium]
                      [--log /tmp/atc_log.txt] [--gain 1.0] [--tx-volume 0.6]
                      [--save-audio]
                      [--state-host 127.0.0.1] [--state-port 10309] [--no-state]
"""

import argparse
import datetime
import math
import os
import re
import threading
import time
import traceback
import uuid
import wave
from pathlib import Path

import av
import numpy as np

from airspace import Airspace
from atis import build_atis
from brain import AtcBrain, Controller, Phraseology, RADIO_NORMAL_POLICY
from callsigns import CallsignRegistry
from ctr import CtrTracker
from debug_marks import (DebugMarkWriter, aircraft_snapshot,
                         parse_debug_mark, pilot_state_snapshot)
from monitor import TICK_S, Monitor
from phonetics import stt_hint
from srs_client import SrsClient
from speech import (is_probably_non_speech, speech_confidence,
                    spell_atc_numbers)
from squawk_names import SquawkNames
from state_client import (LastKnownTraffic, StateClient, norm_identity,
                          resolve_player_unit, slot_callsign)
import topgun
from voice_recorder import FOLDER as VOICE_FOLDER, AtcClip, VoiceRecorder
from workers import UNHEARD, ControllerWorker, SharedState
from llm import LLMSettings
from llm.providers.codex import CodexProvider
from llm.runtime import TimedProvider

SAMPLE_RATE = 48000
STT_RATE = 16000
MIN_TRANSMISSION_SECONDS = 0.3


def live_track(tracker, ac):
    """The tracker's view of a live aircraft, including its speed."""
    return tracker.track(ac.callsign, ac.lat, ac.lon, ac.alt_ft, ac.heading,
                         ac.speed_kt)


def resample_16k(pcm: bytes) -> np.ndarray:
    resampler = av.AudioResampler(format="s16", layout="mono", rate=STT_RATE)
    frame = av.AudioFrame.from_ndarray(
        np.frombuffer(pcm, dtype=np.int16).reshape(1, -1),
        format="s16", layout="mono")
    frame.sample_rate = SAMPLE_RATE
    out = resampler.resample(frame)
    if not out:
        return np.zeros(0, dtype=np.float32)
    data = b"".join(bytes(f.planes[0]) for f in out)
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


def resample_to_48k(pcm: bytes, rate: int) -> bytes:
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    frame = av.AudioFrame.from_ndarray(
        np.frombuffer(pcm, dtype=np.int16).reshape(1, -1),
        format="s16", layout="mono")
    frame.sample_rate = rate
    out = resampler.resample(frame)
    return b"".join(bytes(f.planes[0]) for f in out)


def scale_pcm(pcm: bytes, factor: float) -> bytes:
    """Scale 16-bit mono PCM by `factor`, clipped to int16. 1.0 = unchanged.

    Used for the output volume (`--tx-volume`) so loud Piper voices can be
    quietened without editing the voice files, and for the input gain
    (`--gain`) on received audio.
    """
    if factor == 1.0:
        return pcm
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.int32)
    return np.clip(samples * factor, -32768, 32767).astype(np.int16).tobytes()


def cuda_available() -> bool:
    """True if a CUDA GPU is usable by CTranslate2 (faster-whisper's backend)."""
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:  # noqa: BLE001 - any failure means "no GPU"
        return False


def preload_cuda_libs() -> None:
    """Preload cuBLAS/cuDNN from the `nvidia-*` pip packages, if present.

    CTranslate2 loads these lazily at inference time; if they are only in the
    pip package dirs (not on the loader path) the load fails with "Library
    libcublas.so.12 is not found". Loading them here with RTLD_GLOBAL makes them
    available. A no-op when the packages are absent (CPU-only installs).
    """
    import ctypes
    import glob
    import os
    try:
        import nvidia
    except ImportError:
        return
    # `nvidia` is a namespace package (no __file__); use its search path(s).
    bases = list(getattr(nvidia, "__path__", []) or [])
    for base in bases:
        for pattern in ("cublas/lib/libcublas*.so*", "cudnn/lib/libcudnn*.so*"):
            for path in sorted(glob.glob(os.path.join(base, pattern))):
                try:
                    ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass


def resolve_stt(model: str | None, device: str, compute: str) -> tuple[str, str, str]:
    """Pick (model, device, compute_type) for Whisper.

    `auto` device uses CUDA when a GPU is available, else CPU. `auto` compute is
    float16 on GPU, int8 on CPU. `auto` model is large-v3 on GPU (accurate
    and fast there) and medium.en on CPU (accurate enough, runs on ~4 cores).
    An explicit value for any of the three always wins.
    """
    if device == "auto":
        device = "cuda" if cuda_available() else "cpu"
    if compute == "auto":
        compute = "float16" if device == "cuda" else "int8"
    if model is None:
        model = "large-v3" if device == "cuda" else "medium.en"
    return model, device, compute


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--airfield", default="Kutaisi",
                        help="airfield key in airspace.json (drives freq/name/runway)")
    parser.add_argument("--airspace", default=None,
                        help="path to airspace.json (default: next to this file)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5002)
    parser.add_argument("--freq", type=float, default=None,
                        help="MHz, AM (default: from airspace.json)")
    parser.add_argument("--atis-freq", type=float, default=None,
                        help="ATIS MHz, AM (default: from airspace.json; 0 disables)")
    parser.add_argument("--ground-freq", type=float, default=None,
                        help="Ground MHz, AM (default: from airspace.json; 0 disables)")
    parser.add_argument("--control-freq", type=float, default=None,
                        help="Control MHz, AM (default: from airspace.json; 0 disables)")
    parser.add_argument("--stingray-freq", type=float, default=None,
                        help="Stingray/AWACS MHz, AM (default: from airspace.json; 0 disables)")
    parser.add_argument("--atis-interval", type=float, default=5.0,
                        help="silence in seconds after each ATIS broadcast (0 disables repeats)")
    parser.add_argument("--name", default=None,
                        help="SRS client name (default: airfield tower name)")
    parser.add_argument("--eam", default=None, help="External AWACS Mode password")
    parser.add_argument("--stt-model", default=None,
                        help="Whisper model (default: auto — large-v3 on "
                             "GPU, medium.en on CPU)")
    parser.add_argument("--stt-device", default="auto",
                        choices=["auto", "cpu", "cuda"],
                        help="STT device (default: auto — cuda if available)")
    parser.add_argument("--stt-compute", default="auto",
                        help="STT compute type (default: auto — float16 on GPU, "
                             "int8 on CPU)")
    parser.add_argument("--voice", default="en_US-amy-medium",
                        help="Piper voice for Tower (default: en_US-amy-medium)")
    parser.add_argument("--ground-voice", default="en_US-ryan-medium",
                        help="Piper voice for Ground (default: en_US-ryan-medium)")
    parser.add_argument("--control-voice", default="en_US-lessac-medium",
                        help="Piper voice for Control (default: en_US-lessac-medium)")
    parser.add_argument("--stingray-voice", default="en_US-joe-medium",
                        help="Piper voice for Stingray/AWACS (default: en_US-joe-medium)")
    parser.add_argument("--atis-voice", default="en_GB-alan-medium",
                        help="Piper voice for ATIS (default: en_GB-alan-medium)")
    parser.add_argument("--log", default="/tmp/atc_log.txt")
    parser.add_argument("--audio-dir", default="/tmp/atc_audio")
    parser.add_argument("--save-audio", action="store_true",
                        help="save received/transmitted audio as WAVs for "
                             "debugging (off by default)")
    parser.add_argument("--keep", type=int, default=10,
                        help="how many rx WAVs to keep with --save-audio")
    parser.add_argument("--gain", type=float, default=1.0,
                        help="input gain for received audio (STT), 1.0 = none")
    parser.add_argument("--tx-volume", type=float, default=0.6,
                        help="output volume for the ATC voices (TTS), 1.0 = "
                             "unchanged; e.g. 0.6 to quieten loud voices")
    parser.add_argument("--speech-rate", type=float, default=0.7,
                        help="Piper length_scale; lower = faster (0.6-1.0)")
    parser.add_argument("--state-host", default="127.0.0.1")
    parser.add_argument("--state-port", type=int, default=10309)
    parser.add_argument("--no-state", action="store_true",
                        help="disable the DCS state bridge (no live positions)")
    parser.add_argument("--map-port", type=int, default=0,
                        help="serve the live map view on this port (0 disables)")
    parser.add_argument("--map-host", default="0.0.0.0",
                        help="bind address for the map view")
    parser.add_argument("--control-file", default=None,
                        help="state file the map writes the requested airfield "
                             "to before exiting for a restart (default: "
                             "atc/.control). Read by run_server.sh.")
    parser.add_argument("--tracks-file", default=None,
                        help="save/restore flight trails here for debrief. "
                             "Defaults to atc/debrief/tracks_<field>_<time>.json.")
    parser.add_argument("--no-debrief", action="store_true",
                        help="do not save a debrief (trail + comms) for this "
                             "session (saved by default)")
    parser.add_argument("--replay", default=None, metavar="FILE",
                        help="review a saved debrief file on the map, read-only "
                             "(implies loading it as the tracks file)")
    parser.add_argument("--no-announce", action="store_true",
                        help="skip the one-time 'ATC online' announcement")
    parser.add_argument("--debug", action="store_true",
                        help="log routing/state detail for every transmission, "
                             "and enable the legacy in-game chat mirror for "
                             "all radio traffic")
    args = parser.parse_args()

    from piper import PiperVoice
    from piper.config import SynthesisConfig

    # The airfield config is the single source of truth: frequency, tower name
    # and active runway all come from airspace.json. CLI flags override.
    airspace = Airspace.load(args.airspace) if args.airspace else Airspace.load()
    airfield = airspace.get(args.airfield)
    if airfield is None:
        raise SystemExit(f"airfield {args.airfield!r} not found in airspace.json")
    freq_mhz = args.freq if args.freq is not None else airfield.frequency_mhz
    if not freq_mhz:
        raise SystemExit(f"airfield {args.airfield!r} has no frequency_mhz in airspace.json")
    name = args.name if args.name is not None else airfield.tower
    atis_mhz = args.atis_freq if args.atis_freq is not None else airfield.atis_frequency_mhz
    ground_mhz = args.ground_freq if args.ground_freq is not None else airfield.ground_frequency_mhz
    control_mhz = args.control_freq if args.control_freq is not None else airfield.control_frequency_mhz
    stingray_mhz = args.stingray_freq if args.stingray_freq is not None else airfield.stingray_frequency_mhz

    freq_hz = round(freq_mhz * 1_000_000)
    atis_hz = round(atis_mhz * 1_000_000) if atis_mhz else None
    ground_hz = round(ground_mhz * 1_000_000) if ground_mhz else None
    control_hz = round(control_mhz * 1_000_000) if control_mhz else None
    stingray_hz = round(stingray_mhz * 1_000_000) if stingray_mhz else None
    # frequency (Hz) -> controller role, for routing incoming transmissions
    controller_by_freq = {freq_hz: Controller.TOWER}
    if ground_hz:
        controller_by_freq[ground_hz] = Controller.GROUND
    if control_hz:
        controller_by_freq[control_hz] = Controller.CONTROL
    if stingray_hz:
        controller_by_freq[stingray_hz] = Controller.STINGRAY
    log_path = Path(args.log)
    audio_dir = Path(args.audio_dir)
    save_audio = args.save_audio  # capture rx/tx WAVs for debugging (opt-in)
    if save_audio:
        audio_dir.mkdir(parents=True, exist_ok=True)

    stt_backend = os.environ.get("ATC_STT_BACKEND", "local").strip().lower()
    if stt_backend == "local":
        from faster_whisper import WhisperModel

        stt_model, stt_device, stt_compute = resolve_stt(
            args.stt_model, args.stt_device, args.stt_compute)
        if stt_device == "cuda":
            preload_cuda_libs()
        print(f"[*] Loading Whisper '{stt_model}' on {stt_device} ({stt_compute})...")
        stt = WhisperModel(stt_model, device=stt_device, compute_type=stt_compute)
    elif stt_backend == "api":
        from speech_api import SpeachesClient

        stt_device = "api"
        stt_url = os.environ.get("ATC_STT_BASE_URL", "").strip()
        if not stt_url:
            raise SystemExit("ATC_STT_BASE_URL is required when ATC_STT_BACKEND=api")
        stt_model = (os.environ.get("ATC_STT_API_MODEL")
                     or args.stt_model
                     or "Systran/faster-whisper-large-v3")
        stt = SpeachesClient(
            stt_url,
            stt_model,
            os.environ.get("ATC_STT_API_KEY", ""),
            timeout=float(os.environ.get("ATC_STT_API_TIMEOUT", "45")),
        )
        print(f"[*] Using STT API {stt_url} (model {stt_model})")
    else:
        raise SystemExit("ATC_STT_BACKEND must be 'local' or 'api'")
    try:
        llm_settings = LLMSettings.from_env()
    except ValueError as error:
        raise SystemExit(f"Invalid LLM settings: {error}") from error
    llm_provider = None
    if llm_settings.enabled:
        if llm_settings.provider != "codex":
            raise SystemExit(f"Unsupported LLM provider: {llm_settings.provider}")
        try:
            llm_provider = TimedProvider(
                CodexProvider(model=llm_settings.model or ""),
                timeout_seconds=llm_settings.timeout_seconds,
            )
        except (RuntimeError, ValueError) as error:
            raise SystemExit(f"Could not initialize LLM assist: {error}") from error
        print(f"[*] LLM assist enabled (provider={llm_settings.provider}, "
              f"model={llm_settings.model}, debug={llm_settings.debug_notice})")

        def warm_up_llm(provider=llm_provider.provider) -> None:
            started = time.monotonic()
            try:
                provider.warm_up()
            except Exception as error:  # noqa: BLE001 - assist is optional
                print(f"[!] LLM warm-up failed: {type(error).__name__}: {error}")
            else:
                print(f"[*] LLM ready after {time.monotonic() - started:.1f} s")

        threading.Thread(target=warm_up_llm, daemon=True,
                         name="atc-llm-warm-up").start()
    else:
        print("[*] LLM assist disabled")
    # A distinct voice per controller adds immersion: Tower, Ground, Control and
    # ATIS each sound like a different controller.
    voice_names = {
        Controller.TOWER: args.voice,
        Controller.GROUND: args.ground_voice,
        Controller.CONTROL: args.control_voice,
        Controller.STINGRAY: args.stingray_voice,
    }
    voices: dict[str, PiperVoice] = {}
    for voice_name in dict.fromkeys([*voice_names.values(), args.atis_voice]):
        print(f"[*] Loading Piper voice '{voice_name}'...")
        voices[voice_name] = PiperVoice.load(f"voices/{voice_name}.onnx")
    voice_for = {ctrl: voices[v] for ctrl, v in voice_names.items()}
    atis_voice = voices[args.atis_voice]

    # The brain uses live positions to make inbound replies distance-aware and
    # to warn on unannounced CTR entry / occupied-runway go-arounds.
    state = None if args.no_state else StateClient(args.state_host, args.state_port)
    callsigns = CallsignRegistry()
    if state is not None:
        try:
            slots = state.callsigns()
            if slots:
                callsigns = CallsignRegistry.from_mission(slots)
                print(f"[*] Callsigns from mission: {len(callsigns.names)} flights "
                      f"({', '.join(callsigns.names[:8])}...)")
        except (OSError, RuntimeError) as error:
            print(f"[*] Could not read mission callsigns ({error}); using defaults")
    brain = AtcBrain(tower=airfield.tower, runway=airfield.active_runway,
                     phraseology=Phraseology.load(), callsigns=callsigns,
                     ground=airfield.ground, control=airfield.control,
                     stingray=airfield.stingray,
                     gates=list(airfield.gates), gate_locator=airfield.nearest_gate,
                     airfield=airfield)
    tracker = CtrTracker(airfield)
    # No runway in this banner: the active runway is only known after the first
    # weather refresh, which logs "Active runway … (wind …)" below.
    print(f"[*] Airfield {airfield.name}: {airfield.tower}, {freq_mhz:.3f} MHz, "
          f"CTR ceiling {airfield.ctr.ceiling_ft_agl:.0f} ft AGL")
    print("[*] Ready.")

    def log(line: str) -> None:
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        text = f"[{stamp}] {line}"
        print(text, flush=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(text + "\n")

    debug_marks = DebugMarkWriter(
        Path(__file__).with_name("debrief"), airfield.name,
        os.environ.get("ATC_VERSION") or "dev",
        os.environ.get("ATC_GIT_SHA") or "unknown")

    def debug(line: str) -> None:
        """Extra routing/state detail, only when --debug is set."""
        if args.debug:
            log(f"DBG {line}")

    def apply_gain(pcm: bytes) -> bytes:
        return scale_pcm(pcm, args.gain)

    def peak_dbfs(pcm: bytes) -> float:
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        if not samples.size:
            return -120.0
        peak = float(np.abs(samples).max()) / 32768.0
        return 20 * math.log10(max(peak, 1e-6))

    def save_wav(pcm: bytes) -> Path | None:
        if not save_audio:
            return None
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        path = audio_dir / f"rx_{stamp}.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            wav.writeframes(pcm)
        if args.keep > 0:
            wavs = sorted(audio_dir.glob("rx_*.wav"), key=lambda p: p.stat().st_mtime)
            for old in wavs[:-args.keep]:
                old.unlink(missing_ok=True)
        return path

    # Piper mispronounces some names; spell them phonetically for synthesis
    # but log the real text.
    PRONUNCIATION = {
        "Kutaisi": "koo-tie-see",
        "Batumi": "bah-too-me",
    }

    # Piper synthesis is CPU-heavy and shared, so serialise it. Transmission,
    # however, is per agency: each controller frequency has its own SRS client
    # (see `clients`), so a long ATIS on one frequency can never block a Tower
    # reply on another — they are independent clients with independent TX queues.
    tts_lock = threading.Lock()

    def client_for(controller: Controller | None, freq: int | None = None):
        """The SRS client to transmit on for a controller role/frequency.

        ATIS goes out on its own client (keyed by frequency). Everything else
        uses the agency's client, falling back to Tower when a role has no own
        client (e.g. it was disabled).
        """
        if freq is not None and atis_hz and freq == atis_hz and atis_client:
            return atis_client
        if controller is not None:
            c = clients.get(controller)
            if c is not None:
                return c
        return clients[Controller.TOWER]

    def clip_for(controller: Controller | None) -> AtcClip | None:
        """Records a call of this controller, if REC is on."""
        if recorder is None or not recorder.on:
            return None
        return AtcClip(recorder, controller.value if controller else "tower")

    def speak(text: str, freq: int = freq_hz, voice=None,
              controller: Controller | None = None,
              agency: str | None = None, log_chatter: bool = True,
              callsign: str = "",
              audio_cache: dict[str, bytes] | None = None,
              radio_policy: str = RADIO_NORMAL_POLICY[0],
              radio_wait: float = RADIO_NORMAL_POLICY[1]) -> float | None:
        """TTS the reply in the given voice and transmit it on the frequency.

        `log_chatter=False` transmits without recording the line in the log or
        map chatter — used for identical repeated ATIS broadcasts.
        """
        # Keep the last addressed ATC message available for a pilot's
        # "say again", including radar driven calls that bypass brain.handle().
        if callsign:
            with lock:
                brain.remember_transmission(callsign, text)
        # TopGun easter egg: if the reply is the canonical denial, play the
        # drop-in clip instead of synthesising the line (its presence is the
        # switch; see topgun.enabled()).
        if topgun_neg_clip is not None and text == topgun.NEGATIVE_LINE:
            # Pin the film line to the pilot so spawn debrief keeps it
            # (`_filter_chatter` matches the extracted callsign, not "tower").
            pin = f"{callsign}, {text}" if callsign else text
            play_wav(topgun_neg_clip, freq, controller, text=pin)
            return
        spoken = text
        for word, phonetic in PRONUNCIATION.items():
            spoken = spoken.replace(word, phonetic)
        # Expand the common written abbreviation for speech without changing
        # the readable text stored in logs or debrief chatter.
        spoken = re.sub(r"\bft\b", "feet", spoken, flags=re.IGNORECASE)
        # Read ATC numbers digit-by-digit (headings, wind, runway, QNH) and drop
        # the callsign dash ("Colt 1-1" -> "Colt one one"). Synthesis-only: the
        # log/chatter below still show the real text.
        spoken = spell_atc_numbers(spoken)
        # Default to the voice of the controller we are speaking as, so a call
        # that passes `controller=` but no explicit `voice=` still uses the
        # right voice (e.g. Control's radar climb/descent, not Tower's).
        if voice is None:
            voice = voice_for.get(controller, voice_for[Controller.TOWER])
        pcm48k = audio_cache.get(text) if audio_cache is not None else None
        if pcm48k is None:
            with tts_lock:
                syn_config = SynthesisConfig(length_scale=args.speech_rate)
                chunks = list(voice.synthesize(spoken, syn_config=syn_config))
                rate = chunks[0].sample_rate
                pcm22k = b"".join(c.audio_int16_bytes for c in chunks)
                pcm48k = resample_to_48k(pcm22k, rate)
                if audio_cache is not None:
                    audio_cache[text] = pcm48k
        # Apply current output volume on each playback, even when reusing cached
        # synthesis, so the runtime "trainer, volume X" override still takes effect.
        volume = brain.tx_volume if brain.tx_volume is not None else args.tx_volume
        pcm48k = scale_pcm(pcm48k, volume)
        # Transmit outside the synthesis lock; the per-agency client queues audio.
        clip = None if agency == "atis" else clip_for(controller)
        client_for(controller, freq).transmit(
            pcm48k, freq, wait_after=radio_wait,
            emergency=(radio_policy == "emergency"), label=text, to=callsign,
            on_air=clip and clip.on_air)
        audio_duration = len(pcm48k) / (SAMPLE_RATE * 2)
        if callsign:
            with lock:
                brain.mark_transmission_spoken(callsign, text, audio_duration)
        if save_audio:
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            with wave.open(str(audio_dir / f"tx_{stamp}.wav"), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(SAMPLE_RATE)
                wav.writeframes(pcm48k)
        if log_chatter:
            tag = f"[{controller.value}] " if controller else ""
            log(f"{tag}ATC (tx): \"{text}\"")
            # TopGun denial has no callsign in the film line; prefix so spawn
            # debrief keeps the clip (filter matches extracted callsign).
            chatter_text = text
            if text == topgun.NEGATIVE_LINE and callsign:
                chatter_text = f"{callsign}, {text}"
            chatter("tx", freq, agency or (controller.value if controller else "atc"),
                    chatter_text, agency or controller, clip=clip)
        return audio_duration

    def freq_for(controller: Controller) -> float:
        """Frequency (Hz) for a controller role, for the chatter log."""
        for hz, ctrl in controller_by_freq.items():
            if ctrl == controller:
                return hz
        return freq_hz

    def working_controller(callsign: str) -> Controller:
        """Last agency this pilot talked to; Tower if they have never checked in.

        Unsolicited calls (CTR warning, go-around, TopGun sting) must go on the
        frequency the pilot is actually on — this trainer has no Guard, and a
        Tower-only call never reaches someone still on Control.
        """
        with lock:
            return brain.working_controller(callsign)

    def speak_to_pilot(callsign: str, text: str,
                       radio_policy: str = RADIO_NORMAL_POLICY[0],
                       radio_wait: float = RADIO_NORMAL_POLICY[1]) -> None:
        """Unsolicited TX on the pilot's working frequency."""
        ctrl = working_controller(callsign)
        speak(text, freq=freq_for(ctrl), controller=ctrl, callsign=callsign,
              radio_policy=radio_policy, radio_wait=radio_wait)

    def play_wav(path, freq: int = freq_hz,
                 controller: Controller | None = None,
                 text: str = "") -> None:
        """Transmit a drop-in WAV clip (TopGun easter egg). Serialised with TTS
        so the clip and a spoken reply can never overlap on the frequency.

        `text` is the film line recorded in the debrief chatter so the map
        shows that the clip played (the bot log already has `tx wav`).
        """
        with wave.open(str(path), "rb") as wav:
            channels = wav.getnchannels()
            rate = wav.getframerate()
            frames = wav.readframes(wav.getnframes())
        if channels != 1:
            raise ValueError(f"{path}: expected mono, got {channels} channels")
        pcm48k = frames if rate == SAMPLE_RATE else resample_to_48k(frames, rate)
        clip = clip_for(controller)
        with tts_lock:
            client_for(controller, freq).transmit(pcm48k, freq, label=text,
                                                  on_air=clip and clip.on_air)
        tag = f"[{controller.value}] " if controller else ""
        log(f"{tag}ATC (tx wav): {Path(path).name}")
        line = text or Path(path).name
        chatter("tx", freq, controller.value if controller else "atc",
                line, controller, clip=clip)

    def transcribe(pcm: bytes, who: str, duration: float,
                   controller: Controller,
                   recording: dict | None = None) -> str:
        """STT one transmission. Runs in the controller's worker thread."""
        peak = peak_dbfs(pcm)
        wav_path = save_wav(pcm)
        started = time.monotonic()
        with lock:
            hint_names = brain.stt_flight_names()
        hotwords = stt_hint(hint_names, [airfield.name, airfield.tower])
        try:
            if stt_backend == "api":
                segments = stt.transcribe(resample_16k(pcm), hotwords)
            else:
                segments, _ = stt.transcribe(
                    resample_16k(pcm),
                    language="en",
                    # Beam search (not greedy): on GPU we have the headroom, and a wider
                    # beam recovers more on noisy radio audio. 1 on CPU to stay fast.
                    beam_size=1 if stt_device == "cpu" else 5,
                    vad_filter=True,
                    # Don't let one segment's text bias the next: on short/noisy clips
                    # this causes repeat-hallucination loops.
                    condition_on_previous_text=False,
                    # Bias toward callsigns currently online without making that hint
                    # the decoder's prefix (which can hallucinate on silence).
                    hotwords=hotwords,
                )
        except Exception as exc:  # noqa: BLE001 - a failed API call must not crash the ATC loop
            log(f"[{controller.value}] STT API request failed ({type(exc).__name__}); ignoring transmission")
            segments = []
        segments = list(segments)  # materialise: the guard below re-reads them
        text = " ".join(s.text.strip() for s in segments).strip()
        # Drop a transcript the model itself flagged as non-speech (a PTT click
        # or breath can decode to a hallucinated phrase).
        if is_probably_non_speech(segments):
            text = ""
        latency = (time.monotonic() - started) * 1000
        wav_note = f", wav {wav_path.name}" if wav_path else ""
        speech = {"seconds": round(duration, 1), "stt_ms": round(latency),
                  "peak_dbfs": round(peak),
                  "confidence": speech_confidence(segments)}
        if text:
            marker_note = parse_debug_mark(text)
            if marker_note is not None:
                capture_debug_mark(who, marker_note, controller, duration,
                                   latency, source="radio", recording=recording)
                return ""  # save the marker without replying over SRS
        if not text:
            log(f"[{controller.value}] {who}: <unclear>  "
                f"({duration:.1f} s, peak {peak:.0f} dBFS{wav_note})")
            chatter("rx", freq_for(controller), who, UNHEARD, controller,
                    speech=speech, recording=recording)
            return UNHEARD
        log(f"[{controller.value}] {who}: \"{text}\"  (stt {latency:.0f} ms, "
            f"{duration:.1f} s, peak {peak:.0f} dBFS{wav_note})")
        chatter("rx", freq_for(controller), who, text, controller,
                speech=speech, recording=recording)
        return text

    warned_ambiguous = set()  # speakers already warned about multiple matches

    def unit_for_speaker(who: str):
        """The live player unit whose identity matches an SRS speaker name.

        The SRS name and the DCS player name need not be the same, and the TTI
        mission has many slots sharing one callsign (several "Springfield11"
        aircraft). `state_client.resolve_player_unit` tries player-name, then the
        callsign the brain learned for this speaker, then the flight callsign
        the SRS name implies, and only then (solo) the lone online pilot — and
        returns None on ambiguity, so radar never binds to the wrong aircraft.
        """
        if state is None or not who:
            return None
        try:
            units = state.aircraft()
        except (OSError, RuntimeError) as error:
            log(f"state bridge unavailable: {error}")
            return None
        with lock:
            learned = brain.callsign_for_speaker(who)
            if learned == who:
                learned = ""  # not learned yet
            solo = len(units) == 1
            # Prefer locating by SRS position when the mission reports it (and
            # it is non-zero), to disambiguate players who share a name.
            pos = None
            if client is not None:
                try:
                    p = client.client_position(who)
                    if p and (abs(p[0]) > 1e-6 or abs(p[1]) > 1e-6):
                        pos = p
                except Exception:
                    pos = None
            unit = resolve_player_unit(units, who, learned, solo=solo,
                                       speaker_pos=pos)
        if unit is None and units and _ambiguity_would_help(who, units):
            key = norm_identity(who)
            if key not in warned_ambiguous:
                warned_ambiguous.add(key)
                log(f"radar: could not uniquely resolve speaker {who!r} to a "
                    f"live unit ({len(units)} player units online)")
        if map_service is not None:
            map_service.speaker_matched(who, unit.player if unit else "")
        return unit

    def _ambiguity_would_help(who: str, units) -> bool:
        """True if resolving `who` failed only because of a duplicate identity."""
        key = norm_identity(who)
        matches = [u for u in units if norm_identity(u.player) == key
                   or norm_identity(u.callsign) == key]
        return len(matches) > 1

    def track_for(who: str):
        """Live CTR track for the transmitting aircraft, or None."""
        ac = unit_for_speaker(who)
        return None if ac is None else live_track(tracker, ac)

    # Every live unit (players + AI), for sequencing clearances.
    traffic = LastKnownTraffic(state)

    # One worker thread per controller frequency, sharing the brain + tracker.
    # The lock guards brain/tracker so two controllers can't interleave a
    # read-modify-write on the same pilot's state.
    lock = threading.RLock()
    shared = SharedState(brain=brain, lock=lock, track_for=track_for,
                         transcribe=transcribe, speak=speak, log=log,
                         debug=debug, traffic=traffic)
    workers = {hz: ControllerWorker(controller, hz, shared,
                                    voice=voice_for[controller])
               for hz, controller in controller_by_freq.items()}

    # Optional live map view (Leaflet) showing aircraft + their flight phase.
    # With --debug, fly the trails to atc/debrief/tracks_<field>_<time>.json (or
    # --tracks-file) so a sortie can be replayed for after-action review after
    # the bot stops. --replay loads a saved file read-only.
    map_service = None
    recorder = None  # voice_recorder.py: the REC button of the map
    if args.map_port:
        from map_server import (start_map_server, ControlPlane, DEBRIEF_DIR,
                                RESTART_EXIT_CODE)
        tracks_file = args.replay or args.tracks_file
        debrief_dir = None
        if tracks_file is None and not args.no_debrief:
            # One named snapshot per pilot spawn:
            # atc/debrief/tracks_<field>_<player>_<callsign>_<time>.json
            # Saved by default (not only with --debug); --no-debrief opts out.
            DEBRIEF_DIR.mkdir(parents=True, exist_ok=True)
            debrief_dir = DEBRIEF_DIR

        # Web-driven restart / airfield switch. The map server runs inside this
        # process, so it cannot restart the bot itself: it writes the requested
        # airfield to a small state file and asks us to exit with a sentinel
        # code. The outer run_server.sh loop reads the file and relaunches the
        # bot with the new --airfield. Airfields are validated against the
        # loaded config (an allowlist), so the endpoint can never launch an
        # arbitrary --airfield.
        control_file = (Path(args.control_file) if args.control_file
                        else Path(__file__).with_name(".control"))

        def on_control_exit(action: str, new_airfield: str, save: bool) -> None:
            # Persist the debrief before leaving, so a web-driven restart does
            # not lose the sortie trail.
            if map_service is not None:
                map_service.save_tracks()
            if action == "restart":
                print(f"[*] Restart requested -> airfield {new_airfield} "
                      f"(exit {RESTART_EXIT_CODE})")
                os._exit(RESTART_EXIT_CODE)
            print("[*] Stop requested via the map.")
            os._exit(0)

        control = ControlPlane(airspace.names(), control_file,
                               on_control_exit, airfield.name, debug=args.debug)
        _server, map_service = start_map_server(
            airfield, brain, state, args.map_port,
            host=args.map_host, lock=lock, log=log, tracks_file=tracks_file,
            replay=bool(args.replay), control=control, debrief_dir=debrief_dir)
        if debrief_dir is not None:
            recorder = map_service.recorder = VoiceRecorder(
                debrief_dir / VOICE_FOLDER, log,
                # Not with the debriefs: those are copied to other computers.
                switch=Path(__file__).with_name(".rec"))
            if recorder.on:
                log("REC is still ON: what the pilots and ATC say is saved")

    # Last speaker to transmit, so a TX mirror can be addressed to them.
    _debug_reply_to = [""]

    def chatter(kind: str, freq_hz: float, who: str, text: str,
                controller: Controller | str | None = None,
                speech: dict | None = None,
                recording: dict | None = None,
                clip: AtcClip | None = None) -> None:
        """Push one radio event to the map's chatter log (if the map is on)."""
        if map_service is not None:
            if isinstance(controller, Controller):
                agency = controller.value
            else:
                agency = controller or ""
            map_service.log_chatter(kind, freq_hz / 1e6, who, text, agency,
                                    speech=speech, recording=recording, clip=clip)
        # Legacy in-game chat mirror is a debug aid only. Normal pilot echo is
        # written separately to the DCS mission log when enabled with echo on.
        # This chat side channel never feeds the brain.
        if state is not None:
            if kind == "rx":
                _debug_reply_to[0] = who
                if args.debug:
                    _mirror(f"RX {who}: {text}", who)
            elif args.debug:
                _mirror(f"TX {who}: {text}", _debug_reply_to[0])
            pilot = who if kind == "rx" else _debug_reply_to[0]
            # A pilot's own call is echoed as it was understood, see below.
            if ((kind == "tx" or kind == "rx" and text == UNHEARD)
                    and _mission_log_for(pilot)):
                _mission_radio_line(kind, freq_hz, controller, text, pilot)

    def understood_as(controller: Controller, who: str, text: str,
                      understood: str) -> None:
        """Show people the call as the bot understood it."""
        if understood != text:
            log(f"[{controller.value}] {who} understood as: \"{understood}\"")
        if map_service is not None:
            map_service.understood(who, text, understood)
        if state is not None and _mission_log_for(who):
            _mission_radio_line("rx", freq_for(controller), controller,
                                understood or text, who)

    shared.understood = understood_as

    def _mission_log_for(who: str) -> bool:
        if not who:
            return False
        with lock:
            callsign = brain.callsign_for_speaker(who)
            return brain.mission_radio_log_enabled(callsign)

    def _mirror(line: str, player: str) -> None:
        # The bridge targets a player by their DCS player name, but `player` here
        # is the SRS name / callsign, which can differ (TTI shares many slots per
        # callsign). Resolve to the live DCS unit's player name so the mirror is
        # addressed to the pilot; if we can't, the bridge falls back to a
        # mission-wide outText (still shows, just to everyone).
        name = player
        ac = unit_for_speaker(player)
        if ac is not None and ac.player:
            name = ac.player
        try:
            state.message(line, player=name)
        except (OSError, RuntimeError):
            pass  # bridge down / no message API; the debug log is best-effort

    def _mission_radio_line(kind: str, freq_hz: float,
                            controller: Controller | str | None,
                            text: str, pilot: str) -> None:
        """Write the opt-in transcript in the pilot's DCS mission log."""
        if state is None or not pilot:
            return
        agency = (controller.value if isinstance(controller, Controller)
                  else str(controller or "").lower())
        labels = {
            "ground": "GROUND", "tower": "TOWER", "control": "CONTROL",
            "stingray": "STINGRAY", "atis": "ATIS",
        }
        label = labels.get(agency)
        channel = airfield.channels.get(agency)
        if not label or not channel:
            return
        aircraft = unit_for_speaker(pilot)
        if aircraft is None or not aircraft.player:
            return
        speaker = "YOU" if kind == "rx" else label
        line = (f'{time.strftime("%H:%M:%S")} - {speaker.ljust(8)} '
                f'(Ch {channel}): "{text}"')
        try:
            state.message(line, player=aircraft.player, mission=True)
        except (OSError, RuntimeError):
            pass  # optional destination; do not affect the existing echo/logs

    def capture_debug_mark(who: str, note: str,
                           controller: Controller | None,
                           duration: float = 0.0,
                           stt_latency_ms: float = 0.0,
                           source: str = "radio",
                           recording: dict | None = None) -> None:
        """Save a point-in-time state record and notify this pilot privately."""
        units = []
        snapshot_error = ""
        if state is not None:
            try:
                units = state.all_units()
            except Exception as error:
                snapshot_error = str(error)
        else:
            snapshot_error = "DCS state bridge disabled"

        players = [unit for unit in units if unit.player]
        srs_position = None
        if client is not None:
            try:
                candidate = client.client_position(who)
                if candidate and (abs(candidate[0]) > 1e-6
                                  or abs(candidate[1]) > 1e-6):
                    srs_position = candidate
            except Exception:
                pass
        with lock:
            learned = brain.callsign_for_speaker(who)
            if learned == who:
                learned = ""
            aircraft = resolve_player_unit(
                players, who, learned, solo=(len(players) == 1),
                speaker_pos=srs_position)
            callsign = learned
            if not callsign and aircraft is not None:
                callsign = slot_callsign(aircraft.callsign) or aircraft.callsign
            pilot_states = pilot_state_snapshot(brain)
            atc_state = {
                "runway": brain.runway,
                "wind": brain.wind,
                "wind_direction_deg": brain.wind_dir,
                "wind_speed_mps": brain.wind_speed,
                "qnh": brain.qnh,
                "weather": brain.weather,
                "bullseye": list(brain.bullseye) if brain.bullseye else None,
                "pilots": pilot_states,
            }
            marker_positions = {}
            for unit in players:
                callsign = brain.callsign_for_speaker(unit.player)
                if callsign == unit.player:
                    callsign = slot_callsign(unit.callsign) or unit.callsign
                point = {"lat": unit.lat, "lon": unit.lon}
                marker_positions[callsign] = point
                marker_positions[unit.callsign] = point

        local_stamp = datetime.datetime.now().astimezone().strftime("%H:%M:%S")
        marker_guid = uuid.uuid4().hex[:8].upper()
        event = {
            "guid": marker_guid,
            "note": note,
            "transcription": "DEBUG" + (f" {note}" if note else ""),
            "requester": {
                "source": source,
                "srs_name": who if source == "radio" else "",
                "callsign": callsign or "",
                "dcs_player": aircraft.player if aircraft else "",
                "unit": aircraft.callsign if aircraft else "",
                "unit_type": aircraft.type if aircraft else "",
            },
            "radio": {
                "agency": controller.value if controller else "",
                "frequency_mhz": freq_for(controller) / 1e6 if controller else None,
                "transmission_duration_s": duration,
                "stt_latency_ms": round(stt_latency_ms),
            },
            "aircraft_picture": aircraft_snapshot(units),
            "map_positions": marker_positions,
            "atc_state": atc_state,
        }
        if snapshot_error:
            event["snapshot_error"] = snapshot_error
        try:
            sequence = debug_marks.append(event)
        except (OSError, TypeError, ValueError) as error:
            log(f"DEBUG MARK save failed for {who!r}: {error}")
            return

        if map_service is not None:
            try:
                map_service.record_debug_marker({
                    "guid": marker_guid,
                    "label": f"DEBUG {marker_guid}",
                    "t": local_stamp,
                    "note": note,
                    "positions": marker_positions,
                    **(recording or {}),
                })
            except Exception as error:
                log(f"DEBUG MARK {marker_guid} debrief/map attach failed: {error}")

        log(f"DEBUG MARK #{sequence} {marker_guid} {who} "
            f"({callsign or 'callsign unknown'}) "
            f"saved to {debug_marks.path.name} "
            f"version={debug_marks.version} sha={debug_marks.git_sha}")
        if (source == "radio" and state is not None
                and aircraft is not None and aircraft.player):
            display = f"{local_stamp} - DEBUG {marker_guid}"
            if note:
                display += f": {note[:240]}"
            try:
                if not state.message(display, player=aircraft.player,
                                     duration=8.0, mission=True):
                    log(f"DEBUG MARK DCS notice not delivered to {aircraft.player}")
            except Exception as error:
                log(f"DEBUG MARK DCS notice failed: {error}")
        elif source == "radio" and state is not None:
            log(f"DEBUG MARK could not resolve {who!r} to a DCS player; "
                "snapshot was saved without an in-game notice")

    def problem(line: str) -> None:
        """Log an error, and note it in the session file."""
        log(f"[!] {line}")
        if map_service is not None:
            map_service.session_note("problem", text=line)

    if map_service is not None:
        shared.record_situation = map_service.record_situation
        shared.problem = problem
        map_service.about = {
            "agencies": {controller.value: round(hz / 1e6, 3)
                         for hz, controller in controller_by_freq.items()},
            "stt": f"{stt_backend} {stt_device}"}
        map_service.debug_marker_callback = lambda: capture_debug_mark(
            "map", "", None, source="map")

    # Wording coach (coach mode): a coaching note is a direct in-game message
    # to the pilot who made the call — never spoken on the radio, so the
    # frequency stays clean for everyone else. Logged to the map chatter too
    # (kind "coach") so a debrief shows what was taught.
    def coach_note(who: str, note: str) -> None:
        _mirror(f"COACH: {note}", who)
        if map_service is not None:
            map_service.log_chatter("coach", 0.0, who, note, "coach")

    shared.coach = coach_note

    def trainer_info_to_player(player: str, report: str) -> None:
        """Write a private trainer report to one known DCS player."""
        if state is None or not player:
            return
        try:
            if not state.message(report, player=player, mission=True):
                log(f"Trainer info for {player!r} was not delivered to the mission log")
        except (OSError, RuntimeError) as error:
            log(f"Trainer info delivery failed for {player!r}: {error}")

    def trainer_info(who: str, report: str) -> None:
        """Write a private trainer state report to the DCS mission log."""
        aircraft = unit_for_speaker(who)
        if state is None or aircraft is None or not aircraft.player:
            log(f"Trainer info for {who!r} could not be delivered to the mission log")
            return
        trainer_info_to_player(aircraft.player, report)

    shared.trainer_info = trainer_info
    if llm_provider is not None:
        shared.llm_assist = llm_provider.interpret
        if llm_settings.debug_notice:
            # Private DCS mission-log notice plus local bot log. This is debug
            # text only and is never transmitted over SRS.
            def llm_notice(who: str, note: str) -> None:
                log(f"LLM assist [{who}]: {note}")
                trainer_info(who, f"LLM assist: {note}")
            shared.llm_notice = llm_notice

        def llm_trace(who: str, agency: str, stage: str, trace: str) -> None:
            # Request and response are separate timestamped events so the
            # waiting interval is visible in the debrief/map timeline.
            if map_service is not None:
                map_service.log_chatter(f"llm_{stage}", 0.0, who, trace, agency)
            log(f"LLM {stage} [{who} {agency}]: {trace}")

        shared.llm_trace = llm_trace


    # Position snapshots at key-up: the pilot reads their instruments while
    # speaking, so the state that matches what they SAYS is the track at
    # transmission START — not at parse time, where seconds of Whisper STT
    # have already moved the aircraft past the reported position.
    _start_tracks: dict[tuple[int, str], object] = {}
    start_tracks_lock = threading.Lock()

    def on_start(freq: float, who: str) -> None:
        started_at = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        log(f"SRS RX start at={started_at}: {who} on "
            f"{freq / 1_000_000:.3f} MHz")
        try:
            track = track_for(who)
        except Exception:
            track = None
        with start_tracks_lock:
            if track is not None:
                _start_tracks[(round(freq), who)] = track
        if round(freq) in workers:
            with lock:
                brain.mic_open(who)

    # The call that has just ended -> its recording, from `on_packets` to `on_end`.
    recordings: dict[tuple[int, str], dict] = {}

    def on_packets(freq: float, who: str, packets: list[bytes],
                   duration: float) -> None:
        """SRS rx callback, just before `on_end`: record it, if REC is on."""
        recordings.pop((round(freq), who), None)
        if recorder is None:
            return
        began = time.time() - duration
        name = recorder.save(who, packets, began)
        if name:
            recordings[round(freq), who] = {"sound": name,
                                            "said_at": round(began, 2)}

    def on_end(freq: float, who: str, pcm: bytes, duration: float) -> None:
        """SRS rx callback: enqueue to the right controller worker (never blocks)."""
        ended_at = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        log(f"SRS RX end at={ended_at}: {who} on {freq / 1_000_000:.3f} MHz; "
            f"duration={duration:.2f}s, {len(pcm)} bytes")
        with start_tracks_lock:
            start_track = _start_tracks.pop((round(freq), who), None)
        recording = recordings.pop((round(freq), who), None)
        worker = workers.get(round(freq))
        if map_service is not None:
            dropped = ("nobody listens on this frequency" if worker is None
                       else "no audio" if len(pcm) <= 9600
                       else "too short"
                       if duration < MIN_TRANSMISSION_SECONDS else "")
            map_service.session_note(
                "heard", ts=time.time() - duration, who=who,
                freq=round(freq / 1e6, 3), seconds=round(duration, 1),
                dropped=dropped, **({"sound": recording["sound"]} if recording
                                    else {}))
        if worker is None:
            debug(f"SRS RX drop: {who} on {freq / 1_000_000:.3f} MHz; no controller worker; "
                  f"{duration:.2f}s, {len(pcm)} bytes")
            return
        if len(pcm) <= 9600:
            debug(f"SRS RX drop: {who} on {freq / 1_000_000:.3f} MHz; decoded audio too short; "
                  f"{duration:.2f}s, {len(pcm)} bytes")
            with lock:
                brain.mic_closed(who)
            return
        if duration < MIN_TRANSMISSION_SECONDS:
            debug(f"SRS RX drop: {who} on {freq / 1_000_000:.3f} MHz; duration below "
                  f"{MIN_TRANSMISSION_SECONDS:.1f}s; {duration:.2f}s, {len(pcm)} bytes")
            with lock:
                brain.mic_closed(who)
            return
        debug(f"SRS RX queued: {who} on {freq / 1_000_000:.3f} MHz; "
              f"{duration:.2f}s, {len(pcm)} bytes")
        worker.submit(who, apply_gain(pcm), duration, start_track, recording)

    # TopGun easter egg: the tower position (from the bridge, cached).
    _tower_pos: list = [None]

    def tower_position():
        """(lat, lon) of the tower for this airfield, or None."""
        if airfield.tower_pos:
            return airfield.tower_pos
        if _tower_pos[0] is None and state is not None:
            try:
                info = state.tower(airfield.name)
            except (OSError, RuntimeError):
                info = None
            if info:
                lat, lon = info["lat"], info["lon"]
                if airfield.ctr.distance_nm(lat, lon) <= 3.0:
                    _tower_pos[0] = (lat, lon)
        return _tower_pos[0]

    topgun_on = topgun.enabled()
    topgun_neg_clip = topgun.negative_clip()
    topgun_bust_clip = topgun.clip("topgun_bust")
    if topgun_on:
        log(f"TopGun easter egg ENABLED ("
            f"negative {'wav' if topgun_neg_clip else 'tts'}, "
            f"bust {'wav' if topgun_bust_clip else 'tts'}).")

    monitor = Monitor(
        brain=brain, lock=lock, state=state, airfield=airfield,
        tracker=tracker, log=log, speak=speak, speak_to_pilot=speak_to_pilot,
        freq_for=freq_for, working_controller=working_controller,
        play_wav=play_wav, trainer_info_to_player=trainer_info_to_player,
        # Late-bound: it is defined further down.
        radio_setup_lines=lambda: radio_setup_lines(),
        map_service=map_service, topgun_on=topgun_on,
        topgun_bust_clip=topgun_bust_clip, tower_position=tower_position,
        recorder=recorder)

    def monitor_ctr() -> None:
        """Run the radar monitor (see monitor.py) for as long as the bot runs."""
        while True:
            time.sleep(TICK_S)
            try:
                monitor.tick()
            except Exception as error:  # noqa: BLE001 - keep radar running
                problem(f"radar monitor error: {type(error).__name__}: {error}"
                        f"\n{traceback.format_exc()}")

    def refresh_weather() -> "AtisReport | None":
        """Fetch live weather, update the active runway, return the ATIS report."""
        try:
            weather = state.weather()
        except (OSError, RuntimeError) as error:
            log(f"weather unavailable: {error}")
            return None
        report = build_atis(airfield, weather)
        # Not under aircraft that are using the old one.
        report.active_runway = brain.change_runway(report.active_runway)
        # Keep the airfield's active runway in sync too: the go-around, final
        # and runway-occupancy checks all read it, so they must follow the wind
        # (07 vs 25) just like the clearances do.
        airfield.set_active_runway(report.active_runway)
        brain.set_wind(report.wind_dir, report.wind_speed)
        brain.set_qnh(report.qnh_inhg)
        brain.set_weather(report.weather_summary())
        brain.set_mission_time(weather.get("mission_time_s"))
        return report

    def refresh_bullseye() -> None:
        """Track the active mission's Bullseye, including mission reloads."""
        if state is None:
            return
        try:
            bullseye = state.bullseye()
        except (OSError, RuntimeError):
            # The bridge may be temporarily unavailable while DCS loads a
            # mission. Keep the last known value and retry on the next poll.
            return
        position = ((float(bullseye["lat"]), float(bullseye["lon"]))
                    if bullseye else None)
        with lock:
            current = brain.bullseye
            if current == position:
                return
            if position is None:
                brain.clear_bullseye()
            else:
                brain.set_bullseye(*position)
        if position is None:
            log("Bullseye (blue): not set in mission")
        else:
            log(f"Bullseye (blue): {position[0]:.4f}, {position[1]:.4f}")

    def terrain_loop() -> None:
        """Check the stored terrain against the game's own ground, once."""
        field = airfield.ctr
        while True:
            try:
                raised = brain.terrain.read_from_dcs(
                    state, field.center_lat, field.center_lon)
            except OSError:
                time.sleep(60.0)  # DCS is not up yet
                continue
            except RuntimeError as err:
                if "UNKNOWN_OP" in str(err) or "INVALID" in str(err):
                    log("Terrain: this DCS bridge cannot give ground heights; "
                        "using the stored ones")
                    return
                time.sleep(60.0)  # no mission running yet
                continue
            log(f"Terrain: read from DCS, {raised} cells higher than stored")
            return

    def bullseye_loop() -> None:
        """Retry during startup and notice a Bullseye change after mission load."""
        while True:
            time.sleep(10.0)
            refresh_bullseye()

    def atis_loop() -> None:
        """Broadcast ATIS, then leave a fixed silent gap before repeating.

        The broadcast repeats every interval, so it is only *logged* on the
        first broadcast and whenever the information letter changes — otherwise
        the log/chatter would be flooded with identical ATIS lines.
        """
        last_broadcast = None
        audio_cache: dict[str, bytes] = {}
        while True:
            report = refresh_weather()
            if report is not None:
                broadcast = report.broadcast()
                changed = broadcast != last_broadcast
                if changed:
                    log(f"ATIS {report.information}: runway {report.active_runway}, "
                        f"QNH {report.qnh_inhg:.2f}")
                    last_broadcast = broadcast
                if broadcast not in audio_cache:
                    # Keep only the current report's audio; changing weather
                    # replaces the cache instead of growing it indefinitely.
                    audio_cache.clear()
                duration = speak(broadcast, atis_hz, atis_voice,
                                 agency="atis", log_chatter=changed,
                                 audio_cache=audio_cache)
                if args.atis_interval <= 0:
                    return
                # TX is queued asynchronously. Include the audio duration in
                # the wait so --atis-interval is a true gap after it finishes.
                time.sleep(args.atis_interval + (duration or 0.0))
            else:
                time.sleep(args.atis_interval)

    def weather_loop() -> None:
        """Keep the active runway in sync with the wind (no ATIS broadcast)."""
        while True:
            refresh_weather()
            # Keep weather polling at its existing one-minute cadence; the
            # ATIS interval now controls only the quiet gap between broadcasts.
            time.sleep(max(args.atis_interval, 60.0))

    # One SRS client per agency, each joined to every ATC frequency but
    # *transmitting* on its own. Because each client has its own TX queue and
    # pacing thread, a long ATIS (or a slow Control reply) can never block a
    # Tower/Ground reply: they are fully independent radio positions.
    #
    # RX fan-in: only ONE client carries the `on_transmission_end` callback (the
    # Tower client), so a transmission heard by several clients is delivered to
    # the workers exactly once. `on_end` routes it to the right agency by the
    # frequency it arrived on, so a single RX client still serves all radios.
    freqs = [freq_hz]
    if ground_hz:
        freqs.append(ground_hz)
    if control_hz:
        freqs.append(control_hz)
    if stingray_hz:
        freqs.append(stingray_hz)
    if atis_hz:
        freqs.append(atis_hz)
    clients: dict[Controller, SrsClient] = {}
    for controller, _hz in [(Controller.TOWER, freq_hz),
                            (Controller.GROUND, ground_hz),
                            (Controller.CONTROL, control_hz),
                            (Controller.STINGRAY, stingray_hz)]:
        if _hz is None and controller is not Controller.TOWER:
            continue
        clients[controller] = SrsClient(
            args.host, args.port, f"{name} {controller.value}", freqs,
            eam_password=args.eam, coalition=2)
    # ATIS needs its own client only so its (long) broadcast never blocks a
    # reply; it is re-listenable and lower priority than live traffic.
    atis_client = None
    if atis_hz:
        atis_client = SrsClient(args.host, args.port, f"{name} atis",
                                [freq_hz] + ([atis_hz] if atis_hz else []),
                                eam_password=args.eam, coalition=2)
    all_clients = list(clients.values()) + ([atis_client] if atis_client else [])
    tx_waits: dict[str, float] = {}  # agency -> how long its call was held
    for controller, tx_client in clients.items():
        def log_tx_event(event: str, frequency: float, label: str,
                         elapsed: float, agency=controller.value) -> None:
            event_at = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            log(f"SRS TX {event} at={event_at} [{agency}@{frequency / 1e6:.3f}] "
                f"{label!r}" +
                (f" queue_wait={elapsed:.2f}s" if event == "start" else
                 f" duration={elapsed:.2f}s" if event == "end" else ""))
            if map_service is not None:
                if event == "start":
                    tx_waits[agency] = elapsed
                elif event == "end":
                    map_service.session_note(
                        "sent", ts=time.time() - elapsed, by_bot=True,
                        agency=agency, freq=round(frequency / 1e6, 3),
                        text=label, waited=round(tx_waits.pop(agency, 0.0), 1),
                        seconds=round(elapsed, 1))
        tx_client.on_tx_event = log_tx_event
    if atis_client is not None:
        def log_atis_tx_event(event: str, frequency: float, label: str,
                              elapsed: float) -> None:
            event_at = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            log(f"SRS TX {event} at={event_at} [atis@{frequency / 1e6:.3f}] "
                f"{label!r}" +
                (f" queue_wait={elapsed:.2f}s" if event == "start" else
                 f" duration={elapsed:.2f}s" if event == "end" else ""))
        atis_client.on_tx_event = log_atis_tx_event
    # Each client must ignore the audio of every OTHER bot client, or it hears
    # the bot's own radio (e.g. the "ATC online" / ATIS broadcasts) and answers
    # it — a runaway echo loop. Only a real pilot's voice should reach the brain.
    own_guids = {c.guid for c in all_clients}
    for c in all_clients:
        c.ignore_guids = set(own_guids)  # ignore every bot client, incl. self
    # Single RX entry point: the Tower client delivers every transmission.
    clients[Controller.TOWER].on_transmission_end = on_end
    clients[Controller.TOWER].on_transmission_packets = on_packets
    clients[Controller.TOWER].on_transmission_start = on_start
    client = clients[Controller.TOWER]  # SRS roster (positions) is shared
    if map_service is not None:
        map_service.srs_clients = client.tuned
        map_service.srs_seats = client.seats
        map_service.srs_transponders = client.transponders
        if state is not None:
            state.names = SquawkNames()
            state.names.squawk_of = map_service.squawk_of
    for c in all_clients:
        c.start()
    for worker in workers.values():
        worker.start()
    if state is not None:
        initial = refresh_weather()
        if initial is not None:
            log(f"Active runway {initial.active_runway} (wind "
                f"{initial.wind_dir:03.0f}/{initial.wind_speed:.0f} m/s)")
        # Fetch the active mission's coalition bullseye (blue). A background
        # poll below retries if DCS has not finished loading and tracks changes
        # when DCS loads another mission without restarting this bot.
        try:
            bullseye = state.bullseye()
        except (OSError, RuntimeError) as error:
            bullseye = None
            log(f"bullseye unavailable: {error}")
        if bullseye:
            brain.set_bullseye(bullseye["lat"], bullseye["lon"])
            log(f"Bullseye (blue): {bullseye['lat']:.4f}, {bullseye['lon']:.4f}")
        else:
            log("Bullseye (blue): not set in mission — bullseye calls are "
                "acknowledged without a position check")
        threading.Thread(target=bullseye_loop, daemon=True).start()
        threading.Thread(target=terrain_loop, daemon=True).start()
        if atis_hz and args.atis_interval > 0:
            threading.Thread(target=atis_loop, daemon=True).start()
        elif args.atis_interval > 0:
            threading.Thread(target=weather_loop, daemon=True).start()
    # This loop also services readback reminders when the optional DCS state
    # bridge is disabled; its position-monitoring section simply stays idle.
    threading.Thread(target=monitor_ctr, daemon=True).start()
    log(f"ATC bot listening on {freq_mhz:.3f} MHz AM @ {args.host}:{args.port} "
        f"(log: {log_path.resolve()})")

    # Radio setup summary, so a pilot can tune in without reading the docs.
    # Channel numbers come from airspace.json `channels` (per airfield).
    channels = airfield.channels or {}

    def radio_setup_lines() -> list[str]:
        """The radio-setup summary (also sent to pilots who join)."""
        version = os.environ.get("ATC_VERSION") or "dev"
        lines = [f"DCS-ATC {version} | {airfield.name}"]
        # Order by channel number (Ground 6, Tower 7, Control 8), not by
        # frequency, so the list reads in the order a pilot tunes them.
        def channel_of(controller) -> int:
            ch = channels.get(controller.value, "")
            return int(ch) if str(ch).isdigit() else 99

        for hz, controller in sorted(controller_by_freq.items(),
                                     key=lambda item: channel_of(item[1])):
            ch = channels.get(controller.value, "")
            label = controller.value.upper().ljust(8)
            channel_text = f"(Ch {ch})" if ch else ""
            lines.append(f"{label} {channel_text}: {hz / 1e6:.3f} MHz AM")
        if atis_hz:
            ch = channels.get("atis", "")
            label = "ATIS".ljust(8)
            channel_text = f"(Ch {ch})" if ch else ""
            lines.append(f"{label} {channel_text}: {atis_mhz:.3f} MHz AM  "
                         f"(every {args.atis_interval:.0f}s)")
        lines.append('  Say "Trainer, <callsign>, help" on any frequency for a hint.')
        return lines

    for line in radio_setup_lines():
        log(line)

    # One-time "ATC online" announcement on each controller frequency, so a
    # pilot tuning in knows the position is manned. (A trainer convention, not
    # real phraseology — real controllers never broadcast their arrival.)
    if not args.no_announce:
        def announce() -> None:
            time.sleep(2.0)  # let SRS settle before transmitting
            for hz, controller in sorted(controller_by_freq.items()):
                text = brain.phraseology.render(
                    "atc_online", agency=brain._agency(controller))
                speak(text, hz, voice_for[controller], controller)
        threading.Thread(target=announce, daemon=True).start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for c in all_clients:
            c.stop()
        print("[*] stopped")


if __name__ == "__main__":
    main()
