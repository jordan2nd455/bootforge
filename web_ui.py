#!/usr/bin/env python3
"""
BootForge Web UI Dashboard
==========================
A lightweight FastAPI web interface wrapping bootforge.py.
Supports drag-and-drop file uploads, direct URLs (including dumps.tadiphone.dev),
live media previews, and instant downloads.

Run with:
  uvicorn web_ui:app --host 0.0.0.0 --port 8000 --reload
"""

import shutil
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import bootforge

app = FastAPI(title="BootForge Web UI", version="0.1.0")

BASE_DIR = Path(__file__).resolve().parent
WEB_WORK_DIR = BASE_DIR / "web_workspace"
UPLOADS_DIR = WEB_WORK_DIR / "uploads"
OUTPUTS_DIR = WEB_WORK_DIR / "outputs"

UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)

# Serve converted outputs statically so the browser can preview & download them
app.mount("/files", StaticFiles(directory=str(OUTPUTS_DIR)), name="files")


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>BootForge Studio</title>
  <style>
    :root {
      --bg: #0b0f19;
      --card: #131a2a;
      --border: #232f4b;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-hover: #0ea5e9;
      --success: #10b981;
      --error: #ef4444;
    }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    body {
      margin: 0; padding: 24px;
      background: var(--bg); color: var(--text);
      display: flex; justify-content: center;
    }
    .container { width: 100%; max-width: 820px; }
    header { margin-bottom: 24px; border-bottom: 1px solid var(--border); padding-bottom: 16px; }
    header h1 { margin: 0; font-size: 1.75rem; color: var(--accent); }
    header p { margin: 6px 0 0; color: var(--muted); font-size: 0.95rem; }

    .tabs { display: flex; gap: 8px; margin-bottom: 20px; }
    .tab-btn {
      flex: 1; padding: 12px; border: 1px solid var(--border);
      background: var(--card); color: var(--muted);
      border-radius: 8px; cursor: pointer; font-weight: 600; transition: 0.15s;
    }
    .tab-btn.active {
      background: var(--accent); color: #090d16; border-color: var(--accent);
    }

    .card {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 12px; padding: 24px; margin-bottom: 20px;
    }
    .dropzone {
      border: 2px dashed var(--border); border-radius: 10px;
      padding: 28px; text-align: center; cursor: pointer;
      transition: 0.2s; margin-bottom: 16px; background: rgba(255,255,255,0.02);
    }
    .dropzone:hover, .dropzone.dragover { border-color: var(--accent); background: rgba(56,189,248,0.06); }
    .dropzone input { display: none; }
    .file-list { margin-top: 8px; font-size: 0.88rem; color: var(--accent); }

    .form-group { margin-bottom: 14px; }
    label { display: block; font-size: 0.85rem; color: var(--muted); margin-bottom: 6px; }
    input[type="text"], input[type="number"], select {
      width: 100%; padding: 10px 12px; border-radius: 8px;
      border: 1px solid var(--border); background: #0d1320; color: var(--text);
    }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
    .grid-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 12px; }
    .checkbox-row { display: flex; gap: 18px; flex-wrap: wrap; margin: 14px 0; }
    .checkbox-row label { display: flex; align-items: center; gap: 6px; color: var(--text); cursor: pointer; }

    .submit-btn {
      width: 100%; padding: 13px; border: none; border-radius: 8px;
      background: var(--accent); color: #090d16; font-size: 1rem;
      font-weight: 700; cursor: pointer; transition: 0.15s;
    }
    .submit-btn:hover { background: var(--accent-hover); }
    .submit-btn:disabled { opacity: 0.5; cursor: not-allowed; }

    .hidden { display: none; }
    .status-box {
      padding: 14px; border-radius: 8px; margin-bottom: 16px; font-size: 0.92rem;
    }
    .status-error { background: rgba(239,68,68,0.15); border: 1px solid var(--error); color: #fca5a5; }
    .status-loading { background: rgba(56,189,248,0.12); border: 1px solid var(--accent); color: var(--accent); }

    .result-item {
      border: 1px solid var(--border); border-radius: 10px;
      padding: 16px; margin-bottom: 14px; background: #0d1320;
    }
    .result-meta { font-size: 0.85rem; color: var(--muted); margin: 6px 0 12px; word-break: break-all; }
    .preview-media {
      max-width: 100%; max-height: 360px; border-radius: 8px;
      display: block; margin: 10px 0; background: #000;
    }
    .dl-btn {
      display: inline-block; padding: 8px 14px; border-radius: 6px;
      background: var(--success); color: #062118; font-weight: 600;
      text-decoration: none; font-size: 0.88rem;
    }
  </style>
</head>
<body>
<div class="container">
  <header>
    <h1>BootForge Studio</h1>
    <p>Convert & inspect Android Boot Animations, Samsung Qmage (.qmg), and Boot Logos</p>
  </header>

  <div class="tabs">
    <button class="tab-btn active" onclick="switchTab('bootanim', this)">/bootanim</button>
    <button class="tab-btn" onclick="switchTab('qmg', this)">/qmg</button>
    <button class="tab-btn" onclick="switchTab('bootlogo', this)">/bootlogo</button>
  </div>

  <form id="convertForm" class="card">
    <input type="hidden" id="modeInput" name="mode" value="bootanim" />

    <!-- Drag & Drop Zone -->
    <div class="dropzone" id="dropzone" onclick="document.getElementById('fileInput').click()">
      <div><strong>Click to choose files</strong> or drag & drop here</div>
      <div style="font-size:0.82rem; color:var(--muted); margin-top:4px;">
        Supports .zip, .wav/.ogg, .qmg, logo.bin / splash images
      </div>
      <input type="file" id="fileInput" name="files" multiple />
      <div class="file-list" id="fileList"></div>
    </div>

    <!-- URL Input -->
    <div class="form-group">
      <label>Or paste direct URL(s) (supports dumps.tadiphone.dev links, space or newline separated)</label>
      <input type="text" name="urls" placeholder="https://dumps.tadiphone.dev/..." />
    </div>

    <!-- BOOTANIM OPTIONS -->
    <div id="opts-bootanim">
      <div class="grid-3">
        <div class="form-group">
          <label>Output Format</label>
          <select name="ba_format">
            <option value="mp4">MP4 (or Transparent WEBM)</option>
            <option value="gif">Animated GIF</option>
          </select>
        </div>
        <div class="form-group">
          <label>Theme Variant</label>
          <select name="ba_theme">
            <option value="auto">Auto (desc.txt)</option>
            <option value="dark">Dark (desc_dark.txt)</option>
            <option value="light">Light (desc_light.txt)</option>
          </select>
        </div>
        <div class="form-group">
          <label>FPS Override (optional)</label>
          <input type="number" name="ba_fps" min="1" placeholder="Auto" />
        </div>
      </div>
      <div class="grid-3">
        <div class="form-group">
          <label>Infinite Loops</label>
          <input type="number" name="ba_loops" value="2" min="1" />
        </div>
        <div class="form-group">
          <label>Loop Cap</label>
          <input type="number" name="ba_loop_cap" value="10" min="1" />
        </div>
        <div class="form-group">
          <label>Background HEX (optional)</label>
          <input type="text" name="ba_bg" placeholder="e.g. 000000" maxlength="7" />
        </div>
      </div>
      <div class="checkbox-row">
        <label><input type="checkbox" name="ba_transparent" value="true" /> Preserve Transparency</label>
        <label><input type="checkbox" name="ba_merge" value="true" /> Merge Multiple Inputs</label>
        <label><input type="checkbox" name="ba_no_audio" value="true" /> Mute / Ignore Audio</label>
      </div>
    </div>

    <!-- QMG OPTIONS -->
    <div id="opts-qmg" class="hidden">
      <div class="grid-3">
        <div class="form-group">
          <label>Output Format</label>
          <select name="qmg_format">
            <option value="png">PNG / Frame Sequence</option>
            <option value="gif">Animated GIF</option>
            <option value="mp4">MP4 Video</option>
          </select>
        </div>
        <div class="form-group">
          <label>FPS (for GIF/MP4)</label>
          <input type="number" name="qmg_fps" value="30" min="1" />
        </div>
        <div class="form-group">
          <label>Loop Count (0 = infinite GIF)</label>
          <input type="number" name="qmg_loop" value="0" min="0" />
        </div>
      </div>
      <div class="checkbox-row">
        <label><input type="checkbox" name="qmg_inspect" value="true" /> Inspect Header Metadata Only</label>
      </div>
    </div>

    <!-- BOOTLOGO OPTIONS -->
    <div id="opts-bootlogo" class="hidden">
      <div class="grid-2">
        <div class="form-group">
          <label>Output Image Format</label>
          <select name="logo_format">
            <option value="png">PNG</option>
            <option value="jpg">JPG</option>
            <option value="bmp">BMP</option>
          </select>
        </div>
        <div class="form-group">
          <label>Raw Pixel Format</label>
          <select name="logo_pixfmt">
            <option value="rgb888">RGB888</option>
            <option value="rgb565">RGB565</option>
            <option value="bgr888">BGR888</option>
            <option value="rgba8888">RGBA8888</option>
            <option value="bgra8888">BGRA8888</option>
          </select>
        </div>
      </div>
      <div class="grid-2">
        <div class="form-group">
          <label>Width Override (px, optional)</label>
          <input type="number" name="logo_width" min="1" placeholder="Auto-detect" />
        </div>
        <div class="form-group">
          <label>Height Override (px, optional)</label>
          <input type="number" name="logo_height" min="1" placeholder="Auto-detect" />
        </div>
      </div>
      <div class="checkbox-row">
        <label><input type="checkbox" name="logo_all" value="true" /> Extract All Embedded Pictures</label>
        <label><input type="checkbox" name="logo_inspect" value="true" /> Inspect Container Only</label>
      </div>
    </div>

    <button type="submit" class="submit-btn" id="submitBtn">Convert / Inspect</button>
  </form>

  <div id="statusBox" class="status-box hidden"></div>
  <div id="resultsArea"></div>
</div>

<script>
  let selectedFiles = [];

  function switchTab(mode, btn) {
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    document.getElementById('modeInput').value = mode;
    ['bootanim', 'qmg', 'bootlogo'].forEach(m => {
      document.getElementById('opts-' + m).classList.toggle('hidden', m !== mode);
    });
  }

  const dropzone = document.getElementById('dropzone');
  const fileInput = document.getElementById('fileInput');
  const fileList = document.getElementById('fileList');

  function updateFileDisplay(files) {
    selectedFiles = Array.from(files);
    fileList.textContent = selectedFiles.length
      ? 'Selected: ' + selectedFiles.map(f => f.name).join(', ')
      : '';
  }

  fileInput.addEventListener('change', (e) => updateFileDisplay(e.target.files));
  dropzone.addEventListener('dragover', (e) => { e.preventDefault(); dropzone.classList.add('dragover'); });
  dropzone.addEventListener('dragleave', () => dropzone.classList.remove('dragover'));
  dropzone.addEventListener('drop', (e) => {
    e.preventDefault();
    dropzone.classList.remove('dragover');
    updateFileDisplay(e.dataTransfer.files);
  });

  document.getElementById('convertForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const statusBox = document.getElementById('statusBox');
    const resultsArea = document.getElementById('resultsArea');
    const submitBtn = document.getElementById('submitBtn');

    const formData = new FormData(e.target);
    formData.delete('files');
    selectedFiles.forEach(f => formData.append('files', f));

    submitBtn.disabled = true;
    statusBox.className = 'status-box status-loading';
    statusBox.textContent = 'Processing media with FFmpeg / BootForge...';
    statusBox.classList.remove('hidden');
    resultsArea.innerHTML = '';

    try {
      const resp = await fetch('/api/process', { method: 'POST', body: formData });
      const data = await resp.json();

      if (!resp.ok) {
        throw new Error(data.detail || 'Conversion failed.');
      }

      statusBox.classList.add('hidden');
      data.results.forEach(item => {
        const div = document.createElement('div');
        div.className = 'result-item';
        let mediaHtml = '';
        if (item.download_url) {
          const ext = item.download_url.split('.').pop().toLowerCase();
          if (['mp4', 'webm', 'mov'].includes(ext)) {
            mediaHtml = `<video class="preview-media" src="${item.download_url}" controls autoplay loop muted></video>`;
          } else if (['gif', 'png', 'jpg', 'jpeg', 'bmp'].includes(ext)) {
            mediaHtml = `<img class="preview-media" src="${item.download_url}" alt="Output preview" />`;
          }
          mediaHtml += `<a class="dl-btn" href="${item.download_url}" download>Download Output</a>`;
        }
        div.innerHTML = `
          <div><strong>[${item.mode}]</strong> ${item.input_name}</div>
          <div class="result-meta">${item.details}</div>
          ${mediaHtml}
        `;
        resultsArea.appendChild(div);
      });
    } catch (err) {
      statusBox.className = 'status-box status-error';
      statusBox.textContent = err.message;
    } finally {
      submitBtn.disabled = false;
    }
  });
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTML_PAGE


