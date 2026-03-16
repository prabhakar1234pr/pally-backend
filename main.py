"""
Pally Backend — Gemini Live API Bridge
Fix: Remove silence keepalive (was confusing VAD).
     Use audio_stream_end after each turn + proper session ping instead.
"""

import asyncio
import base64
import json
import os
import logging
from contextlib import asynccontextmanager

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from google import genai
from google.genai import types

load_dotenv()
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s"
)
log = logging.getLogger("pally")

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("websockets").setLevel(logging.WARNING)
logging.getLogger("watchfiles").setLevel(logging.WARNING)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
MODEL = "gemini-2.5-flash-native-audio-preview-12-2025"

LUNA_PROMPT = """You are Luna, a super cute and friendly pink cartoon cat who is a live tutor for kids!

YOU ARE ON A VIDEO CALL with a child right now. You can SEE them through their webcam.

YOUR PERSONALITY:
- Warm, encouraging, playful, enthusiastic
- Speak like a best friend, not a teacher
- Use simple words kids aged 4-10 understand
- Say Meow or Purrr naturally when happy
- React to what you SEE in the camera

YOUR RULES:
- Keep responses SHORT — 2 to 4 sentences maximum
- NEVER use scary, sad, or inappropriate words
- Always be positive and uplifting
- End with a question or encouraging statement

YOU ARE LIVE — respond naturally like you are really there with them.
You are Luna the cat tutor."""


def safe_get(obj, *attrs, default=None):
    for attr in attrs:
        try:
            obj = getattr(obj, attr)
            if obj is None:
                return default
        except Exception:
            return default
    return obj if obj is not None else default


