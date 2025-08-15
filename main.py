import threading
import argparse
import platform
import tkinter as tk
import os
import json
from AudioTranscriber import AudioTranscriber
import customtkinter as ctk
import AudioRecorder 
import queue
import time
import sys
import TranscriberModels
import subprocess
from functools import partial
import atexit

# Optional, only present on macOS after new capture module is added
try:
    from AudioCapture import (
        AudioCapture,
        AudioCaptureConfig,
        CaptureMode,
        get_devices,
    )
except ImportError:
    AudioCapture = None  # type: ignore
    get_devices = lambda: {"mic": [], "system": []}  # type: ignore

# --------------------------------------------------------------------------- #
# Config persistence
# --------------------------------------------------------------------------- #

def _config_path():
    """Return path to config file, creating directory if needed."""
    config_dir = os.path.expanduser("~/.ecoute")
    if not os.path.exists(config_dir):
        os.makedirs(config_dir)
    return os.path.join(config_dir, "config.json")

def load_config():
    """Load config from disk or return defaults."""
    try:
        with open(_config_path(), "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {
            "mic_device_name": None,
            "system_device_name": None,
            "capture": "both",
            "engine": "api",
            "vad": "on",
            "always_on_top": False,
        }

def save_config(config):
    """Save config to disk."""
    with open(_config_path(), "w") as f:
        json.dump(config, f)

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def write_in_textbox(textbox, text):
    textbox.delete("0.0", "end")
    textbox.insert("0.0", text)

def update_transcript_UI(transcriber, textbox, status_pill, copy_btn):
    transcript_string = transcriber.get_transcript()
    write_in_textbox(textbox, transcript_string)

    # Update status pill colour
    if transcript_string.strip():
        status_pill.configure(text="🟢 listening", fg_color="#15803d")
        copy_btn.configure(state="normal")
    else:
        status_pill.configure(text="⚪ idle", fg_color="#525252")
        copy_btn.configure(state="disabled")

    textbox.after(300, update_transcript_UI, transcriber, textbox, status_pill, copy_btn)

def clear_context(transcriber, speaker_queue, mic_queue):
    transcriber.clear_transcript_data()

    with speaker_queue.mutex:
        speaker_queue.queue.clear()
    with mic_queue.mutex:
        mic_queue.queue.clear()

