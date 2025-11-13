#!/usr/bin/env python3
"""
Minimalistic Whisper Dictation Server

Two-stage processing:
1. Quick chunk mode: Real-time preview with fast processing of recent audio
2. Full processing: On stop, process entire recording with overlap for ground truth
"""

import asyncio
import io
import json
import logging
import numpy as np
from pathlib import Path
from typing import Optional

import torch
import torchaudio
import torchaudio.transforms as T
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from transformers import WhisperProcessor, WhisperForConditionalGeneration

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Configuration
SAMPLE_RATE = 16000
BROWSER_SAMPLE_RATE = 48000  # Most browsers use 48kHz by default
QUICK_CHUNK_SECONDS = 3.0  # Process last 3 seconds for quick preview
FULL_CHUNK_SECONDS = 30.0  # Process in 30-second chunks for full processing
OVERLAP_SECONDS = 5.0  # 5-second overlap between chunks
MODEL_NAME = "openai/whisper-large-v3"

# Initialize FastAPI app
app = FastAPI(title="Whisper Dictation")

# Global model (loaded on startup)
model: Optional[WhisperForConditionalGeneration] = None
processor: Optional[WhisperProcessor] = None
device: str = "cpu"


@app.on_event("startup")
async def startup_event():
    """Load Whisper model on startup"""
    global model, processor, device

    logger.info(f"Loading Whisper model: {MODEL_NAME}")

    # Detect device
    if torch.cuda.is_available():
        device = "cuda"
        # Use first available GPU
        torch.cuda.set_device(0)
        logger.info(f"Using GPU: {torch.cuda.get_device_name(0)}")
    else:
        device = "cpu"
        logger.info("Using CPU")

    # Load model
    processor = WhisperProcessor.from_pretrained(MODEL_NAME)
    model = WhisperForConditionalGeneration.from_pretrained(MODEL_NAME)
    model = model.to(device)
    model.eval()

    logger.info("Model loaded successfully")


def transcribe_audio(audio_data: np.ndarray, sample_rate: int = SAMPLE_RATE) -> str:
    """
    Transcribe audio using Whisper model

    Args:
        audio_data: Audio samples as numpy array (float32, [-1, 1])
        sample_rate: Sample rate of audio

    Returns:
        Transcribed text
    """
    if model is None or processor is None:
        raise RuntimeError("Model not loaded")

    # Ensure audio is the right shape and dtype
    audio_data = audio_data.astype(np.float32)

    # Process audio
    input_features = processor(
        audio_data,
        sampling_rate=sample_rate,
        return_tensors="pt"
    ).input_features

    input_features = input_features.to(device)

    # Generate transcription
    with torch.no_grad():
        predicted_ids = model.generate(input_features)

    # Decode
    transcription = processor.batch_decode(
        predicted_ids,
        skip_special_tokens=True
    )[0]

    return transcription.strip()