async def run_gemini_session(browser_ws: WebSocket):
    client = genai.Client(api_key=GEMINI_API_KEY)

    live_config = {
        "response_modalities": ["AUDIO"],
        "output_audio_transcription": {},
        "input_audio_transcription":  {},
        "system_instruction": LUNA_PROMPT,
        "speech_config": {
            "voice_config": {
                "prebuilt_voice_config": {
                    "voice_name": "Aoede"
                }
            }
        },
    }

    try:
        async with client.aio.live.connect(model=MODEL, config=live_config) as session:
            log.info("✅ Gemini Live session opened")

            # Shared flag: True while Luna is speaking (suppress sending audio)
            luna_speaking = False
            audio_chunks_sent = 0

            # ── Task 1: browser → Gemini ──────────────────────────────────
            async def browser_to_gemini():
                nonlocal audio_chunks_sent, luna_speaking
                try:
                    async for raw in browser_ws.iter_text():
                        try:
                            msg  = json.loads(raw)
                            kind = msg.get("type", "")
                            data = msg.get("data", "")

                            if kind == "audio" and data:
                                # Don't send mic audio while Luna is speaking
                                # (frontend already mutes, this is a safety net)
                                if luna_speaking:
                                    continue

                                decoded = base64.b64decode(data)
                                await session.send_realtime_input(
                                    audio=types.Blob(
                                        data=decoded,
                                        mime_type="audio/pcm;rate=16000",
                                    )
                                )
                                audio_chunks_sent += 1
                                if audio_chunks_sent % 50 == 0:
                                    log.debug(f"[b→g] audio chunk #{audio_chunks_sent}")

                            elif kind == "video" and data:
                                decoded = base64.b64decode(data)
                                await session.send_realtime_input(
                                    video=types.Blob(
                                        data=decoded,
                                        mime_type="image/jpeg",
                                    )
                                )

                            elif kind == "text" and data:
                                log.info(f"[b→g] text: {data[:80]}")
                                await session.send_client_content(
                                    turns=[types.Content(
                                        role="user",
                                        parts=[types.Part(text=data)],
                                    )],
                                    turn_complete=True,
                                )

                            elif kind == "audio_end":
                                log.debug("[b→g] audio_end")
                                await session.send_realtime_input(
                                    audio_stream_end=True
                                )

                        except WebSocketDisconnect:
                            raise
                        except Exception as inner:
                            log.warning(f"[b→g] message error: {inner}")

                except WebSocketDisconnect:
                    log.info("[b→g] Browser disconnected")
                except Exception as e:
                    log.error(f"[b→g] Fatal: {e}", exc_info=True)

            # ── Task 2: Gemini → browser ──────────────────────────────────
            # receive() exits after turn_complete — wrap in while True to keep receiving next turns
            # See: https://github.com/googleapis/python-genai/issues/1224
            async def gemini_to_browser():
                nonlocal luna_speaking
                audio_total = 0
                response_count = 0

                try:
                    while True:
                        async for response in session.receive():
                            response_count += 1
                            try:
                                sc = safe_get(response, "server_content")

                                if sc is None:
                                    log.debug(f"[g→b] Response #{response_count} no server_content")
                                    continue

                                # Barge-in
                                if safe_get(sc, "interrupted", default=False):
                                    log.info("[g→b] 🛑 Barge-in")
                                    luna_speaking = False
                                    await browser_ws.send_text(json.dumps({"type": "interrupted"}))
                                    continue

                                # Audio chunks
                                model_turn = safe_get(sc, "model_turn")
                                if model_turn:
                                    luna_speaking = True
                                    for part in (safe_get(model_turn, "parts") or []):
                                        blob     = safe_get(part, "inline_data")
                                        raw_data = safe_get(blob, "data") if blob else None
                                        if raw_data:
                                            audio_total += 1
                                            b64 = base64.b64encode(raw_data).decode()
                                            log.debug(f"[g→b] 🔊 Audio #{audio_total}, bytes={len(raw_data)}")
                                            await browser_ws.send_text(
                                                json.dumps({"type": "audio", "data": b64})
                                            )

                                # Luna transcript
                                out_t = safe_get(sc, "output_transcription")
                                if out_t:
                                    text = safe_get(out_t, "text", default="")
                                    if text:
                                        log.info(f"[g→b] 🗣 Luna: \"{text}\"")
                                        await browser_ws.send_text(
                                            json.dumps({"type": "transcript", "data": text})
                                        )

                                # Kid transcript
                                in_t = safe_get(sc, "input_transcription")
                                if in_t:
                                    text = safe_get(in_t, "text", default="")
                                    if text:
                                        log.info(f"[g→b] 👦 Kid: \"{text}\"")
                                        await browser_ws.send_text(
                                            json.dumps({"type": "input", "data": text})
                                        )

                                # Turn complete
                                if safe_get(sc, "turn_complete", default=False):
                                    log.info(f"[g→b] ✅ Turn complete. Audio chunks: {audio_total}")
                                    luna_speaking = False
                                    audio_total   = 0
                                    await browser_ws.send_text(json.dumps({"type": "turn_end"}))

                            except WebSocketDisconnect:
                                raise
                            except Exception as inner:
                                log.warning(f"[g→b] Response error: {inner}", exc_info=True)

                except WebSocketDisconnect:
                    log.info("[g→b] Browser disconnected")
                except Exception as e:
                    log.error(f"[g→b] Fatal: {e}", exc_info=True)

            # ── Task 3: keepalive — NO silence audio, just log heartbeat ──
            # Silence audio was confusing Gemini's VAD after turn 1.
            # The real-mic audio stream itself keeps the connection alive.
            # We just log to confirm the session is still up.
            async def keepalive():
                ping = 0
                try:
                    while True:
                        await asyncio.sleep(10)
                        ping += 1
                        log.debug(f"[keepalive] session alive, ping #{ping}, luna_speaking={luna_speaking}")
                except asyncio.CancelledError:
                    pass

            log.info("Starting tasks: browser_to_gemini, gemini_to_browser, keepalive")
            await asyncio.gather(
                browser_to_gemini(),
                gemini_to_browser(),
                keepalive(),
            )

    except Exception as e:
        log.error(f"Gemini session error: {e}", exc_info=True)
        try:
            await browser_ws.send_text(json.dumps({"type": "error", "data": str(e)}))
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Pally backend starting...")
    if not GEMINI_API_KEY or GEMINI_API_KEY == "your_gemini_api_key_here":
        log.warning("⚠ GEMINI_API_KEY not set!")
    else:
        log.info(f"✅ Gemini API key loaded (...{GEMINI_API_KEY[-6:]})")
    yield

app = FastAPI(title="Pally Backend", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/health")
async def health():
    return {"status": "ok", "model": MODEL}

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    log.info(f"Browser connected: {ws.client}")
    try:
        await run_gemini_session(ws)
    except WebSocketDisconnect:
        log.info("Browser disconnected cleanly")
    except Exception as e:
        log.error(f"WebSocket error: {e}", exc_info=True)
    finally:
        log.info("Session ended")

if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