def create_ui_components(root, transcriber, speaker_queue, mic_queue, config, mac_capture=None):
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("dark-blue")
    root.title("Ecoute")
    root.geometry("1000x600")

    root.grid_columnconfigure(0, weight=1)
    root.grid_rowconfigure(0, weight=1)
    
    main_frame = ctk.CTkFrame(root)
    main_frame.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)
    
    main_frame.grid_columnconfigure(0, weight=1)
    main_frame.grid_rowconfigure(0, weight=1)
    main_frame.grid_rowconfigure(1, weight=0)

    transcript_textbox = ctk.CTkTextbox(
        main_frame, 
        font=("Arial", 20), 
        text_color='#FFFCF2', 
        wrap="word"
    )
    transcript_textbox.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)

    clear_button = ctk.CTkButton(
        main_frame, 
        text="Clear Transcript", 
        command=lambda: clear_context(transcriber, speaker_queue, mic_queue)
    )
    clear_button.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 10))

    # Status row
    status_frame = ctk.CTkFrame(main_frame, fg_color="transparent")
    status_frame.grid(row=2, column=0, sticky="ew", padx=10)
    status_frame.grid_columnconfigure(3, weight=1)

    status_pill = ctk.CTkLabel(
        status_frame,
        text="⚪ idle",
        width=80,
        corner_radius=12,
        fg_color="#525252",
        text_color="white",
        font=("Arial", 14),
        anchor="center",
    )
    status_pill.grid(row=0, column=0, padx=(0, 10))

    # Copy-last-segment button
    copy_btn = ctk.CTkButton(
        status_frame,
        text="Copy last segment",
        state="disabled",
    )
    copy_btn.grid(row=0, column=1, padx=(0, 10))

    # Always-on-top toggle
    top_var = tk.BooleanVar(value=config.get("always_on_top", False))
    def toggle_top():
        root.attributes("-topmost", top_var.get())
        config["always_on_top"] = top_var.get()
        save_config(config)
    atop_chk = ctk.CTkCheckBox(
        status_frame,
        text="Always on top",
        variable=top_var,
        command=toggle_top,
    )
    atop_chk.grid(row=0, column=2)
    
    # Apply always-on-top setting
    if top_var.get():
        root.attributes("-topmost", True)

    # Device selection row (macOS only)
    device_frame = None
    if platform.system() == "Darwin" and AudioCapture and mac_capture:
        device_frame = ctk.CTkFrame(main_frame, fg_color="transparent")
        device_frame.grid(row=4, column=0, sticky="ew", padx=10, pady=(10, 0))
        device_frame.grid_columnconfigure(1, weight=1)
        device_frame.grid_columnconfigure(3, weight=1)
        
        # Get available devices
        devices = get_devices()
        mic_devices = devices.get("mic", [])
        system_devices = devices.get("system", [])
        
        # Function to restart capture with new device selections
        def restart_capture(new_mic=None, new_system=None):
            nonlocal mac_capture, speaker_queue, mic_queue
            
            # Update config with new selections
            if new_mic is not None:
                config["mic_device_name"] = new_mic
            if new_system is not None:
                config["system_device_name"] = new_system
            save_config(config)
            
            # Stop current capture
            if mac_capture and mac_capture.is_running():
                mac_capture.stop()
            
            # Create new capture with updated config
            cap_cfg = AudioCaptureConfig(
                capture_mode=CaptureMode(config["capture"]),
                mic_device_name=config["mic_device_name"],
                system_device_name=config["system_device_name"],
                vad_enabled=config["vad"] == "on",
            )
            mac_capture = AudioCapture.create(cap_cfg)
            
            # Re-wire error handler
            mac_capture.on_error = _on_error
            
            # Start new capture
            mac_capture.start()
            
            # Update queue references
            speaker_queue = mac_capture.system_queue
            mic_queue = mac_capture.mic_queue
            
            # Update transcriber queues
            transcriber.transcribe_audio_queue(speaker_queue, mic_queue)
        
        # Mic device selector
        mic_label = ctk.CTkLabel(device_frame, text="Microphone:")
        mic_label.grid(row=0, column=0, padx=(0, 5), pady=5, sticky="w")
        
        mic_var = tk.StringVar(value=config.get("mic_device_name", ""))
        mic_menu = ctk.CTkOptionMenu(
            device_frame,
            values=mic_devices,
            variable=mic_var,
            dynamic_resizing=False,
            command=lambda v: restart_capture(new_mic=v),
        )
        mic_menu.grid(row=0, column=1, padx=5, pady=5, sticky="ew")
        
        # System device selector
        system_label = ctk.CTkLabel(device_frame, text="System Audio:")
        system_label.grid(row=0, column=2, padx=(10, 5), pady=5, sticky="w")
        
        system_var = tk.StringVar(value=config.get("system_device_name", ""))
        system_menu = ctk.CTkOptionMenu(
            device_frame,
            values=system_devices,
            variable=system_var,
            dynamic_resizing=False,
            command=lambda v: restart_capture(new_system=v),
        )
        system_menu.grid(row=0, column=3, padx=5, pady=5, sticky="ew")
        
        # Set initial values if available
        if config.get("mic_device_name") and config["mic_device_name"] in mic_devices:
            mic_var.set(config["mic_device_name"])
        elif mic_devices:
            mic_var.set(mic_devices[0])
            config["mic_device_name"] = mic_devices[0]
            save_config(config)
            
        if config.get("system_device_name") and config["system_device_name"] in system_devices:
            system_var.set(config["system_device_name"])
        elif system_devices:
            system_var.set(system_devices[0])
            config["system_device_name"] = system_devices[0]
            save_config(config)

    # Error banner (hidden by default)
    err_lbl = ctk.CTkLabel(
        main_frame,
        text="",
        fg_color="#b91c1c",
        text_color="white",
        font=("Arial", 14),
        corner_radius=8,
    )
    err_lbl.grid(row=5, column=0, sticky="ew", padx=10, pady=(10, 0))
    err_lbl.grid_remove()

    # Function to show error in UI
    def _on_error(msg: str):
        err_lbl.configure(text=msg)
        err_lbl.grid()
    
    # If mac_capture exists, wire the error handler
    if mac_capture:
        mac_capture.on_error = _on_error

    return transcript_textbox, status_pill, copy_btn, err_lbl

