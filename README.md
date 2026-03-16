# 🤖 Pally — Backend Setup

## Install dependencies

```bash
cd C:\pally\backend
pip install -r requirements.txt
```

## Add your Gemini API key

Edit `C:\pally\backend\.env`:
```
GEMINI_API_KEY=your_actual_key_here
```

Get your key at: https://aistudio.google.com

## Run the backend

```bash
cd C:\pally\backend
python main.py
```

Backend runs on: http://localhost:8000
Health check: http://localhost:8000/health

## Run the frontend (separate terminal)

```bash
cd C:\pally\frontend
npm run dev
```

Frontend: http://localhost:3000
Live call: http://localhost:3000/live

## How to use Live Mode

1. Open http://localhost:3000/live
2. Click "Start Lesson with Luna"
3. Allow camera and microphone
4. Just talk — no buttons needed!
5. Luna sees you, hears you, responds instantly
6. Talk while Luna is speaking → she stops immediately (barge-in)
