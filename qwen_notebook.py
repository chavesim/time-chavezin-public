"""Template for the private Kaggle CPU job."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

MODEL = "Qwen/Qwen3-4B-GGUF"
QUANT = "Q4_K_M"
REVISION = "bc640142c66e1fdd12af0bd68f40445458f3869b"
MODEL_FILE = "Qwen3-4B-Q4_K_M.gguf"
MODEL_SHA = "7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5"
LLAMA_TAG = "b13145"
ARCHIVE = "llama-b13145-bin-ubuntu-x64.tar.gz"
ARCHIVE_SHA = "14d5fe62a5c74a64b8c018fe42e3e1427c89a28974d1151c5c163d28fbb1b7f1"


def download(url, path, checksum):
    sha = hashlib.sha256()
    request = urllib.request.Request(url, headers={"User-Agent": "Time-Chavezin-Kaggle/1.0"})
    with urllib.request.urlopen(request, timeout=75) as response, path.open("wb") as target:
        while chunk := response.read(1024 * 1024):
            sha.update(chunk)
            target.write(chunk)
    if sha.hexdigest() != checksum:
        raise RuntimeError("checksum_mismatch")


def infer(job):
    output = Path("/kaggle/working/qwen-result.json")
    print("CHAVEZIN_STAGE runtime", flush=True)
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        archive = root / ARCHIVE
        download(f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_TAG}/{ARCHIVE}",
                 archive, ARCHIVE_SHA)
        with tarfile.open(archive) as tar:
            tar.extractall(root, filter="data")
        server = next(root.rglob("llama-server"))
        model = root / MODEL_FILE
        print("CHAVEZIN_STAGE model", flush=True)
        download(f"https://huggingface.co/{MODEL}/resolve/{REVISION}/{MODEL_FILE}", model, MODEL_SHA)
        print("CHAVEZIN_STAGE inference", flush=True)
        env = {**os.environ, "LD_LIBRARY_PATH": str(server.parent)}
        with (root / "runtime.log").open("wb") as runtime_log:
            process = subprocess.Popen(
                [str(server), "-m", str(model), "--host", "127.0.0.1", "--port", "18777",
                 "--ctx-size", "4096", "--threads", str(min(4, os.cpu_count() or 2)),
                 "--n-gpu-layers", "0", "--parallel", "1", "--no-webui"],
                stdout=runtime_log, stderr=runtime_log, env=env,
            )
            try:
                address = "http://127.0.0.1:18777"
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                end = time.monotonic() + 85
                while time.monotonic() < end:
                    if process.poll() is not None:
                        raise RuntimeError("llama_runtime_failed")
                    try:
                        with opener.open(address + "/health", timeout=2) as response:
                            if response.status == 200:
                                break
                    except (OSError, urllib.error.URLError):
                        pass
                    time.sleep(1)
                else:
                    raise TimeoutError("llama_startup_timeout")
                request = urllib.request.Request(address + "/v1/chat/completions", data=json.dumps({
                    "model": MODEL_FILE, "stream": False, "temperature": 0.15,
                    "max_tokens": job["max_tokens"],
                    "chat_template_kwargs": {"enable_thinking": False},
                    "messages": [
                        {"role": "system", "content": job["system"]},
                        {"role": "user", "content": job["prompt"]},
                    ],
                }).encode(), headers={"Content-Type": "application/json"})
                with opener.open(request, timeout=150) as response:
                    reply = json.load(response)
                completion = reply["choices"][0]
                answer = completion["message"].get("content")
                if not isinstance(answer, str) or not answer.strip():
                    raise RuntimeError("empty_qwen_answer")
                output.write_text(json.dumps({
                    "job_id": job["job_id"], "model": MODEL, "quantization": QUANT,
                    "model_sha256": MODEL_SHA, "runtime": LLAMA_TAG, "device": "CPU",
                    "answer": answer.strip(), "finish_reason": completion.get("finish_reason"),
                    "usage": reply.get("usage", {}),
                }, ensure_ascii=False), encoding="utf-8")
                print("CHAVEZIN_STAGE result", flush=True)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