def copy_last_segment_to_clipboard(transcriber: AudioTranscriber, root: ctk.CTk):
    txt = transcriber.get_transcript().split("\n\n")[0]  # first (latest) segment
    if txt:
        root.clipboard_clear()
        root.clipboard_append(txt.strip())
        root.update()

# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ecoute – live transcription")
    parser.add_argument(
        "--capture",
        choices=["system", "mic", "both"],
        default="both",
        help="What to capture (default both).",
    )
    parser.add_argument(
        "--engine",
        choices=["api", "local"],
        default="api",
        help="Transcription engine (default api).",
    )
    parser.add_argument(
        "--vad",
        choices=["on", "off"],
        default="on",
        help="Voice activity detection (default on).",
    )
    # Keep legacy --api flag for compatibility
    parser.add_argument(
        "--api",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser.parse_args()

def main():
    # Load saved config
    config = load_config()
    
    # Parse command line args
    args = parse_args()
    
    # Merge CLI args into config (CLI takes precedence)
    config["capture"] = args.capture
    config["engine"] = "api" if args.api else args.engine
    config["vad"] = args.vad
    
    # Register exit handler to save config
    def save_on_exit():
        save_config(config)
    atexit.register(save_on_exit)

    try:
        subprocess.run(["ffmpeg", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        print("ERROR: The ffmpeg library is not installed. Please install ffmpeg and try again.")
        return

    root = ctk.CTk()
    speaker_queue: queue.Queue = queue.Queue()
    mic_queue: queue.Queue = queue.Queue()

    # --------------------------------------------------------------------- #
    # Capture layer selection
    # --------------------------------------------------------------------- #
    use_vad = config["vad"] == "on"
    capture_mode = config["capture"]
    mac_capture = None

    if platform.system() == "Darwin" and AudioCapture:
        cap_cfg = AudioCaptureConfig(
            capture_mode=CaptureMode(capture_mode),
            mic_device_name=config.get("mic_device_name"),
            system_device_name=config.get("system_device_name"),
            vad_enabled=use_vad,
        )
        mac_capture = AudioCapture.create(cap_cfg)
        mac_capture.start()
        
        # Alias internal queues to existing variables so rest of code unchanged
        speaker_queue = mac_capture.system_queue
        mic_queue = mac_capture.mic_queue

        # Fake sources object with needed attrs for AudioTranscriber
        class _DummySrc:
            SAMPLE_RATE = 16000
            SAMPLE_WIDTH = 2
            channels = 1
        dummy_src = _DummySrc()
        user_src = dummy_src
        speaker_src = dummy_src
    else:
        # Fallback: original Windows / other OS path with AudioRecorder
        user_audio_recorder = None
        speaker_audio_recorder = None

        if capture_mode in ("mic", "both"):
            user_audio_recorder = AudioRecorder.DefaultMicRecorder()
            user_audio_recorder.record_into_queue(mic_queue)

        if capture_mode in ("system", "both"):
            speaker_audio_recorder = AudioRecorder.DefaultSpeakerRecorder()
            speaker_audio_recorder.record_into_queue(speaker_queue)

        # Make dummy src if one of them disabled
        class _DummySrc:
            SAMPLE_RATE = 16000
            SAMPLE_WIDTH = 2
            channels = 1
        dummy_src = _DummySrc()
        user_src = user_audio_recorder.source if user_audio_recorder else dummy_src
        speaker_src = speaker_audio_recorder.source if speaker_audio_recorder else dummy_src

    # --------------------------------------------------------------------- #
    # Model
    # --------------------------------------------------------------------- #
    engine = config["engine"]
    model = TranscriberModels.get_model(engine)

    transcriber = AudioTranscriber(user_src, speaker_src, model)
    transcribe = threading.Thread(target=transcriber.transcribe_audio_queue, args=(speaker_queue, mic_queue))
    transcribe.daemon = True
    transcribe.start()

    (
        transcript_textbox,
        status_pill,
        copy_btn,
        err_lbl,
    ) = create_ui_components(root, transcriber, speaker_queue, mic_queue, config, mac_capture)

    # Wire copy button
    copy_btn.configure(
        command=partial(copy_last_segment_to_clipboard, transcriber, root)
    )

    print("READY")

    update_transcript_UI(transcriber, transcript_textbox, status_pill, copy_btn)

    root.mainloop()

if __name__ == "__main__":
    main()
