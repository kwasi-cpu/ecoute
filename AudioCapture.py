import os
import platform
import queue
import threading
import time
import enum
import json
import audioop
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple, Callable, Any

class CaptureMode(enum.Enum):
    MIC = "mic"
    SYSTEM = "system"
    BOTH = "both"

class AudioCaptureConfig:
    def __init__(
        self,
        capture_mode: CaptureMode = CaptureMode.BOTH,
        mic_device_name: Optional[str] = None,
        system_device_name: Optional[str] = None,
        vad_enabled: bool = True,
        sample_rate: int = 16000,
        sample_width: int = 2,
        channels: int = 1
    ):
        self.capture_mode = capture_mode
        self.mic_device_name = mic_device_name
        self.system_device_name = system_device_name
        self.vad_enabled = vad_enabled
        self.sample_rate = sample_rate
        self.sample_width = sample_width
        self.channels = channels

def resample_and_mono(data_bytes: bytes, src_rate: int, src_channels: int, sample_width: int) -> bytes:
    """Convert audio data to 16kHz mono PCM."""
    # If multi-channel, convert to mono first
    if src_channels > 1:
        data_bytes = audioop.tomono(data_bytes, sample_width, 1.0, 1.0)
    
    # Resample to 16kHz if needed
    if src_rate != 16000:
        data_bytes, _ = audioop.ratecv(
            data_bytes, sample_width, 1, src_rate, 16000, None
        )
    
    return data_bytes

def get_devices() -> Dict[str, List[str]]:
    """Get available audio devices for mic and system capture."""
    try:
        import sounddevice as sd
        devices = sd.query_devices()
        
        mic_devices = [d['name'] for d in devices if d['max_input_channels'] > 0]
        
        # For system devices, look for BlackHole on older macOS
        system_devices = [d['name'] for d in devices if 'BlackHole' in d['name']]
        
        # On newer macOS, we'll use ScreenCaptureKit so just list output devices as a fallback
        if not system_devices:
            system_devices = [d['name'] for d in devices if d['max_output_channels'] > 0]
        
        return {
            'mic': mic_devices,
            'system': system_devices
        }
    except Exception as e:
        print(f"Error listing devices: {e}")
        return {'mic': [], 'system': []}

class AudioCapture:
    """Base class for audio capture implementations."""
    
    def __init__(self, config: AudioCaptureConfig):
        self.config = config
        self.mic_queue = queue.Queue()
        self.system_queue = queue.Queue()
        self._running = False
        self.on_error: Optional[Callable[[str], None]] = None
        
    def start(self):
        """Start audio capture based on configuration."""
        raise NotImplementedError("Subclasses must implement start()")
    
    def stop(self):
        """Stop audio capture and clean up resources."""
        raise NotImplementedError("Subclasses must implement stop()")
    
    def is_running(self) -> bool:
        """Return whether capture is currently running."""
        return self._running
    
    def status(self) -> str:
        """Return current status as a string."""
        if self._running:
            return f"Capturing audio ({self.config.capture_mode.value})"
        else:
            return "Stopped"
    
    @staticmethod
    def create(config: AudioCaptureConfig) -> 'AudioCapture':
        """Factory method to create the appropriate AudioCapture implementation."""
        # Check if we're on macOS
        if platform.system() != "Darwin":
            raise NotImplementedError("This implementation only supports macOS")
        
        # Get macOS version
        mac_version = platform.mac_ver()[0]
        major_version = int(mac_version.split('.')[0])
        minor_version = int(mac_version.split('.')[1]) if len(mac_version.split('.')) > 1 else 0
        
        # macOS 12+ can use ScreenCaptureKit
        if major_version >= 12:
            return ScreenCaptureKitCapture(config)
        else:
            return BlackHoleCapture(config)

