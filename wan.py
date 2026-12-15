from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import job_state

REFERENCE = os.environ.get("WAN_REFERENCE_NOTEBOOK", "")
PIN = os.environ.get("WAN_REFERENCE_SHA256", "")
PRESET = {"width": 480, "height": 832, "frames": 33, "fps": 24}
RUN_TIMEOUT_SECONDS = 3600


def gpu_hours_remaining(run):
    response = run([sys.executable, "-m", "kaggle", "quota", "--format", "json"], timeout=12)
    if response.returncode:
        raise ValueError("O Kaggle não informou a cota de GPU.")
    entry = next((item for item in json.loads(response.stdout) if item.get("resource") == "GPU"), {})
    match = re.fullmatch(r"(\d+(?:\.\d+)?)h", str(entry.get("remaining", "")))
    if not match:
        raise ValueError("O Kaggle devolveu a cota de GPU em um formato desconhecido.")
    return float(match.group(1))


def load_storyboard(path, private_pattern, explicitly_approved=False):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or (data.get("approved") is not True and not explicitly_approved):
        raise ValueError("O storyboard precisa ser aprovado antes do render.")
    if data.get("preset") != PRESET:
        raise ValueError("Este fluxo só tem validação para o preset 480 × 832, 33 quadros e 24 fps.")
    scenes = data.get("scenes")
    if not isinstance(scenes, list) or not 1 <= len(scenes) <= 2:
        raise ValueError("Selecione uma ou duas cenas por execução neste preset.")
    clean = []
    for scene in scenes:
        if not isinstance(scene, dict):
            raise ValueError("Cena fora do formato esperado.")
        name, seed, prompt = (scene.get(key) for key in ("id", "seed", "prompt_wan"))
        if (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,37}", name) or
                type(seed) is not int or not 0 <= seed <= 2**32 - 1 or
                not isinstance(prompt, str) or not 8 <= len(prompt.strip()) <= 1800):
            raise ValueError("Use um ID simples, seed inteiro e prompt de 8 a 1.800 caracteres por cena.")
        if scene.get("references") or data.get("references") or private_pattern.search(prompt):
            raise ValueError("O preset aceita prompts de texto autorizados. Remova referências de entrada e dados privados.")
        clean.append((name + ".mp4", seed, prompt.strip()))
    if len({item[0] for item in clean}) != len(clean):
        raise ValueError("Cada cena precisa de um ID diferente.")
    return clean


def prepare(reference, scenes, out, key):
    source = reference.read_bytes()
    if hashlib.sha256(source).hexdigest() != PIN:
        raise ValueError("O notebook local não corresponde à versão validada.")
    notebook = json.loads(source)
    code_cells = []
    count = 0
    for cell in notebook["cells"]:
        if cell["cell_type"] != "code":
            continue
        code = "".join(cell["source"])
        match = re.search(r"(?ms)^SCENES = \[.*?^\]$", code)
        if match:
            assignment = ast.parse(match.group()).body[0]
            if not isinstance(assignment, ast.Assign) or not assignment.targets[0].id == "SCENES":
                raise ValueError("Não foi possível identificar os parâmetros da versão validada.")
            code = code[:match.start()] + "SCENES = " + repr(scenes) + code[match.end():]
            count += 1
        code_cells.append({"cell_type": "code", "metadata": {}, "execution_count": None,
                           "outputs": [], "source": code.splitlines(keepends=True)})
    if count != 1:
        raise ValueError("Esperava exatamente uma lista SCENES no notebook validado.")
    if not re.fullmatch(r"[0-9a-f]{16}", key):
        raise ValueError("ID de execução inválido.")
    # A deterministic new private slug belongs to this request only. The reference is never a push target.
    slug = f"{os.environ.get('KAGGLE_USERNAME', 'your-kaggle-user')}/chavezin-wan-{key}"
    out.mkdir(parents=True, exist_ok=False)
    (out / "render.ipynb").write_text(json.dumps({
        "cells": code_cells,
        "metadata": {field: notebook["metadata"][field] for field in ("kernelspec", "language_info")
                     if field in notebook["metadata"]},
        "nbformat": 4, "nbformat_minor": 2,
    }, ensure_ascii=False), encoding="utf-8")
    (out / "kernel-metadata.json").write_text(json.dumps({
        "id": slug,
        "title": f"Chavezin Wan {key}",
        "code_file": "render.ipynb",
        "language": "python",
        "kernel_type": "notebook",
        "is_private": True,
        "enable_gpu": True,
        "enable_internet": True,
        "dataset_sources": [],
        "competition_sources": [],
        "kernel_sources": [],
        "model_sources": [],
        "machine_shape": "NvidiaTeslaT4",
    }), encoding="utf-8")
    return slug


def enqueue(reference, scenes, base, run):
    material = json.dumps(scenes, ensure_ascii=False).encode()
    key = hashlib.sha256(material).hexdigest()[:16]
    state = base / key
    base.mkdir(parents=True, exist_ok=True)
    try:
        state.mkdir()
    except FileExistsError:
        return key, "Já existe um registro para essas cenas. Consulte o status antes de qualquer novo envio."
    slug = prepare(reference, scenes, state / "notebook", key)
    (state / "receipt.json").write_text(json.dumps({
        "slug": slug, "expected": [item[0] for item in scenes], "state": "incerto",
    }), encoding="utf-8")
    argv = [sys.executable, "-m", "kaggle", "kernels", "push", "-p", str(state / "notebook"),
            "--accelerator", "NvidiaTeslaT4", "--timeout", str(RUN_TIMEOUT_SECONDS)]
    try:
        result = run(argv, timeout=45)
    except (OSError, subprocess.TimeoutExpired):
        job_state.record(state, "unknown")
        return key, "Envio incerto. Nenhum reenvio automático foi feito. Consulte o status."
    if result.returncode:
        job_state.record(state, "unknown")
        return key, "Kaggle não confirmou o envio. Consulte o status e o painel do Kaggle antes de qualquer nova tentativa."
    job_state.record(state, "queued")
    return key, "Envio aceito pelo Kaggle. Consulte o status para validar os arquivos quando a execução terminar."