def process_full_recording(audio_buffer: np.ndarray, sample_rate: int = SAMPLE_RATE) -> str:
    """
    Process entire recording with overlapping chunks for best accuracy

    Args:
        audio_buffer: Complete audio recording
        sample_rate: Sample rate

    Returns:
        Final ground truth transcription
    """
    chunk_samples = int(FULL_CHUNK_SECONDS * sample_rate)
    overlap_samples = int(OVERLAP_SECONDS * sample_rate)
    stride = chunk_samples - overlap_samples

    total_samples = len(audio_buffer)

    # If audio is shorter than one chunk, just transcribe it all
    if total_samples <= chunk_samples:
        logger.info(f"Short audio ({total_samples/sample_rate:.1f}s), processing as single chunk")
        return transcribe_audio(audio_buffer, sample_rate)

    # Process in overlapping chunks
    transcriptions = []
    start = 0
    chunk_num = 0

    logger.info(f"Processing {total_samples/sample_rate:.1f}s audio in {FULL_CHUNK_SECONDS}s chunks with {OVERLAP_SECONDS}s overlap")

    while start < total_samples:
        end = min(start + chunk_samples, total_samples)
        chunk = audio_buffer[start:end]

        chunk_num += 1
        logger.info(f"Processing chunk {chunk_num}: {start/sample_rate:.1f}s - {end/sample_rate:.1f}s")

        text = transcribe_audio(chunk, sample_rate)

        if text:
            transcriptions.append(text)

        # Move to next chunk
        start += stride

        # If we're at the end, break
        if end >= total_samples:
            break

    # Combine transcriptions
    full_text = " ".join(transcriptions)

    logger.info(f"Full transcription complete: {len(full_text)} characters")

    return full_text


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """
    WebSocket endpoint for real-time audio streaming

    Protocol:
    - Client sends: raw PCM audio data (16-bit, browser sample rate, mono)
    - Client sends: {"action": "stop"} to trigger full processing
    - Server sends: {"type": "preview", "text": "..."}
    - Server sends: {"type": "final", "text": "..."}
    """
    await websocket.accept()
    logger.info("Client connected")

    # Audio buffer for the entire recording (resampled to 16kHz)
    audio_buffer = []

    # Track what we've already transcribed for preview
    transcribed_samples = 0
    accumulated_preview_text = ""

    # Create resampler (browser typically uses 48kHz)
    resampler = T.Resample(orig_freq=BROWSER_SAMPLE_RATE, new_freq=SAMPLE_RATE)

    try:
        while True:
            # Receive message
            message = await websocket.receive()

            # Handle binary audio data
            if "bytes" in message:
                audio_bytes = message["bytes"]

                # Convert bytes to numpy array (16-bit PCM)
                audio_samples = np.frombuffer(audio_bytes, dtype=np.int16)
                # Convert to float32 [-1, 1]
                audio_samples = audio_samples.astype(np.float32) / 32768.0

                # Resample from browser sample rate to 16kHz for Whisper
                audio_tensor = torch.from_numpy(audio_samples).unsqueeze(0)
                resampled_tensor = resampler(audio_tensor)
                audio_samples = resampled_tensor.squeeze(0).numpy()

                # Add to buffer
                audio_buffer.append(audio_samples)

                # Progressive preview: transcribe new audio in chunks
                total_samples = sum(len(chunk) for chunk in audio_buffer)
                quick_samples = int(QUICK_CHUNK_SECONDS * SAMPLE_RATE)

                # Only transcribe if we have enough new audio
                if total_samples - transcribed_samples >= quick_samples:
                    # Get all audio and transcribe the new chunk
                    all_audio = np.concatenate(audio_buffer)
                    new_audio = all_audio[transcribed_samples:]

                    try:
                        new_text = transcribe_audio(new_audio, SAMPLE_RATE)

                        if new_text:
                            # Accumulate the new text
                            if accumulated_preview_text:
                                accumulated_preview_text += " " + new_text
                            else:
                                accumulated_preview_text = new_text

                            # Update how much we've transcribed
                            transcribed_samples = total_samples

                            # Send accumulated preview to client
                            await websocket.send_json({
                                "type": "preview",
                                "text": accumulated_preview_text
                            })

                            logger.info(f"New preview chunk: {new_text}")
                            logger.info(f"Total preview length: {len(accumulated_preview_text)} chars")
                    except Exception as e:
                        logger.error(f"Preview transcription error: {e}")

            # Handle text commands
            elif "text" in message:
                data = json.loads(message["text"])

                if data.get("action") == "stop":
                    logger.info("Stop command received, processing full recording")

                    if len(audio_buffer) == 0:
                        await websocket.send_json({
                            "type": "final",
                            "text": ""
                        })
                        continue

                    # Concatenate all audio
                    full_audio = np.concatenate(audio_buffer)

                    try:
                        # Process full recording with overlap
                        final_text = process_full_recording(full_audio, SAMPLE_RATE)

                        # Send final result
                        await websocket.send_json({
                            "type": "final",
                            "text": final_text
                        })

                        logger.info(f"Final transcription: {final_text}")

                        # Clear buffer for next recording
                        audio_buffer = []

                    except Exception as e:
                        logger.error(f"Final transcription error: {e}")
                        await websocket.send_json({
                            "type": "error",
                            "message": str(e)
                        })

                elif data.get("action") == "clear":
                    logger.info("Clear command received")
                    audio_buffer = []
                    transcribed_samples = 0
                    accumulated_preview_text = ""
                    await websocket.send_json({
                        "type": "cleared",
                        "text": "Buffer cleared"
                    })

    except WebSocketDisconnect:
        logger.info("Client disconnected")
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        try:
            await websocket.send_json({
                "type": "error",
                "message": str(e)
            })
        except:
            pass


# Mount static files
app.mount("/", StaticFiles(directory="static", html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    logger.info("Starting Whisper Dictation Server")
    logger.info(f"Quick preview: last {QUICK_CHUNK_SECONDS}s")
    logger.info(f"Full processing: {FULL_CHUNK_SECONDS}s chunks with {OVERLAP_SECONDS}s overlap")

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8080,
        log_level="info"
    )