class ScreenCaptureKitCapture(AudioCapture):
    """Audio capture implementation using ScreenCaptureKit (macOS 12+)."""
    
    def __init__(self, config: AudioCaptureConfig):
        super().__init__(config)
        self._sc_stream = None
        self._av_engine = None
        self._mic_thread = None
        self._system_thread = None
        self._stop_event = threading.Event()
        self._vad = None
        self._vad_ring_buffer = []
        self._in_speech = False
        
        # Initialize VAD if enabled
        if config.vad_enabled:
            self._init_vad()
    
    def _init_vad(self):
        """Initialize WebRTC VAD."""
        try:
            import webrtcvad
            self._vad = webrtcvad.Vad(2)  # Aggressiveness level 2
            print("VAD initialized")
        except ImportError:
            print("webrtcvad not available, VAD disabled")
            self._vad = None
    
    def _should_keep_audio(self, audio_data: bytes) -> bool:
        """Determine if audio contains speech using VAD."""
        if not self._vad or not audio_data or len(audio_data) < 640:
            return True
            
        # WebRTC VAD requires 10, 20, or 30ms frames at 16kHz
        # 16kHz, 16-bit, mono = 32 bytes per ms
        # So 20ms = 640 bytes
        is_speech = False
        
        # Process in 20ms chunks
        for i in range(0, len(audio_data) - 639, 640):
            frame = audio_data[i:i+640]
            try:
                if self._vad.is_speech(frame, 16000):
                    is_speech = True
                    break
            except:
                pass
        
        # Simple state machine to avoid choppy audio
        # Keep some frames before and after speech
        if is_speech:
            self._in_speech = True
            # Reset counter when speech detected
            self._vad_ring_buffer = [True] * 10  # Keep ~200ms after speech
        elif self._in_speech:
            # Count down non-speech frames
            if self._vad_ring_buffer:
                self._vad_ring_buffer.pop(0)
            if not self._vad_ring_buffer:
                self._in_speech = False
        
        return self._in_speech
    
    def start(self):
        """Start capture using ScreenCaptureKit and AVAudioEngine."""
        if self._running:
            return
            
        self._stop_event.clear()
        self._running = True
        
        # Start threads based on capture mode
        if self.config.capture_mode in [CaptureMode.MIC, CaptureMode.BOTH]:
            self._mic_thread = threading.Thread(target=self._capture_mic)
            self._mic_thread.daemon = True
            self._mic_thread.start()
            
        if self.config.capture_mode in [CaptureMode.SYSTEM, CaptureMode.BOTH]:
            self._system_thread = threading.Thread(target=self._capture_system)
            self._system_thread.daemon = True
            self._system_thread.start()
    
    def _capture_mic(self):
        """Capture microphone audio using AVAudioEngine."""
        try:
            # Import PyObjC frameworks inside the thread to avoid loading them unnecessarily
            from AVFoundation import (
                AVAudioEngine, AVAudioFormat, AVAudioNodeBus,
                AVAudioFrameCount, AVAudioPCMBuffer
            )
            import Foundation
            import objc
            
            # Create audio engine
            engine = AVAudioEngine.alloc().init()
            input_node = engine.inputNode()
            
            # Set up format (16kHz mono PCM)
            output_format = AVAudioFormat.alloc().initWithCommonFormat_sampleRate_channels_interleaved_(
                Foundation.kAudioFormatLinearPCM,
                16000.0,
                1,
                True
            )
            
            # Buffer size (20ms at 16kHz = 320 samples)
            buffer_size = 320
            
            # Set up tap to get audio data
            def tap_callback(buffer, when):
                if self._stop_event.is_set():
                    return
                
                # Get PCM data
                frames = buffer.frameLength()
                channels = buffer.format().channelCount()
                
                # Convert to bytes
                byte_data = bytes(buffer.int16ChannelData()[0][:frames*channels*2])
                
                # Apply VAD if enabled
                if self.config.vad_enabled and not self._should_keep_audio(byte_data):
                    return
                
                # Add to queue
                self.mic_queue.put((byte_data, datetime.utcnow()))
            
            # Install tap
            input_node.installTapOnBus_bufferSize_format_block_(
                AVAudioNodeBus(0),
                AVAudioFrameCount(buffer_size),
                output_format,
                tap_callback
            )
            
            # Start engine
            engine.prepare()
            engine.startAndReturnError_(None)
            
            # Store engine for cleanup
            self._av_engine = engine
            
            # Keep thread alive until stopped
            while not self._stop_event.is_set():
                time.sleep(0.1)
                
        except Exception as e:
            error_msg = f"Microphone capture error: {str(e)}"
            print(error_msg)
            if self.on_error:
                self.on_error(error_msg)
            self._running = False
    
    def _capture_system(self):
        """Capture system audio using ScreenCaptureKit."""
        try:
            # Import PyObjC frameworks inside the thread
            import objc
            from ScreenCaptureKit import (
                SCShareableContent, SCContentFilter, SCStreamConfiguration,
                SCStream, SCStreamOutputType
            )
            from CoreMedia import (
                kCMSampleBufferError_None, CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer,
                CMSampleBufferGetFormatDescription, CMFormatDescriptionGetMediaType,
                kCMMediaType_Audio
            )
            from CoreAudio import (
                AudioBufferList, kAudioFormatLinearPCM
            )
            import Foundation
            
            # Create delegate class for SCStream
            SCStreamDelegate = objc.protocolNamed("SCStreamDelegate")
            
            class SCStreamHandler(Foundation.NSObject):
                __pyobjc_protocols__ = [SCStreamDelegate]
                
                def initWithCallback_(self, callback):
                    self = objc.super(SCStreamHandler, self).init()
                    if self is None:
                        return None
                    self.callback = callback
                    return self
                
                def stream_didOutputSampleBuffer_ofType_(self, stream, sample_buffer, output_type):
                    if output_type == SCStreamOutputType.Audio:
                        self.callback(sample_buffer)
            
            # Get available content
            shareable_content = SCShareableContent.getShareableContentWithCompletionHandler_(
                lambda content, error: None
            )
            
            # Wait for content to be available
            for _ in range(50):  # 5 second timeout
                if hasattr(shareable_content, 'displays'):
                    break
                time.sleep(0.1)
            
            # Get main display
            display = shareable_content.displays[0]
            
            # Create content filter for display
            content_filter = SCContentFilter.alloc().initWithDisplay_excludingWindows_(
                display, []
            )
            
            # Create stream configuration
            config = SCStreamConfiguration.alloc().init()
            config.setCapturesAudio_(True)
            config.setExcludesCurrentProcessAudio_(False)  # Include our own audio
            
            # Create stream
            stream = SCStream.alloc().initWithFilter_configuration_delegate_(
                content_filter, config, None
            )
            
            # Process audio samples
            def handle_sample_buffer(sample_buffer):
                if self._stop_event.is_set():
                    return
                
                # Check if this is an audio buffer
                format_desc = CMSampleBufferGetFormatDescription(sample_buffer)
                if format_desc and CMFormatDescriptionGetMediaType(format_desc) == kCMMediaType_Audio:
                    # Get audio buffer list
                    audio_buffer_list = AudioBufferList()
                    block_buffer = None
                    
                    status = CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
                        sample_buffer,
                        None,
                        audio_buffer_list,
                        AudioBufferList.__sizeof__(),
                        None,
                        None,
                        0,
                        block_buffer
                    )
                    
                    if status == kCMSampleBufferError_None and audio_buffer_list:
                        # Convert to bytes
                        buffer = audio_buffer_list.mBuffers[0]
                        byte_data = bytes(buffer.mData[:buffer.mDataByteSize])
                        
                        # Resample to 16kHz mono if needed
                        sample_rate = 48000  # Default assumption
                        channels = 2  # Default assumption
                        byte_data = resample_and_mono(byte_data, sample_rate, channels, 2)
                        
                        # Apply VAD if enabled
                        if self.config.vad_enabled and not self._should_keep_audio(byte_data):
                            return
                        
                        # Add to queue
                        self.system_queue.put((byte_data, datetime.utcnow()))
            
            # Create handler
            handler = SCStreamHandler.alloc().initWithCallback_(handle_sample_buffer)
            stream.setDelegate_(handler)
            
            # Add audio output
            stream.addStreamOutput_type_sampleHandlerQueue_error_(
                handler,
                SCStreamOutputType.Audio,
                Foundation.NSOperationQueue.mainQueue(),
                None
            )
            
            # Start stream
            stream.startCaptureWithCompletionHandler_(
                lambda error: print(f"Stream start error: {error}" if error else "Stream started")
            )
            
            # Store stream for cleanup
            self._sc_stream = stream
            
            # Keep thread alive until stopped
            while not self._stop_event.is_set():
                time.sleep(0.1)
                
        except Exception as e:
            error_msg = f"System audio capture error: {str(e)}"
            print(error_msg)
            if self.on_error:
                self.on_error(error_msg)
            self._running = False
    
    def stop(self):
        """Stop capture and clean up resources."""
        if not self._running:
            return
            
        self._stop_event.set()
        self._running = False
        
        # Stop AVAudioEngine for mic
        if self._av_engine:
            self._av_engine.stop()
            self._av_engine = None
        
        # Stop SCStream for system audio
        if self._sc_stream:
            self._sc_stream.stopCaptureWithCompletionHandler_(
                lambda error: print(f"Stream stop error: {error}" if error else "Stream stopped")
            )
            self._sc_stream = None
        
        # Wait for threads to finish
        if self._mic_thread and self._mic_thread.is_alive():
            self._mic_thread.join(timeout=1.0)
        
        if self._system_thread and self._system_thread.is_alive():
            self._system_thread.join(timeout=1.0)