@app.post("/api/process")
async def process_media(
    mode: str = Form(...),
    urls: str = Form(""),
    files: List[UploadFile] = File(default=[]),
    # bootanim params
    ba_format: str = Form("mp4"),
    ba_theme: str = Form("auto"),
    ba_fps: Optional[str] = Form(None),
    ba_loops: int = Form(2),
    ba_loop_cap: int = Form(10),
    ba_bg: Optional[str] = Form(None),
    ba_transparent: bool = Form(False),
    ba_merge: bool = Form(False),
    ba_no_audio: bool = Form(False),
    # qmg params
    qmg_format: str = Form("png"),
    qmg_fps: int = Form(30),
    qmg_loop: int = Form(0),
    qmg_inspect: bool = Form(False),
    # bootlogo params
    logo_format: str = Form("png"),
    logo_pixfmt: str = Form("rgb888"),
    logo_width: Optional[str] = Form(None),
    logo_height: Optional[str] = Form(None),
    logo_all: bool = Form(False),
    logo_inspect: bool = Form(False),
):
    job_id = uuid.uuid4().hex[:10]
    job_in_dir = UPLOADS_DIR / job_id
    job_out_dir = OUTPUTS_DIR / job_id
    job_in_dir.mkdir(parents=True, exist_ok=True)
    job_out_dir.mkdir(parents=True, exist_ok=True)

    inputs: List[str] = []

    # Save uploaded files
    for up in files:
        if up.filename:
            dest = job_in_dir / Path(up.filename).name
            with dest.open("wb") as fp:
                shutil.copyfileobj(up.file, fp)
            inputs.append(str(dest))

    # Append URLs
    for raw_url in urls.split():
        if raw_url.strip():
            inputs.append(raw_url.strip())

    if not inputs:
        raise HTTPException(status_code=400, detail="Please upload at least one file or enter a URL.")

    try:
        if mode == "bootanim":
            fps_val = int(ba_fps) if (ba_fps and ba_fps.strip()) else None
            raw_results = bootforge.handle_bootanim(
                inputs=inputs,
                output_dir=job_out_dir,
                out_format=ba_format,
                fps_override=fps_val,
                infinite_loops=ba_loops,
                loop_cap=ba_loop_cap,
                include_audio=not ba_no_audio,
                theme=ba_theme,
                transparent=ba_transparent,
                bg_override=ba_bg.strip() if ba_bg and ba_bg.strip() else None,
                merge_outputs=ba_merge,
            )
        elif mode == "qmg":
            raw_results = bootforge.handle_qmg(
                inputs=inputs,
                output_dir=job_out_dir,
                out_format=qmg_format,
                fps=qmg_fps,
                loop=qmg_loop,
                inspect_only=qmg_inspect,
            )
        elif mode == "bootlogo":
            w_val = int(logo_width) if (logo_width and logo_width.strip()) else None
            h_val = int(logo_height) if (logo_height and logo_height.strip()) else None
            raw_results = bootforge.handle_bootlogo(
                inputs=inputs,
                output_dir=job_out_dir,
                out_format=logo_format,
                width=w_val,
                height=h_val,
                pixel_format=logo_pixfmt,
                extract_all=logo_all,
                inspect_only=logo_inspect,
            )
        else:
            raise HTTPException(status_code=400, detail=f"Unknown mode: {mode}")

    except bootforge.ConversionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid numeric parameter: {exc}")

    formatted_results = []
    for item in raw_results:
        out_str = item["output"]
        out_path = Path(out_str)
        download_url = None

        # If output is a multi-file directory (e.g. PNG sequence), zip it for easy browser download
        if out_path.is_dir():
            zip_base = job_out_dir / out_path.name
            zip_file = shutil.make_archive(str(zip_base), "zip", root_dir=str(out_path))
            download_url = f"/files/{job_id}/{Path(zip_file).name}"
        elif out_path.is_file():
            download_url = f"/files/{job_id}/{out_path.name}"

        formatted_results.append({
            "mode": item["mode"],
            "input_name": Path(item["input"]).name if not item["input"].startswith("http") else item["input"],
            "details": item["details"],
            "download_url": download_url,
        })

    return JSONResponse({"results": formatted_results})