@dataclass(frozen=True)
class RenderStatus:
    state: str
    message: str
    files: tuple[Path, ...] = ()


def verified_files(directory, expected, binary, run):
    found = {}
    for name in expected:
        direct = directory / name
        matches = [direct] if direct.is_file() else list(directory.rglob(name))
        if len(matches) != 1 or not matches[0].is_file() or matches[0].is_symlink():
            continue
        item = matches[0]
        probe = run([binary, "-v", "error", "-select_streams", "v:0", "-count_frames",
                     "-show_entries", "stream=codec_name,width,height,nb_read_frames,duration,avg_frame_rate",
                     "-of", "json", str(item)], timeout=18)
        try:
            stream = json.loads(probe.stdout)["streams"][0]
            rate, scale = map(int, stream["avg_frame_rate"].split("/"))
            valid = (not probe.returncode and stream["codec_name"] == "h264"
                     and stream["width"] == PRESET["width"] and stream["height"] == PRESET["height"]
                     and int(stream["nb_read_frames"]) == PRESET["frames"] and rate == PRESET["fps"] * scale
                     and scale > 0 and abs(float(stream["duration"]) - PRESET["frames"] / PRESET["fps"]) <= 0.05)
        except (ValueError, KeyError, IndexError, TypeError):
            valid = False
        if valid:
            found[name] = item
    return found


def inspect_job(base, key, run):
    if not re.fullmatch(r"[0-9a-f]{16}", key):
        raise ValueError("ID Wan inválido.")
    folder = base / key
    receipt = json.loads((folder / "receipt.json").read_text(encoding="utf-8"))
    slug = os.environ.get("KAGGLE_USERNAME", "your-kaggle-user") + "/chavezin-wan-" + key
    if receipt["slug"] != slug:
        raise ValueError("Registro não corresponde a um job do roteador.")
    expected = receipt.get("expected")
    if (not isinstance(expected, list) or not 1 <= len(expected) <= 2 or
            any(not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,37}\.mp4", name) for name in expected)
            or len(set(expected)) != len(expected)):
        raise ValueError("O recibo Wan não contém uma lista válida de vídeos.")
    output = folder / "saidas"
    binary = shutil.which("ffprobe")

    def saved(state, message, files=()):
        job_state.record(folder, state)
        return RenderStatus(state, message, tuple(files))

    def complete(found):
        return saved("complete", f"Vídeos H.264 validados (480 × 832, 33 quadros, 1,375 s). Arquivos em {output}",
                     (found[name] for name in expected))

    if binary and output.is_dir():
        cached = verified_files(output, expected, binary, run)
        if len(cached) == len(expected):
            return complete(cached)
    status = run([sys.executable, "-m", "kaggle", "kernels", "status", slug], timeout=12)
    result = job_state.remote_phase(status)
    if result == "UNKNOWN":
        return saved("unknown", "Status não confirmado pelo Kaggle. Consulte o mesmo ID novamente.")
    if result != "COMPLETE":
        if result in job_state.REMOTE_FAILURE:
            try:
                logs = run([sys.executable, "-m", "kaggle", "kernels", "logs", slug], timeout=12)
            except (OSError, subprocess.TimeoutExpired):
                logs = None
            if logs is None or logs.returncode:
                return saved("failed", f"Job {result}. O Kaggle não devolveu os logs ({slug}).")
            cause = "Falha de renderização registrada no Kaggle"
            if re.search(r"out.of.memory|cuda oom", logs.stdout, re.I):
                cause = "Os logs indicam memória insuficiente"
            elif re.search(r"accelerator.*unavailable|quota exceeded", logs.stdout, re.I):
                cause = "Os logs indicam indisponibilidade de GPU ou limite de cota"
            missing = [name for name in expected if f"DONE {name}" not in logs.stdout]
            suffix = f" Sem confirmação para {', '.join(missing)}." if missing else ""
            return saved("failed", f"Job {result}. {cause}.{suffix} Consulte {slug} antes de repetir.")
        return saved(result.lower(), f"Job {result}. Aguarde a conclusão no Kaggle.")
    if not binary:
        return saved("unverified", "O render terminou. O ffprobe está indisponível para validar os vídeos.")
    with tempfile.TemporaryDirectory(prefix="download-", dir=folder) as stage:
        download = run([sys.executable, "-m", "kaggle", "kernels", "output", slug, "-p", stage,
                        "--file-pattern", r"\.mp4$"], timeout=45)
        if download.returncode:
            return saved("download_pending", "O render terminou, mas a busca dos arquivos falhou. Consulte o mesmo ID.")
        found = verified_files(Path(stage), expected, binary, run)
        if len(found) != len(expected):
            missing = ", ".join(name for name in expected if name not in found)
            return saved("unverified", f"Arquivos ausentes ou fora do preset: {missing}.")
        output.mkdir(exist_ok=True)
        for name, file in found.items():
            file.replace(output / name)
        return complete({name: output / name for name in expected})


def check(base, key, run):
    return inspect_job(base, key, run).message