class BlackHoleCapture(AudioCapture):
    """Audio capture implementation using BlackHole virtual device (macOS < 12)."""
    
    def __init__(self, config: AudioCaptureConfig):
        super().__init__(config)
        self._mic_stream = None
        self._system_stream = None
        self._stop_event = threading.Event()
        self._vad = None
        self._vad_ring_buffer = []
        self._in_speech = False
        
        # Initialize VAD if enabled
        if config.vad_enabled:
            self._init_vad()
    
    def _init_vad(self):
        """Initialize WebRTC VAD."""
        try:
            import webrtcvad
            self._vad = webrtcvad.Vad(2)  # Aggressiveness level 2
            print("VAD initialized")
        except ImportError:
            print("webrtcvad not available, VAD disabled")
            self._vad = None
    
    def _should_keep_audio(self, audio_data: bytes) -> bool:
        """Determine if audio contains speech using VAD."""
        if not self._vad or not audio_data or len(audio_data) < 640:
            return True
            
        # WebRTC VAD requires 10, 20, or 30ms frames at 16kHz
        # 16kHz, 16-bit, mono = 32 bytes per ms
        # So 20ms = 640 bytes
        is_speech = False
        
        # Process in 20ms chunks
        for i in range(0, len(audio_data) - 639, 640):
            frame = audio_data[i:i+640]
            try:
                if self._vad.is_speech(frame, 16000):
                    is_speech = True
                    break
            except:
                pass
        
        # Simple state machine to avoid choppy audio
        # Keep some frames before and after speech
        if is_speech:
            self._in_speech = True
            # Reset counter when speech detected
            self._vad_ring_buffer = [True] * 10  # Keep ~200ms after speech
        elif self._in_speech:
            # Count down non-speech frames
            if self._vad_ring_buffer:
                self._vad_ring_buffer.pop(0)
            if not self._vad_ring_buffer:
                self._in_speech = False
        
        return self._in_speech
    
    def _find_blackhole_device(self) -> Optional[str]:
        """Find BlackHole audio device."""
        try:
            import sounddevice as sd
            devices = sd.query_devices()
            
            for device in devices:
                if 'BlackHole' in device['name'] and device['max_input_channels'] > 0:
                    return device['name']
            
            return None
        except Exception as e:
            print(f"Error finding BlackHole device: {e}")
            return None
    
    def _verify_blackhole_setup(self) -> bool:
        """Verify BlackHole is properly set up."""
        blackhole_device = self._find_blackhole_device()
        if not blackhole_device:
            error_msg = (
                "BlackHole device not found. Please install BlackHole and set up a "
                "Multi-Output Device with your speakers and BlackHole."
            )
            print(error_msg)
            if self.on_error:
                self.on_error(error_msg)
            return False
        return True
    
    def start(self):
        """Start capture using sounddevice with BlackHole."""
        if self._running:
            return
            
        # For system audio, verify BlackHole is set up
        if self.config.capture_mode in [CaptureMode.SYSTEM, CaptureMode.BOTH]:
            if not self._verify_blackhole_setup():
                return
        
        self._stop_event.clear()
        self._running = True
        
        # Start streams based on capture mode
        if self.config.capture_mode in [CaptureMode.MIC, CaptureMode.BOTH]:
            threading.Thread(target=self._start_mic_stream, daemon=True).start()
            
        if self.config.capture_mode in [CaptureMode.SYSTEM, CaptureMode.BOTH]:
            threading.Thread(target=self._start_system_stream, daemon=True).start()
    
    def _audio_callback(self, queue_to_use, indata, frames, time_info, status):
        """Callback for sounddevice streams."""
        if status or self._stop_event.is_set():
            return
            
        # Convert to bytes (assuming 16-bit samples)
        byte_data = bytes(indata)
        
        # Apply VAD if enabled
        if self.config.vad_enabled and not self._should_keep_audio(byte_data):
            return
            
        # Add to queue
        queue_to_use.put((byte_data, datetime.utcnow()))
    
    def _start_mic_stream(self):
        """Start microphone capture stream."""
        try:
            import sounddevice as sd
            import numpy as np
            
            device = self.config.mic_device_name
            
            # Create mic stream
            self._mic_stream = sd.InputStream(
                device=device,
                samplerate=16000,
                channels=1,
                dtype=np.int16,
                callback=lambda *args: self._audio_callback(self.mic_queue, *args),
                blocksize=320  # 20ms at 16kHz
            )
            
            self._mic_stream.start()
            
            # Keep thread alive until stopped
            while not self._stop_event.is_set():
                time.sleep(0.1)
                
        except Exception as e:
            error_msg = f"Microphone capture error: {str(e)}"
            print(error_msg)
            if self.on_error:
                self.on_error(error_msg)
            self._running = False
    
    def _start_system_stream(self):
        """Start system audio capture stream using BlackHole."""
        try:
            import sounddevice as sd
            import numpy as np
            
            # Find BlackHole device
            device = self.config.system_device_name or self._find_blackhole_device()
            if not device:
                raise ValueError("BlackHole device not found")
            
            # Create system audio stream
            self._system_stream = sd.InputStream(
                device=device,
                samplerate=16000,
                channels=1,
                dtype=np.int16,
                callback=lambda *args: self._audio_callback(self.system_queue, *args),
                blocksize=320  # 20ms at 16kHz
            )
            
            self._system_stream.start()
            
            # Keep thread alive until stopped
            while not self._stop_event.is_set():
                time.sleep(0.1)
                
        except Exception as e:
            error_msg = f"System audio capture error: {str(e)}"
            print(error_msg)
            if self.on_error:
                self.on_error(error_msg)
            self._running = False
    
    def stop(self):
        """Stop capture and clean up resources."""
        if not self._running:
            return
            
        self._stop_event.set()
        self._running = False
        
        # Stop and close streams
        if self._mic_stream:
            self._mic_stream.stop()
            self._mic_stream.close()
            self._mic_stream = None
        
        if self._system_stream:
            self._system_stream.stop()
            self._system_stream.close()
            self._system_stream = None
        
        # Give time for threads to finish
        time.sleep(0.2)
