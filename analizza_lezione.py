#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
analizza_lezione.py - Materiale di studio automatico da una videolezione di programmazione.

Uso:
    python analizza_lezione.py "C:\\percorso\\lezione.mp4" [opzioni]
    python analizza_lezione.py --coda coda.txt [opzioni]  (più video uno dopo l'altro, es. di notte)
    python analizza_lezione.py --installa         (scarica whisper.cpp per la scheda di impostazioni.ini + modelli)
    python analizza_lezione.py --test-ocr          (rifà il confronto rapidocr / easyocr)

Fasi (tutte riprendibili dopo un'interruzione):
    1. audio -> pezzi da 30 min -> whisper.cpp (GPU Vulkan/CUDA o CPU) -> trascrizione.txt / .srt
    2. frame "scene" (o a intervallo) -> frame/*.png
    3. OCR dei frame -> codice_estratto.txt, indice.csv
    4. lezione_unificata.md + README_analisi.md
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import difflib
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

try:  # la console di Windows non sempre è UTF-8
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE = Path(__file__).resolve().parent
WHISPER_DIR = BASE / "whisper_cpp"
MODELLI_DIR = WHISPER_DIR / "modelli"
GLOSSARIO = BASE / "glossario.txt"
SCELTA_OCR = BASE / "ocr_scelta.json"
BENCH_FILE = WHISPER_DIR / "benchmark.json"
IMPOSTAZIONI = BASE / "impostazioni.ini"

# Versioni collaudate insieme (il backend Vulkan di llama.cpp deve essere ABI-compatibile)
WHISPER_ZIP = "https://github.com/ggml-org/whisper.cpp/releases/download/b5907/whisper-bin-x64.zip"
WHISPER_BLAS_ZIP = "https://github.com/ggml-org/whisper.cpp/releases/download/b5907/whisper-blas-bin-x64.zip"
WHISPER_CUDA_ZIP = "https://github.com/ggml-org/whisper.cpp/releases/download/b5907/whisper-bin-win-cuda-12.4.0-x64.zip"
LLAMA_VULKAN_ZIP = "https://github.com/ggml-org/llama.cpp/releases/download/b13171/llama-b13171-bin-win-vulkan-x64.zip"
HF_MODELLI = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"
VAD_URL = "https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v5.1.2.bin"
# scelti col benchmark sul video di prova: large-v3-q5_0 è il più accurato e su GPU fa ~6x tempo reale;
# sulla CPU sarebbe troppo lento, quindi in ripiego si usa turbo (q8_0 è più veloce di q5_0 anche su CPU)
MODELLO_GPU = "large-v3-q5_0"
MODELLO_CPU = "large-v3-turbo-q8_0"

# frase di contesto passata a Whisper prima del glossario, nella lingua parlata nella lezione (--lingua)
CONTESTO = {
    "it": "Lezione universitaria di programmazione in C# e ASP.NET Core con Visual Studio. ",
    "en": "University lecture in English. ",
}
LINGUE = tuple(CONTESTO)

GLOSSARIO_INIZIALE = (
    "C#, ASP.NET Core, JWT, JwtBearer, SymmetricSecurityKey, ISigningKeyResolverService, "
    "IConfiguration, appsettings, user secrets, middleware, dependency injection, Entity Framework, "
    "DbContext, Azure Entra, OpenID Connect, OAuth, policy, claims, Postman, Swagger, OpenAPI, "
    "controller, DTO, FluentValidation\n"
)

# frasi "fantasma" tipiche di Whisper sui silenzi (italiano e inglese)
ALLUCINAZIONI = re.compile(
    r"(sottotitoli\s+(creati|a cura|realizzati)|amara\.org|qtss|iscriviti al canale"
    r"|thanks? (you )?for watching|subtitles by|please subscribe|like and subscribe)", re.I)


# ----------------------------------------------------------------------------- utilità
def msg(testo: str = "") -> None:
    print(testo, flush=True)


def hms(sec: float, sep: str = ":") -> str:
    sec = max(0, int(sec))
    return f"{sec // 3600:02d}{sep}{sec % 3600 // 60:02d}{sep}{sec % 60:02d}"


def hms_nome(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec // 3600:02d}h{sec % 3600 // 60:02d}m{sec % 60:02d}s"


def srt_tempo(ms: int) -> str:
    ms = max(0, int(ms))
    return f"{ms // 3600000:02d}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d},{ms % 1000:03d}"


def durata_testo(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{sec} s"
    if sec < 3600:
        return f"{sec // 60} min {sec % 60:02d} s"
    return f"{sec // 3600} h {sec % 3600 // 60:02d} min"


def scrivi_atomico(percorso: Path, testo: str, encoding: str = "utf-8") -> None:
    tmp = percorso.with_suffix(percorso.suffix + ".tmp")
    tmp.write_text(testo, encoding=encoding)
    os.replace(tmp, percorso)


def carica_json(p: Path, predefinito=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return predefinito


def salva_json(p: Path, dati) -> None:
    scrivi_atomico(p, json.dumps(dati, ensure_ascii=False, indent=2))


def scarica(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        msg(f"  già presente: {dest.name}")
        return
    msg(f"  scarico {url}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url) as r, open(tmp, "wb") as f:
        totale = int(r.headers.get("Content-Length") or 0)
        letti, ultimo = 0, 0.0
        while True:
            blocco = r.read(1 << 20)
            if not blocco:
                break
            f.write(blocco)
            letti += len(blocco)
            if totale and time.time() - ultimo > 2:
                ultimo = time.time()
                print(f"\r    {letti / totale:6.1%} di {totale / 1e6:.0f} MB", end="", flush=True)
    os.replace(tmp, dest)
    print(f"\r    completato ({dest.stat().st_size / 1e6:.0f} MB)            ", flush=True)


# ----------------------------------------------------------------------------- controlli
def trova_ffmpeg() -> tuple[str | None, str | None]:
    ff, fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if ff and fp:
        return ff, fp
    # winget installa Gyan.FFmpeg qui, ma il PATH si aggiorna solo nei nuovi terminali
    loc = os.environ.get("LOCALAPPDATA", "")
    for c in glob.glob(os.path.join(loc, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "*", "bin", "ffmpeg.exe")):
        p = Path(c).parent
        if (p / "ffprobe.exe").exists():
            return str(p / "ffmpeg.exe"), str(p / "ffprobe.exe")
    return None, None


# ----------------------------------------------------------------------------- impostazioni del PC
# scheda grafica -> backend di whisper.cpp (cartella in whisper_cpp/)
SCHEDE = {"amd": "vulkan", "intel": "vulkan", "nvidia": "cuda", "cpu": None}
MODELLO_IMPOSTAZIONI = """\
# Impostazioni di analizza_lezione.py per QUESTO PC (il file non va su GitHub: ognuno ha il suo).

[gpu]
# Scheda grafica che Whisper usa per la trascrizione:
#   amd    -> Radeon                  (backend Vulkan)
#   nvidia -> GeForce / RTX           (backend CUDA, il più veloce sulle NVIDIA)
#   intel  -> Intel Arc o integrata   (backend Vulkan)
#   cpu    -> nessuna GPU, solo il processore (molto più lento)
# Dopo averla cambiata lancia una volta:  python analizza_lezione.py --installa
scheda = {scheda}
"""
_impostazioni: dict | None = None


def rileva_scheda() -> str:
    """Indovina la scheda dal nome che riporta Windows (con più schede, la NVIDIA ha la precedenza)."""
    try:
        nomi = subprocess.run(["powershell", "-NoProfile", "-Command",
                               "(Get-CimInstance Win32_VideoController).Name"],
                              capture_output=True, text=True, timeout=30).stdout.lower()
    except Exception:
        nomi = ""
    for scheda, parole in (("nvidia", ("nvidia", "geforce", "quadro")), ("amd", ("radeon", "amd")),
                           ("intel", ("intel",))):
        if any(p in nomi for p in parole):
            return scheda
    return "cpu"


def impostazioni() -> dict:
    """Legge impostazioni.ini; la prima volta lo crea con la scheda rilevata."""
    global _impostazioni
    if _impostazioni is not None:
        return _impostazioni
    import configparser
    if not IMPOSTAZIONI.exists():
        scheda = rileva_scheda()
        IMPOSTAZIONI.write_text(MODELLO_IMPOSTAZIONI.format(scheda=scheda), encoding="utf-8")
        msg(f"Creato {IMPOSTAZIONI.name} con scheda = {scheda} (rilevata da Windows; modificabile).")
    cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    cp.read(IMPOSTAZIONI, encoding="utf-8-sig")
    scheda = cp.get("gpu", "scheda", fallback="").strip().lower()
    if scheda not in SCHEDE:
        msg(f"In {IMPOSTAZIONI} 'scheda' vale '{scheda}': deve essere una tra {', '.join(SCHEDE)}.")
        sys.exit(2)
    _impostazioni = {"scheda": scheda, "backend": SCHEDE[scheda]}
    return _impostazioni


def trova_whisper() -> dict:
    """Restituisce gli eseguibili disponibili: gpu (backend della scheda scelta) e cpu (blas o cpu)."""
    trovati = {}
    backend = impostazioni()["backend"]
    vk = WHISPER_DIR / "vulkan" / "whisper-cli.exe"
    cuda = next(iter(sorted((WHISPER_DIR / "cuda").rglob("whisper-cli.exe"))), None) \
        if (WHISPER_DIR / "cuda").exists() else None
    if backend == "vulkan" and vk.exists() and (vk.parent / "ggml-vulkan.dll").exists():
        trovati["gpu"] = vk
    elif backend == "cuda" and cuda:
        trovati["gpu"] = cuda
    for c in (WHISPER_DIR / "blas" / "Release" / "whisper-cli.exe",
              WHISPER_DIR / "cpu" / "Release" / "whisper-cli.exe", vk, cuda):
        if c and c.exists():
            trovati["cpu"] = c
            break
    return trovati


def controlla_ambiente(serve_whisper: bool = True) -> tuple[str, str, dict]:
    problemi = []
    ff, fp = trova_ffmpeg()
    if not ff:
        problemi.append(
            "ffmpeg non trovato. Installalo da PowerShell con:\n"
            "      winget install --id Gyan.FFmpeg\n"
            "    poi chiudi e riapri il terminale.")
    mancanti = []
    for modulo, pacchetto in (("numpy", "numpy"), ("cv2", "opencv-python-headless"), ("PIL", "pillow")):
        try:
            __import__(modulo)
        except ImportError:
            mancanti.append(pacchetto)
    if mancanti:
        problemi.append(
            "Mancano pacchetti Python: " + ", ".join(mancanti) + "\n"
            "    Attiva il venv e lancia:  pip install -r requirements.txt")
    wh = trova_whisper()
    if serve_whisper:
        if not wh:
            problemi.append(
                "whisper.cpp non trovato in " + str(WHISPER_DIR) + "\n"
                "    Lancia una volta:  python analizza_lezione.py --installa")
        imp = impostazioni()
        sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        driver = {"vulkan": ("vulkan-1.dll", "Vulkan", "AMD Adrenalin o Intel Arc"),
                  "cuda": ("nvcuda.dll", "CUDA", "NVIDIA GeForce/Studio")}.get(imp["backend"])
        if driver and not (sys32 / driver[0]).exists():
            msg(f"ATTENZIONE: {driver[0]} non trovato: il driver grafico non espone {driver[1]}.\n"
                f"  Installa/aggiorna il driver {driver[2]} dal sito del produttore. Intanto userò la CPU.")
            wh.pop("gpu", None)
        elif driver and wh and "gpu" not in wh:
            msg(f"NOTA: backend {driver[1]} per scheda '{imp['scheda']}' non installato: userò la CPU.\n"
                "  Per usare la GPU lancia una volta:  python analizza_lezione.py --installa")
    if problemi:
        msg("\nImpossibile continuare:\n")
        for p in problemi:
            msg("  - " + p)
        sys.exit(2)
    return ff, fp, wh


def installa_strumenti(modello: str) -> None:
    imp = impostazioni()
    msg(f"Installazione di whisper.cpp (binari ufficiali ggml-org) in {WHISPER_DIR}\n"
        f"Scheda in {IMPOSTAZIONI.name}: {imp['scheda']} -> backend GPU: {imp['backend'] or 'nessuno'}")
    WHISPER_DIR.mkdir(parents=True, exist_ok=True)
    zips = WHISPER_DIR / "_download"
    for url, nome, cartella in ((WHISPER_ZIP, "whisper-cpu.zip", "cpu"),
                                (WHISPER_BLAS_ZIP, "whisper-blas.zip", "blas")):
        scarica(url, zips / nome)
        with zipfile.ZipFile(zips / nome) as z:
            z.extractall(WHISPER_DIR / cartella)
    if imp["backend"] == "vulkan":
        # copia dei binari CPU + ggml-vulkan.dll ufficiale di llama.cpp
        scarica(LLAMA_VULKAN_ZIP, zips / "llama-vulkan.zip")
        vk = WHISPER_DIR / "vulkan"
        if vk.exists():
            shutil.rmtree(vk)
        shutil.copytree(WHISPER_DIR / "cpu" / "Release", vk)
        with zipfile.ZipFile(zips / "llama-vulkan.zip") as z:
            with z.open("ggml-vulkan.dll") as src, open(vk / "ggml-vulkan.dll", "wb") as dst:
                shutil.copyfileobj(src, dst)
    elif imp["backend"] == "cuda":
        # build ufficiale CUDA 12.4 (contiene già le DLL cudart/cublas: serve solo il driver NVIDIA)
        msg("Scarico la versione CUDA per NVIDIA (circa 740 MB)...")
        scarica(WHISPER_CUDA_ZIP, zips / "whisper-cuda.zip")
        cu = WHISPER_DIR / "cuda"
        if cu.exists():
            shutil.rmtree(cu)
        with zipfile.ZipFile(zips / "whisper-cuda.zip") as z:
            z.extractall(cu)
    for m in ([MODELLO_GPU, MODELLO_CPU] if modello == "auto" else [modello]):
        scarica(HF_MODELLI + f"ggml-{m}.bin", MODELLI_DIR / f"ggml-{m}.bin")
    scarica(VAD_URL, MODELLI_DIR / "ggml-silero-v5.1.2.bin")
    BENCH_FILE.unlink(missing_ok=True)
    msg("Installazione completata.")


# ----------------------------------------------------------------------------- ffmpeg
def ffprobe_info(fp: str, video: Path) -> dict:
    r = subprocess.run([fp, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(video)],
                       capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        msg("Errore: ffprobe non riesce a leggere il video:\n" + r.stderr)
        sys.exit(2)
    d = json.loads(r.stdout)
    v = next((s for s in d["streams"] if s.get("codec_type") == "video"), None)
    a = next((s for s in d["streams"] if s.get("codec_type") == "audio"), None)
    return {"durata": float(d["format"]["duration"]),
            "larghezza": int(v["width"]) if v else 0, "altezza": int(v["height"]) if v else 0,
            "ha_audio": a is not None, "ha_video": v is not None}


def durata_file(fp: str, f: Path) -> float:
    r = subprocess.run([fp, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)],
                       capture_output=True, text=True)
    return float(r.stdout.strip() or 0)


# ----------------------------------------------------------------------------- 1) TRASCRIZIONE
@dataclass
class Segmento:
    inizio: int  # ms
    fine: int
    testo: str


def leggi_glossario(lingua: str = "it") -> str:
    if not GLOSSARIO.exists():
        GLOSSARIO.write_text(GLOSSARIO_INIZIALE, encoding="utf-8")
        msg(f"Creato {GLOSSARIO.name} (modificabile).")
    # un termine per riga (o più termini separati da virgole sulla stessa riga): tutti uniti con ", "
    righe = [r.strip().rstrip(",") for r in GLOSSARIO.read_text(encoding="utf-8-sig").splitlines()]
    termini = ", ".join(r for r in righe if r and not r.startswith("#"))
    return CONTESTO[lingua] + termini


def modello_per(disp: str, args) -> Path:
    nome = args.modello if args.modello != "auto" else (MODELLO_GPU if disp == "gpu" else MODELLO_CPU)
    return MODELLI_DIR / f"ggml-{nome}.bin"


def esegui_whisper(exe: Path, modello: Path, wav: Path, base_out: Path, args, gpu: bool,
                   prompt: str, su_progresso=None, timeout: float | None = None,
                   senza_contesto: bool = False) -> tuple[int, str]:
    cmd = [str(exe), "-m", str(modello), "-f", str(wav), "-l", args.lingua, "-t", str(args.thread),
           "-bs", str(args.beam), "-oj", "-of", str(base_out), "-pp", "--prompt", prompt]
    if senza_contesto:  # non usa il testo appena trascritto come contesto (evita i loop), tiene il glossario
        cmd += ["-mc", "0", "--carry-initial-prompt"]
    vad = MODELLI_DIR / "ggml-silero-v5.1.2.bin"
    if args.vad and vad.exists():
        cmd += ["--vad", "-vm", str(vad)]
    if not gpu:
        cmd.append("-ng")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            cwd=str(exe.parent), text=True, encoding="utf-8", errors="replace")
    log = []
    timer = threading.Timer(timeout, proc.kill) if timeout else None
    if timer:
        timer.start()
    try:
        for riga in proc.stderr:
            log.append(riga)
            m = re.search(r"progress\s*=\s*(\d+)%", riga)
            if m and su_progresso:
                su_progresso(int(m.group(1)))
        proc.wait()
    except BaseException:  # Ctrl+C: non lasciare whisper-cli in esecuzione
        proc.kill()
        raise
    finally:
        if timer:
            timer.cancel()
    return proc.returncode, "".join(log[-200:])


def benchmark(wh: dict, audio: Path, ff: str, temp: Path, args, prompt: str) -> str:
    """Prova 1 minuto di audio su GPU e CPU, ciascuna col suo modello; restituisce 'gpu' o 'cpu'.
    Il risultato resta in cache (whisper_cpp/benchmark.json)."""
    if args.dispositivo != "auto":
        return args.dispositivo if args.dispositivo in wh else "cpu"
    if "gpu" not in wh:
        return "cpu"
    chiave = (f"{modello_per('gpu', args).name}|{modello_per('cpu', args).name}|{wh['gpu']}|{wh['cpu']}"
              f"|bs{args.beam}|t{args.thread}")
    dati = carica_json(BENCH_FILE, {})
    if dati.get("chiave") == chiave and not args.rifai_benchmark:
        msg(f"Benchmark già fatto: GPU {dati['gpu_s']} s, CPU {dati['cpu_s']} s -> uso {dati['scelta'].upper()}"
            "  (--rifai-benchmark per ripeterlo)")
        return dati["scelta"]
    msg(f"\nBenchmark: trascrivo 1 minuto di audio su GPU ({impostazioni()['scheda']}) e su CPU...")
    campione = temp / "benchmark_60s.wav"
    tot = durata_file(args._ffprobe, audio)
    inizio = min(300.0, max(0.0, tot / 2 - 30)) if tot > 120 else 0.0
    subprocess.run([ff, "-y", "-v", "error", "-ss", str(inizio), "-t", "60", "-i", str(audio),
                    "-c", "copy", str(campione)], check=True)
    risultati = {}
    for disp in ("gpu", "cpu"):
        modello = modello_per(disp, args)
        limite = max(90.0, risultati["gpu"] * 4) if "gpu" in risultati else None
        msg(f"  {disp.upper()} con {modello.name}...")
        t0 = time.time()
        rc, log = esegui_whisper(wh[disp], modello, campione, temp / f"bench_{disp}", args, disp == "gpu",
                                 prompt, timeout=limite)
        dt = time.time() - t0
        if limite and dt >= limite - 1:
            risultati[disp] = round(dt, 1)
            msg(f"  {disp.upper()}: oltre {limite:.0f} s, interrotto (molto più lenta)")
            continue
        # whisper.cpp scrive "whisper_backend_init_gpu: using Vulkan0 backend" (o CUDA0)
        usa_gpu = re.search(r"using (Vulkan|CUDA)", log) is not None
        if rc != 0 or (disp == "gpu" and not usa_gpu):
            motivo = "la GPU non è stata trovata" if not usa_gpu else f"errore {rc}"
            msg(f"  {disp.upper()}: non utilizzabile ({motivo})")
            if disp == "gpu":
                msg(f"  Suggerimento: controlla 'scheda' in {IMPOSTAZIONI.name} e aggiorna il driver grafico; "
                    "per ora uso la CPU.")
            continue
        risultati[disp] = round(dt, 1)
        msg(f"  {disp.upper()}: {dt:.1f} s per 60 s di audio")
    scelta = min(risultati, key=risultati.get) if risultati else "cpu"
    salva_json(BENCH_FILE, {"chiave": chiave, "gpu_s": risultati.get("gpu"), "cpu_s": risultati.get("cpu"),
                            "scelta": scelta, "data": time.strftime("%Y-%m-%d %H:%M")})
    msg(f"  -> scelgo {scelta.upper()}")
    return scelta


def leggi_json_whisper(p: Path, offset_ms: int) -> list[Segmento]:
    d = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    out = []
    for s in d.get("transcription", []):
        testo = s.get("text", "").strip()
        if not testo or ALLUCINAZIONI.search(testo):
            continue
        out.append(Segmento(s["offsets"]["from"] + offset_ms, s["offsets"]["to"] + offset_ms, testo))
    # rimuove i "loop" di ripetizione (stessa frase più di 2 volte di fila)
    pulito = []
    for s in out:
        if len(pulito) >= 2 and pulito[-1].testo == s.testo == pulito[-2].testo:
            continue
        pulito.append(s)
    return pulito


def inizio_loop(segs: list) -> float | None:
    """Secondi (relativi al pezzo) in cui Whisper entra in un loop: la stessa frase 3+ volte di fila
    per almeno 60 s. Da lì in poi il parlato vero non è stato trascritto."""
    i = 0
    while i < len(segs):
        j = i
        while j + 1 < len(segs) and segs[j + 1]["text"].strip() == segs[i]["text"].strip():
            j += 1
        if j - i >= 2 and segs[j]["offsets"]["to"] - segs[i]["offsets"]["from"] >= 60_000:
            return segs[i]["offsets"]["from"] / 1000
        i = j + 1
    return None


def ripara_loop(js: Path, wav: Path, ff: str, exe: Path, modello: Path, gpu: bool, args, prompt: str) -> int:
    """Se il pezzo contiene un loop, ritrascrive l'audio dal punto del loop in poi senza contesto
    e sostituisce la parte rovinata. Restituisce i secondi recuperati."""
    d = json.loads(js.read_text(encoding="utf-8", errors="replace"))
    if d.get("riparazione_fatta"):
        return 0
    recuperati = 0
    for _ in range(3):
        segs = d.get("transcription", [])
        t = inizio_loop(segs)
        if t is None:
            break
        coda = js.with_name(js.stem + "_coda.wav")
        subprocess.run([ff, "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(wav), "-c", "copy", str(coda)], check=True)
        base = js.with_name(js.stem + "_coda")
        rc, _ = esegui_whisper(exe, modello, coda, base, args, gpu, prompt, senza_contesto=True,
                               su_progresso=lambda pct: print(f"\r    ritrascrizione {pct:3d}%   ", end="", flush=True))
        print()
        nuovo = base.with_suffix(".json")
        if rc != 0 or not nuovo.exists():
            break
        ms = int(t * 1000)
        extra = json.loads(nuovo.read_text(encoding="utf-8", errors="replace")).get("transcription", [])
        for x in extra:
            x["offsets"] = {"from": x["offsets"]["from"] + ms, "to": x["offsets"]["to"] + ms}
        d["transcription"] = [x for x in segs if x["offsets"]["from"] < ms] + extra
        recuperati += (extra[-1]["offsets"]["to"] - ms) // 1000 if extra else 0
        coda.unlink(missing_ok=True)
        nuovo.unlink(missing_ok=True)
    d["riparazione_fatta"] = True
    tmp = js.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, js)
    return recuperati


def trascrivi(video: Path, out: Path, temp: Path, ff: str, fp: str, wh: dict, args, stato: dict) -> list[Segmento]:
    for disp in list(wh):
        if not modello_per(disp, args).exists():
            msg(f"ATTENZIONE: modello {modello_per(disp, args).name} non trovato in {MODELLI_DIR}: "
                f"non userò la {disp.upper()}.")
            wh.pop(disp)
    if not wh:
        msg("Nessun modello disponibile. Scaricali con:  python analizza_lezione.py --installa")
        sys.exit(2)
    if "cpu" not in wh:  # serve sempre un ripiego
        wh["cpu"] = wh["gpu"]
    prompt = leggi_glossario(args.lingua)
    audio = temp / "audio_16k.wav"
    if not stato.get("audio_ok") or not audio.exists():
        msg("\n[1/4] Estraggo l'audio (mono, 16 kHz)...")
        subprocess.run([ff, "-y", "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000",
                        "-c:a", "pcm_s16le", str(audio)], check=True)
        stato["audio_ok"] = True
        stato.pop("pezzi", None)
        salva_stato(temp, stato)
    pezzi_dir = temp / "pezzi"
    if not stato.get("pezzi"):
        if pezzi_dir.exists():
            shutil.rmtree(pezzi_dir)
        pezzi_dir.mkdir(parents=True)
        subprocess.run([ff, "-y", "-v", "error", "-i", str(audio), "-f", "segment",
                        "-segment_time", str(args.pezzo_minuti * 60), "-c", "copy",
                        str(pezzi_dir / "pezzo_%03d.wav")], check=True)
        pezzi, offset = [], 0.0
        for f in sorted(pezzi_dir.glob("pezzo_*.wav")):
            d = durata_file(fp, f)
            pezzi.append({"file": f.name, "offset": offset, "durata": d})
            offset += d
        stato["pezzi"] = pezzi
        stato["pezzo_minuti"] = args.pezzo_minuti
        salva_stato(temp, stato)
    pezzi = stato["pezzi"]
    msg(f"Audio diviso in {len(pezzi)} pezzi da {stato['pezzo_minuti']} min.")
    durata_audio, durata_video = sum(p["durata"] for p in pezzi), durata_file(fp, video)
    if durata_video - durata_audio > 60:
        msg(f"ATTENZIONE: l'audio estratto dura {durata_testo(durata_audio)}, il video {durata_testo(durata_video)}.\n"
            "  La traccia audio è probabilmente danneggiata (ffmpeg ha scartato dei pacchetti): la trascrizione\n"
            "  sarà incompleta e i tempi dopo il punto danneggiato potrebbero non corrispondere al video.")

    trasc_dir = temp / "trascrizioni"
    # le cache senza "lingua" sono di versioni precedenti, che trascrivevano solo in italiano
    if stato.get("lingua", "it") != args.lingua:
        if trasc_dir.exists() and any(trasc_dir.iterdir()):
            msg(f"La lingua è cambiata ({stato.get('lingua', 'it')} -> {args.lingua}): rifaccio la trascrizione.")
            shutil.rmtree(trasc_dir)
        stato["lingua"] = args.lingua
        salva_stato(temp, stato)
    trasc_dir.mkdir(exist_ok=True)
    da_fare = [p for p in pezzi if not (trasc_dir / (Path(p["file"]).stem + ".json")).exists()]
    if da_fare:
        disp = benchmark(wh, audio, ff, temp, args, prompt) if "gpu" in wh else "cpu"
        modello = modello_per(disp, args)
        stato["dispositivo"] = disp
        stato["modello"] = modello.stem.replace("ggml-", "")
        salva_stato(temp, stato)
        totale = sum(p["durata"] for p in da_fare)
        fatto, t_inizio = 0.0, time.time()
        msg(f"\nTrascrizione ({args.lingua}) con {disp.upper()} ({modello.name}), {len(da_fare)} pezzi da fare, "
            f"{durata_testo(totale)} di audio.")
        for i, p in enumerate(da_fare, 1):
            nome = Path(p["file"]).stem

            def progresso(pct, p=p, i=i):
                corrente = fatto + p["durata"] * pct / 100
                trascorso = time.time() - t_inizio
                eta = (totale - corrente) * trascorso / corrente if corrente > 0 else 0
                print(f"\r  pezzo {i}/{len(da_fare)}  {pct:3d}%  | totale {corrente / totale:6.1%}"
                      f"  | trascorso {hms(trascorso)}  | stima rimanente {hms(eta)}   ", end="", flush=True)

            progresso(0)
            base_tmp = trasc_dir / (nome + "_parziale")
            rc, log = esegui_whisper(wh[disp], modello, pezzi_dir / p["file"], base_tmp, args,
                                     disp == "gpu", prompt, progresso)
            if rc != 0 and disp == "gpu":
                msg(f"\n  La GPU ha dato errore ({rc}) sul pezzo {i}: riprovo sulla CPU.")
                rc, log = esegui_whisper(wh["cpu"], modello_per("cpu", args), pezzi_dir / p["file"],
                                         base_tmp, args, False, prompt, progresso)
            if rc != 0 or not base_tmp.with_suffix(".json").exists():
                msg("\nErrore di whisper.cpp:\n" + log[-2000:])
                sys.exit(3)
            os.replace(base_tmp.with_suffix(".json"), trasc_dir / (nome + ".json"))  # pezzo salvato
            progresso(100)
            fatto += p["durata"]
            print()
        msg(f"Trascrizione completata in {durata_testo(time.time() - t_inizio)}.")
    else:
        msg("Tutti i pezzi sono già trascritti: salto la trascrizione.")

    # controlla i loop di Whisper (anche nei pezzi trascritti con versioni precedenti dello script)
    disp = stato.get("dispositivo") if stato.get("dispositivo") in wh else ("gpu" if "gpu" in wh else "cpu")
    for p in pezzi:
        js = trasc_dir / (Path(p["file"]).stem + ".json")
        segs = json.loads(js.read_text(encoding="utf-8", errors="replace"))
        if segs.get("riparazione_fatta") or inizio_loop(segs.get("transcription", [])) is None:
            continue
        msg(f"  Pezzo {Path(p['file']).stem}: Whisper è andato in loop (frase ripetuta), ritrascrivo da quel punto...")
        rec = ripara_loop(js, pezzi_dir / p["file"], ff, wh[disp], modello_per(disp, args), disp == "gpu", args, prompt)
        msg(f"    recuperati {durata_testo(rec)} di parlato.")

    segmenti: list[Segmento] = []
    for p in pezzi:
        segmenti += leggi_json_whisper(trasc_dir / (Path(p["file"]).stem + ".json"), int(p["offset"] * 1000))
    scrivi_srt(segmenti, out / "trascrizione.srt")
    scrivi_atomico(out / "trascrizione.txt", testo_txt(paragrafi(segmenti, args.pausa_secondi)))
    msg(f"Scritti trascrizione.txt e trascrizione.srt ({len(segmenti)} segmenti).")
    return segmenti


def scrivi_srt(segmenti: list[Segmento], p: Path) -> None:
    blocchi = [f"{i}\n{srt_tempo(s.inizio)} --> {srt_tempo(s.fine)}\n{s.testo}\n"
               for i, s in enumerate(segmenti, 1)]
    scrivi_atomico(p, "\n".join(blocchi), encoding="utf-8-sig")


def paragrafi(segmenti: list[Segmento], pausa_s: float, max_s: float = 60) -> list[list[Segmento]]:
    """A capo dopo una pausa, oppure quando il paragrafo supera ~1 minuto (il VAD toglie molti silenzi:
    senza limite si avrebbero paragrafi di vari minuti e le schermate finirebbero lontane dal parlato)."""
    out, corrente, fine_prec = [], [], None
    for s in segmenti:
        if corrente and fine_prec is not None and (s.inizio - fine_prec >= pausa_s * 1000
                                                   or s.inizio - corrente[0].inizio >= max_s * 1000):
            out.append(corrente)
            corrente = []
        corrente.append(s)
        fine_prec = s.fine
    if corrente:
        out.append(corrente)
    return out


def testo_txt(pars: list[list[Segmento]]) -> str:
    """Un paragrafo per riga (a capo sulle pause lunghe) e un marcatore [hh:mm:ss] circa ogni minuto."""
    righe, ultimo = [], -10 ** 9
    for par in pars:
        pezzi = []
        for s in par:
            if s.inizio - ultimo >= 60000:
                pezzi.append(f"[{hms(s.inizio / 1000)}]")
                ultimo = s.inizio
            pezzi.append(s.testo)
        righe.append(" ".join(pezzi))
    return "\n".join(righe) + "\n"


# ----------------------------------------------------------------------------- 2) FRAME
def diff_frazione(a, b, soglia_pixel: int = 25) -> float:
    import numpy as np
    return float(np.mean(np.abs(a.astype(np.int16) - b.astype(np.int16)) > soglia_pixel))


@dataclass
class Candidato:
    t: float
    motivo: str  # scena / forzato / intervallo
    file: str = ""
    scartato: str = ""
    testo: str = ""
    conf: float = 0.0
    extra: dict = field(default_factory=dict)
    boxes: list = field(default_factory=list)  # riquadri OCR (x0, y0, x1, y1, testo, conf) in pixel del PNG
    dim: tuple = (0, 0)                        # larghezza, altezza del PNG
    codice: str = ""                           # testo della zona editor (se riconosciuta)
    altro: str = ""                            # resto dello schermo, senza l'interfaccia ripetuta


CELLA = 15  # lato in pixel delle celle della griglia sulla miniatura di analisi
SOGLIA_DINAMICA = 0.3  # cella "dinamica" se cambia in più del 30% dei campioni (finestra ~5 min)


def dimensioni_analisi(info: dict, crop) -> tuple[int, int]:
    w, h = (crop[2], crop[3]) if crop else (info["larghezza"], info["altezza"])
    aw = 480
    ah = max(2, int(round(aw * h / w / 2)) * 2)
    return aw, ah


def celle(maschera):
    """Frazione di pixel True in ogni cella CELLA x CELLA (i bordi avanzati vengono ignorati)."""
    gh, gw = maschera.shape[0] // CELLA, maschera.shape[1] // CELLA
    return maschera[:gh * CELLA, :gw * CELLA].reshape(gh, CELLA, gw, CELLA).mean(axis=(1, 3))


def espandi(celle_bool, forma):
    import numpy as np
    m = np.zeros(forma, bool)
    gh, gw = celle_bool.shape
    m[:gh * CELLA, :gw * CELLA] = np.repeat(np.repeat(celle_bool, CELLA, 0), CELLA, 1)
    return m


def dilata(c):
    """Allarga di una cella una maschera di celle (i bordi delle zone in movimento sfumano)."""
    import numpy as np
    p = np.pad(c, 1)
    return p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]


def cambiati(a, b, soglia_pixel: int = 25):
    import numpy as np
    return np.abs(a.astype(np.int16) - b.astype(np.int16)) > soglia_pixel


def punteggio_cambio(a, b, dinamiche) -> float:
    """Quota del TESTO cambiata tra due schermate (0..1), ignorando le zone dinamiche (webcam).
    Si divide per i pixel di primo piano: il codice occupa pochi pixel, quindi la semplice
    frazione di pixel cambiati sarebbe sempre piccola anche cambiando file."""
    import numpy as np
    statico = ~espandi(dinamiche, a.shape)
    ch = cambiati(a, b) & statico
    fondo_a, fondo_b = np.median(a[statico]), np.median(b[statico])
    primo_piano = ((np.abs(a.astype(np.int16) - fondo_a) > 40) | (np.abs(b.astype(np.int16) - fondo_b) > 40)) & statico
    den = int(primo_piano.sum())
    if den < 100:  # schermata quasi vuota: usa la frazione di pixel
        return float(ch.sum() / max(1, statico.sum()))
    return float(min(1.0, ch.sum() / den))


def analizza_scene(video: Path, info: dict, ff: str, args, temp: Path):
    """Legge il video a pochi fps in bassa risoluzione e trova le schermate rimaste ferme
    per almeno --stabile-secondi. Le celle che cambiano quasi sempre (webcam, video incorporati)
    vengono escluse automaticamente dal calcolo della stabilità."""
    import numpy as np
    cache = temp / "analisi_scene.npz"
    if cache.exists():
        d = np.load(cache)
        msg(f"Analisi delle scene già fatta ({len(d['tempi'])} schermate stabili).")
        return list(d["tempi"]), list(d["miniature"]), list(d["dinamiche"])
    aw, ah = dimensioni_analisi(info, args.ritaglia)
    fps = args.fps_analisi
    filtri = []
    if args.ritaglia:
        x, y, w, h = args.ritaglia
        filtri.append(f"crop={w}:{h}:{x}:{y}")
    filtri += [f"fps={fps}", f"scale={aw}:{ah}:flags=area", "format=gray"]
    dim = aw * ah
    finestra = max(1, int(fps * 300))  # memoria di ~5 minuti per riconoscere le zone dinamiche
    msg(f"\n[2/4] Analisi delle scene (campiono a {fps} fps)...")
    for hw in (["-hwaccel", "d3d11va"], []):  # prova la decodifica su GPU, poi CPU
        cmd = [ff, "-v", "error", *hw, "-i", str(video), "-map", "0:v:0", "-vf", ",".join(filtri),
               "-f", "rawvideo", "-pix_fmt", "gray", "-"]
        # stderr su file e non in una pipe: con un video danneggiato ffmpeg scrive migliaia di errori,
        # la pipe (letta solo alla fine) si riempie, ffmpeg si ferma e lo script resta bloccato per sempre
        log_ff = temp / "ffmpeg_scene.log"
        f_err = open(log_ff, "wb")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=f_err)
        tempi, miniature, dinamiche_l = [], [], []
        prec, rif, inizio_stabile, salvato_run = None, None, None, False
        attivita = None
        n, t0, ultimo_print = 0, time.time(), 0.0
        n_attesi = max(1, int(info["durata"] * fps))
        while True:
            buf = proc.stdout.read(dim)
            if len(buf) < dim:
                break
            img = np.frombuffer(buf, np.uint8).reshape(ah, aw)
            t = n / fps
            if prec is not None:
                cella_cambiata = celle(cambiati(img, prec)) > 0.02
                if attivita is None:
                    attivita = np.zeros(cella_cambiata.shape)
                alfa = max(1.0 / n, 1.0 / finestra)  # media progressiva, poi media mobile
                attivita = attivita * (1 - alfa) + cella_cambiata * alfa
            dinamiche = dilata(attivita > SOGLIA_DINAMICA) if attivita is not None and n > fps * 10 else None
            statico = ~espandi(dinamiche, img.shape) if dinamiche is not None else np.ones(img.shape, bool)
            # stabile = poco cambiato rispetto all'INIZIO del periodo fermo (così anche la
            # digitazione lenta, che cambia poco per volta, interrompe la stabilità)
            if rif is not None and (cambiati(img, rif) & statico).mean() <= args.soglia_stabilita:
                if not salvato_run and t - inizio_stabile >= args.stabile_secondi:
                    tempi.append(t)          # lo schermo è fermo da N secondi: candidato
                    miniature.append(img.copy())
                    dinamiche_l.append(dinamiche.copy() if dinamiche is not None
                                       else np.zeros((ah // CELLA, aw // CELLA), bool))
                    salvato_run = True
            else:
                rif, inizio_stabile, salvato_run = img.copy(), t, False
            prec = img
            n += 1
            if time.time() - ultimo_print > 2:
                ultimo_print = time.time()
                el = time.time() - t0
                eta = (n_attesi - n) * el / n if n else 0
                print(f"\r  {min(n / n_attesi, 1):6.1%}  ({hms(t)} di {hms(info['durata'])})"
                      f"  stabili: {len(tempi)}  stima rimanente {hms(eta)}   ", end="", flush=True)
        proc.wait()
        f_err.close()
        err = log_ff.read_text(encoding="utf-8", errors="replace")[-4000:]
        if proc.returncode == 0 and n > 0:
            break
        if hw:
            msg("\n  Decodifica hardware non disponibile, riprovo sulla CPU...")
        else:
            msg("Errore ffmpeg durante l'analisi:\n" + err)
            sys.exit(3)
    print(f"\r  100.0%  schermate stabili trovate: {len(tempi)}                              ")
    if attivita is not None and (attivita > SOGLIA_DINAMICA).any():
        quota = dilata(attivita > SOGLIA_DINAMICA).mean()
        msg(f"  Zone sempre in movimento (es. webcam) escluse: {quota:.1%} dello schermo"
            " (con --ritaglia puoi escluderle esplicitamente).")
    vuoto_m = np.zeros((0, ah, aw), np.uint8)
    vuoto_d = np.zeros((0, ah // CELLA, aw // CELLA), bool)
    np.savez_compressed(cache, tempi=np.array(tempi, dtype=float),
                        miniature=np.array(miniature) if miniature else vuoto_m,
                        dinamiche=np.array(dinamiche_l) if dinamiche_l else vuoto_d)
    return tempi, miniature, dinamiche_l


def seleziona_scene(miniature, dinamiche, soglia: float) -> list[int]:
    scelti, rif = [], None
    for i, m in enumerate(miniature):
        if rif is None or punteggio_cambio(m, miniature[rif], dinamiche[i] | dinamiche[rif]) > soglia:
            scelti.append(i)
            rif = i
    return scelti


def scegli_tempi(video_info: dict, args, temp: Path, ff: str, stato: dict) -> list[Candidato]:
    durata = video_info["durata"]
    if args.modo == "intervallo":
        passo = args.intervallo_secondi
        return [Candidato(t, "intervallo") for t in frange(min(passo / 2, durata / 2), durata, passo)]
    tempi, miniature, dinamiche = analizza_scene(Path(args.video), video_info, ff, args, temp)
    # adatta la soglia: parte da --soglia e la alza se i frame sono troppi, la abbassa se pochissimi
    soglia, direzione = args.soglia, 0
    minimo = max(1, int(durata / 60 / 4))  # almeno ~1 frame ogni 4 minuti, se possibile
    for _ in range(15):
        n = len(seleziona_scene(miniature, dinamiche, soglia))
        if n > args.max * 1.2 and direzione >= 0:
            soglia, direzione = soglia * 1.3, 1
        elif n < minimo and soglia > 0.01 and direzione <= 0:
            soglia, direzione = soglia / 1.3, -1
        else:
            break
    soglia = min(soglia, 0.9)
    indici = seleziona_scene(miniature, dinamiche, soglia)
    stato["soglia_usata"] = round(soglia, 4)
    msg(f"Soglia di cambiamento: {args.soglia} -> {soglia:.4f}; schermate significative: {len(indici)}")
    cand = [Candidato(float(tempi[i]), "scena") for i in indici]
    # regola dei 5 minuti: se per troppo tempo non è stato salvato nulla, salva comunque un frame
    forzati, ultimo = [], 0.0
    tutti_tempi = sorted(c.t for c in cand) + [durata]
    for t_succ in tutti_tempi:
        while t_succ - ultimo > args.forza_ogni_secondi:
            obiettivo = ultimo + args.forza_ogni_secondi
            vicini = [t for t in tempi if ultimo + 30 < t <= obiettivo]  # preferisci una schermata stabile
            t_f = float(max(vicini)) if vicini else obiettivo
            if t_f >= durata - 1:
                break
            forzati.append(Candidato(t_f, "forzato"))
            ultimo = t_f
        ultimo = max(ultimo, t_succ)
    if forzati:
        msg(f"Aggiunti {len(forzati)} frame per la regola 'nessun salvataggio da {args.forza_ogni_secondi:.0f} s'.")
    return sorted(cand + forzati, key=lambda c: c.t)


def frange(a, b, passo):
    t = a
    while t < b:
        yield t
        t += passo


def estrai_png(ff: str, video: Path, t: float, dest: Path, crop) -> bool:
    if dest.exists() and dest.stat().st_size > 0:
        return True
    cmd = [ff, "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1"]
    if crop:
        x, y, w, h = crop
        cmd += ["-vf", f"crop={w}:{h}:{x}:{y}"]
    tmp = dest.with_name("tmp_" + dest.name)
    r = subprocess.run(cmd + [str(tmp)], capture_output=True)
    if r.returncode != 0 or not tmp.exists():
        return False
    os.replace(tmp, dest)
    return True


def qualita_frame(png: Path) -> tuple[float, float, float]:
    import cv2
    img = cv2.imread(str(png), cv2.IMREAD_GRAYSCALE)
    return float(img.mean()), float(img.std()), float(cv2.Laplacian(img, cv2.CV_64F).var())


def distribuisci(cand: list[Candidato], n: int) -> list[Candidato]:
    """Sceglie n candidati distribuiti uniformemente nel tempo."""
    if len(cand) <= n:
        return cand
    t0, t1 = cand[0].t, cand[-1].t
    liberi = list(range(len(cand)))
    scelti = []
    for k in range(n):
        obiettivo = t0 + (t1 - t0) * k / max(1, n - 1)
        j = min(liberi, key=lambda i: abs(cand[i].t - obiettivo))
        liberi.remove(j)
        scelti.append(j)
    return [cand[i] for i in sorted(scelti)]


# ----------------------------------------------------------------------------- 3) OCR
class MotoreOCR:
    def __init__(self, nome: str, scala: float):
        self.nome, self.scala = nome, scala
        if nome == "rapidocr":
            from rapidocr_onnxruntime import RapidOCR
            # max_side_len alto: altrimenti rapidocr riduce a 2000 px e annulla l'ingrandimento 2x;
            # soglie basse per non perdere graffe e simboli isolati; niente classificatore di rotazione
            self._m = RapidOCR(max_side_len=4000, det_limit_side_len=1280, use_cls=False,
                               text_score=0.3, det_box_thresh=0.3)
        elif nome == "easyocr":
            import easyocr
            self._m = easyocr.Reader(["en", "it"], gpu=False, verbose=False)
        else:
            raise ValueError(nome)

    @staticmethod
    def preelabora(img_bgr_o_gray, scala: float):
        import cv2
        img = img_bgr_o_gray
        if img.ndim == 3:
            img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        if scala != 1:
            img = cv2.resize(img, None, fx=scala, fy=scala, interpolation=cv2.INTER_CUBIC)
        if img.mean() < 110:  # tema scuro di Visual Studio: testo chiaro su fondo scuro -> inverti
            img = 255 - img
        return img

    def leggi_riquadri(self, percorso: Path) -> tuple[list, tuple]:
        """Riquadri OCR (x0, y0, x1, y1, testo, conf) in pixel dell'immagine originale."""
        import cv2
        orig = cv2.imread(str(percorso))
        img = self.preelabora(orig, self.scala)
        boxes = []  # (x0, y0, x1, y1, testo, conf)
        if self.nome == "rapidocr":
            ris, _ = self._m(img)
            for box, testo, conf in ris or []:
                xs, ys = [p[0] for p in box], [p[1] for p in box]
                boxes.append((min(xs), min(ys), max(xs), max(ys), testo, float(conf)))
        else:
            for box, testo, conf in self._m.readtext(img):
                xs, ys = [p[0] for p in box], [p[1] for p in box]
                boxes.append((min(xs), min(ys), max(xs), max(ys), testo, float(conf)))
        k = 1 / self.scala
        boxes = [(round(b[0] * k, 1), round(b[1] * k, 1), round(b[2] * k, 1), round(b[3] * k, 1),
                  pulisci_testo_ocr(b[4]), round(b[5], 4)) for b in boxes]
        return [b for b in boxes if b[4].strip()], (orig.shape[1], orig.shape[0])

    def leggi(self, percorso: Path) -> tuple[str, float]:
        boxes, _ = self.leggi_riquadri(percorso)
        return ricostruisci_righe(boxes)


# il modello di rapidocr è cinese+inglese: a volte scambia simboli del codice per ideogrammi
SCAMBI_CJK = {"了": "}", "丁": "T", "口": "0", "一": "-", "二": "=", "卜": "}"}
CJK = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff]")


def pulisci_testo_ocr(t: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKC", t)  # caratteri a larghezza piena -> ASCII
    t = "".join(SCAMBI_CJK.get(ch, ch) for ch in t)
    return CJK.sub("", t)


def ricostruisci_righe(boxes) -> tuple[str, float]:
    """Raggruppa i riquadri OCR in righe e stima l'indentazione (utile per il codice)."""
    boxes = [(b[0], b[1], b[2], b[3], pulisci_testo_ocr(b[4]), b[5]) for b in boxes]
    boxes = [b for b in boxes if b[4].strip()]
    if not boxes:
        return "", 0.0
    altezze = sorted(b[3] - b[1] for b in boxes)
    h_med = altezze[len(altezze) // 2] or 1
    larg_car = sorted((b[2] - b[0]) / max(1, len(b[4])) for b in boxes)
    cw = larg_car[len(larg_car) // 2] or 1
    x_min = min(b[0] for b in boxes)
    righe: list[list] = []
    for b in sorted(boxes, key=lambda b: (b[1] + b[3]) / 2):
        yc = (b[1] + b[3]) / 2
        if righe and abs(righe[-1][0] - yc) < h_med * 0.5:
            righe[-1][1].append(b)
        else:
            righe.append([yc, [b]])
    testo_righe = []
    for _, bs in righe:
        bs.sort(key=lambda b: b[0])
        s = " " * int(round((bs[0][0] - x_min) / cw))
        fine_prec = None
        for b in bs:
            if fine_prec is not None:
                s += " " * max(1, min(4, int(round((b[0] - fine_prec) / cw))))  # max 4 spazi interni
            s += b[4]
            fine_prec = b[2]
        testo_righe.append(s.rstrip())
    tot = sum(len(b[4]) for b in boxes)
    conf = sum(b[5] * len(b[4]) for b in boxes) / tot
    return "\n".join(testo_righe), conf


# ----------------------------------------------------------------------------- struttura della schermata
# Tutto qui è indipendente dall'impaginazione del video: niente coordinate fisse, solo regole generali.
NUM_INIZIALE = re.compile(r"^(\d{1,4})\s+(\S.*)$")


def misure(boxes) -> tuple[float, float]:
    """Altezza tipica di una riga e larghezza tipica di un carattere."""
    alt = sorted(b[3] - b[1] for b in boxes)
    cws = sorted((b[2] - b[0]) / max(1, len(b[4])) for b in boxes)
    return (alt[len(alt) // 2] or 1), (cws[len(cws) // 2] or 1)


def separa_numeri(boxes) -> list:
    """Se l'OCR ha unito numero di riga e codice ("12 var x"), li divide in due riquadri."""
    out = []
    for b in boxes:
        m = NUM_INIZIALE.match(b[4])
        if m:
            cwb = (b[2] - b[0]) / max(1, len(b[4]))
            out.append((b[0], b[1], b[0] + cwb * len(m.group(1)), b[3], m.group(1), b[5]))
            out.append((b[2] - cwb * len(m.group(2)), b[1], b[2], b[3], m.group(2), b[5]))
        else:
            out.append(tuple(b))
    return out


def colonna_numeri(boxes, h, cw):
    """Cerca la colonna dei numeri di riga: numeri allineati a destra che crescono dall'alto in basso."""
    nums = sorted((b for b in boxes if b[4].isdigit() and len(b[4]) <= 4), key=lambda b: b[2])
    gruppi = []
    for b in nums:
        if gruppi and b[2] - gruppi[-1][-1][2] <= 1.5 * cw:
            gruppi[-1].append(b)
        else:
            gruppi.append([b])
    migliore = None
    for g in gruppi:
        if len(g) < 4:
            continue
        g = sorted(g, key=lambda b: b[1])
        v = [int(b[4]) for b in g]
        crescenti = sum(1 for a, z in zip(v, v[1:]) if z > a) / (len(v) - 1)
        if crescenti >= 0.7 and (migliore is None or len(g) > len(migliore)):
            migliore = g
    return migliore


def zona_codice(boxes, h, cw):
    """Separa la zona dell'editor (numeri di riga + codice alla loro destra) dal resto dello schermo.
    Restituisce (riquadri_codice o None, riquadri_restanti)."""
    col = colonna_numeri(boxes, h, cw)
    if not col:
        return None, boxes
    x_col = max(b[2] for b in col)
    y0, y1 = min(b[1] for b in col) - 0.5 * h, max(b[3] for b in col) + 0.5 * h
    in_col = set(map(id, col))
    vicini = [b for b in boxes if id(b) not in in_col and y0 <= (b[1] + b[3]) / 2 <= y1 and b[0] >= x_col - cw]
    if not vicini:
        return None, boxes
    # bordo destro dell'editor: la prima fascia verticale vuota larga almeno 6 caratteri
    intervalli = sorted((b[0], b[2]) for b in vicini)
    fine, bordo = intervalli[0][1], None
    for a, z in intervalli[1:]:
        if a - fine >= 6 * cw:
            bordo = a
            break
        fine = max(fine, z)
    codice = [b for b in vicini if bordo is None or b[0] < bordo]
    in_codice = set(map(id, codice)) | in_col
    return (col, codice), [b for b in boxes if id(b) not in in_codice]


def ricostruisci_codice(col, codice) -> tuple[str, float]:
    """Righe del codice: numero di riga allineato a destra + indentazione misurata dall'inizio
    del codice (non dal numero, altrimenti la compressione degli spazi la cancellerebbe)."""
    tutti = col + codice
    if not codice:
        return ricostruisci_righe(tutti)
    h, cw = misure(codice)
    x0 = min(b[0] for b in codice)
    in_col = set(map(id, col))
    righe: list[list] = []
    for b in sorted(tutti, key=lambda b: (b[1] + b[3]) / 2):
        yc = (b[1] + b[3]) / 2
        if righe and abs(righe[-1][0] - yc) < h * 0.5:
            righe[-1][1].append(b)
        else:
            righe.append([yc, [b]])
    out = []
    for _, bs in righe:
        num = " ".join(b[4] for b in bs if id(b) in in_col)
        testo, _ = ricostruisci_righe([b for b in bs if id(b) not in in_col]) if any(
            id(b) not in in_col for b in bs) else ("", 0)
        if testo:
            primo = min(b[0] for b in bs if id(b) not in in_col)
            testo = " " * max(0, int(round((primo - x0) / cw))) + testo.lstrip()
        out.append((f"{num:>4}  " + testo).rstrip())
    conf = ricostruisci_righe(tutti)[1]
    return "\n".join(out), conf


def zone(boxes, h, cw) -> list[list]:
    """Raggruppa i riquadri in zone (pannelli, finestre): vicini sulla stessa riga o impilati."""
    n = len(boxes)
    padre = list(range(n))

    def trova(i):
        while padre[i] != i:
            padre[i] = padre[padre[i]]
            i = padre[i]
        return i

    for i in range(n):
        a = boxes[i]
        for j in range(i + 1, n):
            b = boxes[j]
            dy = abs((a[1] + a[3]) - (b[1] + b[3])) / 2
            gap = max(0.0, max(a[0], b[0]) - min(a[2], b[2]))
            if (dy < 0.5 * h and gap < 2.5 * cw) or (dy < 2.6 * h and gap < cw):
                padre[trova(i)] = trova(j)
    gruppi: dict = {}
    for i in range(n):
        gruppi.setdefault(trova(i), []).append(boxes[i])
    return sorted(gruppi.values(), key=lambda g: (round(min(b[1] for b in g) / (2 * h)), min(b[0] for b in g)))


def chiave_riquadro(b, dim) -> tuple:
    w, h = dim if dim[0] else (1920, 1080)
    return (re.sub(r"\s+", "", b[4].lower()), round((b[0] + b[2]) / 2 / w * 40), round((b[1] + b[3]) / 2 / h * 40))


def struttura_schermate(cands: list[Candidato]) -> None:
    """Per ogni frame: zona codice (se c'è la colonna dei numeri di riga) e resto dello schermo.
    Il testo che compare nella stessa posizione in almeno metà dei frame (menu, barre, pannelli)
    resta solo la prima volta. Il codice non viene mai sfoltito."""
    from collections import Counter
    analisi, conta = [], Counter()
    for c in cands:
        bx = separa_numeri([b for b in c.boxes if b[4].strip()])
        if not bx:
            analisi.append(None)
            continue
        h, cw = misure(bx)
        cod, resto = zona_codice(bx, h, cw)
        analisi.append((cod, resto, h, cw))
        conta.update(set(chiave_riquadro(b, c.dim) for b in resto))
    ripetuti = {k for k, v in conta.items() if v >= max(3, 0.5 * len(cands))}
    visti, prec = set(), set()
    for c, a in zip(cands, analisi):
        if a is None:
            c.codice, c.altro, c.testo, c.conf = "", "", "", 0.0
            prec = set()
            continue
        cod, resto, h, cw = a
        chiavi = [chiave_riquadro(b, c.dim) for b in resto]
        tenuti = []
        for b, k in zip(resto, chiavi):
            if k in ripetuti and k in visti:
                continue
            if cod and k in prec:  # col codice, del contorno conta solo cosa è cambiato
                continue
            visti.add(k)
            tenuti.append(b)
        prec = set(chiavi)
        c.codice, conf_cod = ricostruisci_codice(*cod) if cod else ("", 0.0)
        zs = [ricostruisci_righe(z)[0] for z in zone(tenuti, h, cw)] if tenuti else []
        if cod:  # col codice, il resto è contorno: una riga per zona
            c.altro = "\n".join(" · ".join(r.strip() for r in z.splitlines() if r.strip()) for z in zs)
            c.conf = conf_cod
            c.testo = c.codice
        else:    # niente editor (browser, slide, terminale): il testo per zone È il contenuto
            c.altro = "\n\n".join(zs)
            tutto = [ricostruisci_righe(z)[0] for z in zone(resto, h, cw)]
            c.testo = "\n\n".join(tutto)
            c.conf = ricostruisci_righe(resto)[1]


def immagini_test_ocr(cartella: Path) -> list[tuple[Path, str]]:
    """Genera 3 schermate di codice C# (tema scuro, chiaro, font piccolo) con testo noto."""
    from PIL import Image, ImageDraw, ImageFont
    codici = [
        'var key = builder.Configuration["Jwt:Key"];\nbuilder.Services.AddAuthentication(JwtBearerDefaults.AuthenticationScheme)\n'
        '    .AddJwtBearer(options =>\n    {\n        options.TokenValidationParameters = new TokenValidationParameters\n'
        '        {\n            IssuerSigningKey = new SymmetricSecurityKey(Encoding.UTF8.GetBytes(key!))\n        };\n    });',
        '[ApiController]\n[Route("api/[controller]")]\npublic class StudentiController : ControllerBase\n{\n'
        '    private readonly AppDbContext _db;\n    public StudentiController(AppDbContext db) => _db = db;\n\n'
        '    [HttpGet("{id:int}")]\n    [Authorize(Policy = "SoloDocenti")]\n    public async Task<IActionResult> Get(int id)\n'
        '        => Ok(await _db.Studenti.FindAsync(id));\n}',
        'public class LoginDtoValidator : AbstractValidator<LoginDto>\n{\n    public LoginDtoValidator()\n    {\n'
        '        RuleFor(x => x.Email).NotEmpty().EmailAddress();\n        RuleFor(x => x.Password).MinimumLength(8);\n    }\n}',
    ]
    stili = [((30, 30, 30), (220, 220, 220), 22), ((255, 255, 255), (20, 20, 20), 20), ((30, 30, 30), (200, 200, 200), 15)]
    out = []
    cartella.mkdir(parents=True, exist_ok=True)
    for i, (codice, (bg, fg, dim)) in enumerate(zip(codici, stili)):
        try:
            f = ImageFont.truetype("consola.ttf", dim)
        except OSError:
            f = ImageFont.load_default()
        img = Image.new("RGB", (1600, 900), bg)
        d = ImageDraw.Draw(img)
        y = 40
        for riga in codice.split("\n"):
            d.text((60, y), riga, font=f, fill=fg)
            y += int(dim * 1.4)
        p = cartella / f"test_ocr_{i + 1}.png"
        img.save(p)
        out.append((p, codice))
    return out


def normalizza(s: str) -> str:
    return re.sub(r"\s+", "", s)


def confronta_ocr(scala: float, frame_reali: list[Path] | None = None) -> str:
    msg("\nConfronto OCR (rapidocr-onnxruntime vs easyocr) su 3 immagini di codice C# con testo noto...")
    immagini = immagini_test_ocr(BASE / "test_ocr")
    risultati = {}
    for nome in ("rapidocr", "easyocr"):
        try:
            t0 = time.time()
            m = MotoreOCR(nome, scala)
            punteggi = []
            for p, vero in immagini:
                testo, _ = m.leggi(p)
                punteggi.append(difflib.SequenceMatcher(None, normalizza(vero), normalizza(testo)).ratio())
            dt = (time.time() - t0) / len(immagini)
            acc = sum(punteggi) / len(punteggi)
            risultati[nome] = {"accuratezza": round(acc, 4), "secondi_per_immagine": round(dt, 2),
                               "dettaglio": [round(x, 4) for x in punteggi]}
            msg(f"  {nome:9s}: accuratezza caratteri {acc:.1%}  ({dt:.1f} s/immagine)")
        except Exception as e:  # pacchetto non installato o errore del modello
            msg(f"  {nome:9s}: non disponibile ({e.__class__.__name__}: {e})")
    if not risultati:
        msg("Nessun motore OCR disponibile: pip install rapidocr-onnxruntime")
        sys.exit(2)
    scelto = max(risultati, key=lambda k: (risultati[k]["accuratezza"], -risultati[k]["secondi_per_immagine"]))
    salva_json(SCELTA_OCR, {"scelto": scelto, "scala": scala, "risultati": risultati,
                            "data": time.strftime("%Y-%m-%d %H:%M")})
    msg(f"  -> uso {scelto}")
    return scelto


def motore_ocr(args) -> str:
    if args.ocr != "auto":
        return args.ocr
    d = carica_json(SCELTA_OCR)
    if d and d.get("scala") == args.scala_ocr:
        return d["scelto"]
    return confronta_ocr(args.scala_ocr)


def elabora_frame(video: Path, info: dict, out: Path, temp: Path, ff: str, args, stato: dict) -> list[Candidato]:
    import numpy as np
    import cv2
    cand = scegli_tempi(info, args, temp, ff, stato)
    stato["candidati_iniziali"] = len(cand)
    # se sono molto più del limite riduci già ora (l'OCR costa), lasciando margine per gli scarti
    if len(cand) > args.max * 1.5:
        cand = distribuisci(cand, int(args.max * 1.5))
    cdir = temp / "candidati"
    cdir.mkdir(exist_ok=True)
    msg(f"\nEstraggo {len(cand)} frame candidati a piena risoluzione...")
    for i, c in enumerate(cand, 1):
        c.file = f"c_{int(c.t * 1000):010d}.png"
        if not estrai_png(ff, video, c.t, cdir / c.file, args.ritaglia):
            c.scartato = "estrazione fallita"
        print(f"\r  {i}/{len(cand)}", end="", flush=True)
    print()
    # scarta neri, sfocati e quasi identici (pixel) al precedente
    prec = None
    for c in cand:
        if c.scartato:
            continue
        media, dev, nitidezza = qualita_frame(cdir / c.file)
        c.extra.update(media=round(media, 1), nitidezza=round(nitidezza, 1))
        if media < 15 and dev < 10:
            c.scartato = "quasi nero"
            continue
        if nitidezza < args.soglia_sfocatura:
            c.scartato = "sfocato"
            continue
        img = cv2.resize(cv2.imread(str(cdir / c.file), cv2.IMREAD_GRAYSCALE), (480, 270), interpolation=cv2.INTER_AREA)
        nessuna = np.zeros((270 // CELLA, 480 // CELLA), bool)
        if prec is not None and punteggio_cambio(img, prec, nessuna) < 0.01:  # < 1% del testo cambiato
            c.scartato = "identico al precedente (pixel)"
            continue
        prec = img
    # OCR (CPU) con cache per frame -> riprendibile
    nome_motore = motore_ocr(args)
    ocr_dir = temp / "ocr"
    ocr_dir.mkdir(exist_ok=True)
    validi = [c for c in cand if not c.scartato]
    msg(f"\n[3/4] OCR con {nome_motore} su {len(validi)} frame (CPU)...")
    motore, t0 = None, time.time()
    for i, c in enumerate(validi, 1):
        cache = ocr_dir / (c.file + ".json")
        d = carica_json(cache)
        if d is None or d.get("motore") != nome_motore or d.get("versione") != 2:
            if motore is None:
                motore = MotoreOCR(nome_motore, args.scala_ocr)
            boxes, dim = motore.leggi_riquadri(cdir / c.file)
            d = {"motore": nome_motore, "versione": 2, "dim": dim, "boxes": boxes}
            salva_json(cache, d)
        c.boxes, c.dim = [tuple(b) for b in d["boxes"]], tuple(d["dim"])
        el = time.time() - t0
        print(f"\r  {i}/{len(validi)}  stima rimanente {hms(el / i * (len(validi) - i))}   ", end="", flush=True)
    print()
    struttura_schermate(validi)
    # scarta i frame il cui testo è quasi identico al precedente
    prec_testo = None
    for c in validi:
        if prec_testo is not None and c.testo and \
                difflib.SequenceMatcher(None, prec_testo, c.testo).ratio() >= 0.98:
            c.scartato = "testo identico al precedente"
            continue
        prec_testo = c.testo
    finali = [c for c in cand if not c.scartato]
    if len(finali) > args.max:
        msg(f"{len(finali)} frame superano il limite di {args.max}: ne scelgo {args.max} distribuiti nel tempo.")
        tenuti = set(id(c) for c in distribuisci(finali, args.max))
        for c in finali:
            if id(c) not in tenuti:
                c.scartato = "oltre il limite --max"
        finali = [c for c in finali if not c.scartato]
    struttura_schermate(finali)  # la "prima occorrenza" dell'interfaccia deve cadere su un frame tenuto
    # copia definitiva in frame/ con il nome richiesto
    fdir = out / "frame"
    if fdir.exists():
        shutil.rmtree(fdir)
    fdir.mkdir()
    for n, c in enumerate(finali, 1):
        nome = f"frame_{n:04d}_{hms_nome(c.t)}.png"
        shutil.copy2(cdir / c.file, fdir / nome)
        c.extra["nome"] = nome
    stato["scarti"] = {}
    for c in cand:
        if c.scartato:
            stato["scarti"][c.scartato] = stato["scarti"].get(c.scartato, 0) + 1
    stato["motore_ocr"] = nome_motore
    return finali


def scrivi_ocr(finali: list[Candidato], out: Path, args) -> None:
    """codice_estratto.txt e indice.csv. Il confronto col frame precedente (righe +/-) si fa sulla
    zona del codice quando c'è, altrimenti su tutto il testo dello schermo."""
    blocchi, prec = [], None
    with open(out / "indice.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["file", "tempo", "confidenza", "incerto"])
        for c in finali:
            incerto = c.conf < args.soglia_confidenza or not (c.codice or c.altro).strip()
            c.extra["incerto"] = incerto
            w.writerow([c.extra["nome"], hms(c.t), f"{c.conf:.2f}".replace(".", ","), "sì" if incerto else "no"])
            intest = f"=== {c.extra['nome']} | {hms(c.t)} | confidenza {c.conf:.2f} ==="
            if incerto:
                intest += " [OCR INCERTO]"
            if c.motivo == "forzato":
                intest += " (frame periodico)"
            principale = c.codice if c.codice else c.altro
            righe = principale.splitlines()
            parti = [intest]
            if not c.codice:
                parti.append("(editor non riconosciuto: testo dello schermo diviso per zone)")
            if prec is not None and righe and difflib.SequenceMatcher(None, prec, righe).ratio() > 0.85:
                diff = [r[0] + " " + r[2:] for r in difflib.ndiff(prec, righe) if r[:1] in "+-"]
                c.extra["diff"] = diff
                parti.append("(simile al frame precedente: solo le righe aggiunte/tolte)")
                parti.append("\n".join(diff) if diff else "(nessuna differenza nel testo)")
            else:
                parti.append(principale or "(nessun testo riconosciuto)")
            if c.codice and c.altro.strip():
                parti.append("--- altro testo sullo schermo ---\n" + c.altro)
            blocchi.append("\n".join(parti) + "\n")
            if righe:
                prec = righe
    scrivi_atomico(out / "codice_estratto.txt", "\n".join(blocchi))


# ----------------------------------------------------------------------------- 4) UNIONE
def scrivi_unificata(video: Path, segmenti: list[Segmento], finali: list[Candidato], out: Path, args) -> None:
    pars = paragrafi(segmenti, args.pausa_secondi)
    eventi = [(par[0].inizio / 1000, 0, par) for par in pars] + [(c.t, 1, c) for c in finali]
    eventi.sort(key=lambda e: (e[0], e[1]))
    md = [f"# Lezione: {video.stem}\n",
          "Trascrizione e codice delle schermate, in ordine di tempo. "
          "I blocchi di codice provengono dall'OCR: controllali sul PNG indicato.\n"]
    for t, tipo, x in eventi:
        if tipo == 0:
            md.append(f"**[{hms(t)}]** " + " ".join(s.testo for s in x) + "\n")
            continue
        c: Candidato = x
        nota = " — ⚠ OCR incerto" if c.extra.get("incerto") else ""
        md.append(f"#### Schermata {hms(c.t)} — `{c.extra['nome']}` (confidenza {c.conf:.2f}){nota}\n")
        md.append(f"![{c.extra['nome']}](frame/{c.extra['nome']})\n")
        if "diff" in c.extra:
            md.append("Modifiche rispetto alla schermata precedente:\n")
            md.append("```diff\n" + ("\n".join(c.extra["diff"]) or "  (nessuna)") + "\n```\n")
        elif c.codice.strip():
            md.append("```csharp\n" + c.codice + "\n```\n")
        elif c.altro.strip():
            md.append("Testo dello schermo (nessun editor riconosciuto):\n")
            md.append("```text\n" + c.altro + "\n```\n")
        if c.codice and c.altro.strip():
            md.append("_Altro sullo schermo:_ " + " | ".join(r for r in c.altro.splitlines() if r.strip()) + "\n")
    scrivi_atomico(out / "lezione_unificata.md", "\n".join(md))


def scrivi_readme(video: Path, info: dict, segmenti, finali: list[Candidato], out: Path, args, stato: dict,
                  tempi: dict) -> None:
    incerti = [c for c in finali if c.extra.get("incerto")]
    b = carica_json(BENCH_FILE, {}) or {}
    o = carica_json(SCELTA_OCR, {}) or {}
    r = [f"# Riepilogo analisi: {video.name}\n",
         f"- Data analisi: {time.strftime('%Y-%m-%d %H:%M')}",
         f"- Durata video: {hms(info['durata'])} ({durata_testo(info['durata'])})",
         f"- Risoluzione: {info['larghezza']}x{info['altezza']}"
         + (f", ritaglio {args.ritaglia}" if args.ritaglia else ""),
         f"- Segmenti di trascrizione: {len(segmenti)}",
         f"- Frame salvati: {len(finali)} (candidati iniziali: {stato.get('candidati_iniziali', '?')})",
         f"- Frame con OCR incerto: {len(incerti)}", "",
         "## Parametri usati", "",
         *([f"- Audio: assente nel video, nessuna trascrizione"] if not info.get("ha_audio", True) else [
         f"- Modello Whisper: `{stato.get('modello', args.modello)}`  | dispositivo: **{stato.get('dispositivo', '?').upper()}**"
         f"  | lingua: {stato.get('lingua', args.lingua)} | thread: {args.thread} | beam: {args.beam}"
         f" | VAD: {'sì' if args.vad else 'no'}",
         f"- Benchmark (60 s di audio): GPU {b.get('gpu_s')} s, CPU {b.get('cpu_s')} s",
         f"- Pezzi audio: {stato.get('pezzo_minuti')} min | pausa per andare a capo: {args.pausa_secondi} s"]),
         f"- Modo frame: `{args.modo}`"
         + (f" | soglia iniziale {args.soglia} -> usata {stato.get('soglia_usata')} | stabilità {args.stabile_secondi} s"
            f" | frame forzato ogni {args.forza_ogni_secondi:.0f} s" if args.modo == "scene"
            else f" | intervallo {args.intervallo_secondi} s"),
         f"- Limite frame: {args.max} | soglia sfocatura: {args.soglia_sfocatura}",
         f"- OCR: {stato.get('motore_ocr')} (scala {args.scala_ocr}x, scala di grigi"
         f"{', inversione per tema scuro' if True else ''}) | soglia confidenza {args.soglia_confidenza}",
         ]
    if o.get("risultati"):
        r.append("- Confronto OCR: " + ", ".join(
            f"{k} {v['accuratezza']:.1%} ({v['secondi_per_immagine']} s/img)" for k, v in o["risultati"].items()))
    if stato.get("scarti"):
        r += ["", "## Frame scartati", ""] + [f"- {k}: {v}" for k, v in stato["scarti"].items()]
    r += ["", "## Frame incerti", ""]
    r += [f"- `{c.extra['nome']}` ({hms(c.t)}) confidenza {c.conf:.2f}" for c in incerti] or ["- nessuno"]
    r += ["", "## Tempi di elaborazione", ""] + [f"- {k}: {durata_testo(v)}" for k, v in tempi.items()]
    r += ["", "## File", "",
          "- `trascrizione.txt`, `trascrizione.srt`", "- `frame/` PNG a piena risoluzione",
          "- `codice_estratto.txt`, `indice.csv` (separatore `;`, apribile con Excel)",
          "- `lezione_unificata.md`", ""]
    scrivi_atomico(out / "README_analisi.md", "\n".join(r))


# ----------------------------------------------------------------------------- main
def salva_stato(temp: Path, stato: dict) -> None:
    salva_json(temp / "stato.json", stato)


def leggi_ritaglio(s: str | None):
    if not s:
        return None
    try:
        v = [int(x) for x in s.replace(" ", "").split(",")]
        assert len(v) == 4 and v[2] > 0 and v[3] > 0
        return v
    except Exception:
        msg("--ritaglia deve essere nel formato x,y,larghezza,altezza (es. 0,40,1600,1000)")
        sys.exit(2)


def crea_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Trascrizione, frame e OCR di una videolezione di programmazione.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("video", nargs="*", help="file MP4 della lezione (più di uno = coda, uno dopo l'altro)")
    p.add_argument("--uscita", type=Path, default=None,
                   help="cartella dove salvare i risultati (predefinita: <nome video><suffisso> accanto al video)")
    p.add_argument("--suffisso", default="_analisi",
                   help="aggiunto al nome del video per la cartella dei risultati, se non si usa --uscita")
    g = p.add_argument_group("coda (elaborazioni notturne)")
    g.add_argument("--coda", type=Path, default=None,
                   help="file di testo con un video per riga, eventualmente seguito da opzioni solo per quel video")
    g.add_argument("--spegni", action="store_true",
                   help="a coda finita spegne il PC (con 2 minuti per annullare: shutdown /a)")
    g = p.add_argument_group("trascrizione")
    g.add_argument("--lingua", choices=LINGUE, default="it",
                   help="lingua parlata nella lezione: it = italiano, en = inglese")
    g.add_argument("--pezzo-minuti", type=int, default=30, help="durata dei pezzi audio")
    g.add_argument("--modello", default="auto",
                   help=f"modello GGML senza ggml- e .bin; auto = {MODELLO_GPU} su GPU, {MODELLO_CPU} su CPU")
    g.add_argument("--dispositivo", choices=["auto", "gpu", "cpu"], default="auto")
    g.add_argument("--rifai-benchmark", action="store_true")
    g.add_argument("--thread", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    g.add_argument("--beam", type=int, default=5, help="beam search (1 = più veloce)")
    g.add_argument("--no-vad", dest="vad", action="store_false", help="disattiva il VAD Silero")
    g.add_argument("--pausa-secondi", type=float, default=2.0, help="pausa che manda a capo nel .txt")
    g = p.add_argument_group("frame")
    g.add_argument("--modo", choices=["scene", "intervallo"], default="scene")
    g.add_argument("--soglia", type=float, default=0.05,
                   help="quota di testo cambiata per salvare un nuovo frame (punto di partenza, viene adattata)")
    g.add_argument("--stabile-secondi", type=float, default=3.0)
    g.add_argument("--soglia-stabilita", type=float, default=0.0002,
                   help="frazione massima di pixel cambiati per considerare lo schermo fermo")
    g.add_argument("--forza-ogni-secondi", type=float, default=300.0)
    g.add_argument("--fps-analisi", type=float, default=2.0)
    g.add_argument("--intervallo-secondi", type=float, default=30.0)
    g.add_argument("--max", type=int, default=250)
    g.add_argument("--ritaglia", help="x,y,larghezza,altezza dell'area da tenere")
    g.add_argument("--soglia-sfocatura", type=float, default=15.0, help="varianza del Laplaciano minima")
    g = p.add_argument_group("OCR")
    g.add_argument("--ocr", choices=["auto", "rapidocr", "easyocr"], default="auto")
    g.add_argument("--scala-ocr", type=float, default=2.0)
    g.add_argument("--soglia-confidenza", type=float, default=0.80)
    g = p.add_argument_group("varie")
    g.add_argument("--pulisci", action="store_true", help="cancella i file temporanei a fine analisi")
    g.add_argument("--solo-trascrizione", action="store_true")
    g.add_argument("--solo-frame", action="store_true")
    g.add_argument("--installa", action="store_true", help="scarica whisper.cpp (CPU + backend GPU scelto in impostazioni.ini) e i modelli")
    g.add_argument("--test-ocr", action="store_true", help="rifà il confronto tra motori OCR")
    return p


def cartella_uscita(video: Path, args) -> Path:
    out = args.uscita.expanduser().resolve() if args.uscita else video.parent / f"{video.stem}{args.suffisso}"
    if out.suffix.lower() in (".mp4", ".mkv", ".mov", ".avi"):
        out = out.with_suffix("")  # è una cartella, non un video
    return out


def tieni_sveglio(attivo: bool = True) -> None:
    """Impedisce a Windows di andare in sospensione per inattività finché lo script lavora."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if attivo else 0))
    except Exception:
        pass


def main() -> None:
    p = crea_parser()
    args = p.parse_args()

    if args.installa:
        installa_strumenti(args.modello)
        if not args.video and not args.coda:
            return
    if args.test_ocr:
        confronta_ocr(args.scala_ocr)
        if not args.video and not args.coda:
            return
    if not args.video and not args.coda:
        p.print_help()
        return
    tieni_sveglio()
    if args.coda or len(args.video) > 1:
        esegui_coda(p, args)
    else:
        args.video = args.video[0]
        analizza(args)


# ----------------------------------------------------------------------------- coda
def opzioni_globali(argv: list[str], videi: list[str]) -> list[str]:
    """Le opzioni scritte sulla riga di comando valgono per tutti i video della coda."""
    resto, salta = [], False
    for a in argv:
        if salta:
            salta = False
        elif a in ("--coda",):
            salta = True
        elif a.startswith("--coda=") or a == "--spegni" or a in videi:
            continue
        else:
            resto.append(a)
    return resto


def dividi_riga(riga: str) -> list[str]:
    """Come la riga di comando di Windows: le virgolette raggruppano, le barre \\ restano tali."""
    return [m.group(1) if m.group(1) is not None else m.group(2)
            for m in re.finditer(r'"([^"]*)"|(\S+)', riga)]


def leggi_coda(p: argparse.ArgumentParser, args, argv: list[str]) -> tuple[list[dict], list[str]]:
    righe = [(f"riga di comando", [v]) for v in args.video]
    if args.coda:
        f = args.coda.expanduser().resolve()
        if not f.exists():
            msg(f"File della coda non trovato: {f}")
            sys.exit(2)
        for n, r in enumerate(f.read_text(encoding="utf-8-sig").splitlines(), 1):
            r = r.strip()
            if r and not r.startswith("#"):
                righe.append((f"riga {n}", dividi_riga(r)))
    comuni = opzioni_globali(argv, args.video)
    lavori, errori, uscite = [], [], {}
    for dove, tok in righe:
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                a = p.parse_args(comuni + tok)
        except SystemExit:
            motivo = err.getvalue().strip().splitlines()[-1:] or ["?"]
            errori.append(f"{dove}: {motivo[0].split('error: ')[-1]}")
            continue
        if len(a.video) != 1:
            errori.append(f"{dove}: serve esattamente un video per riga ({' '.join(tok)})")
            continue
        video = Path(a.video[0]).expanduser().resolve()
        if not video.exists():
            errori.append(f"{dove}: video non trovato: {video}")
            continue
        out = cartella_uscita(video, a)
        if out in uscite:
            errori.append(f"{dove}: stessa cartella di uscita di {uscite[out]} ({out})")
            continue
        uscite[out] = dove
        lavori.append({"dove": dove, "video": video, "out": out, "argomenti": comuni + tok})
    return lavori, errori


def esegui_lavoro(lavoro: dict, registro) -> tuple[int, bool]:
    """Analizza un video in un processo separato: se si blocca o va in errore, la coda prosegue."""
    cmd = [sys.executable, "-u", str(Path(__file__).resolve()), *lavoro["argomenti"]]
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    gia_completa, riga = False, ""
    while True:
        blocco = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(1)
        if not blocco:
            break
        testo = blocco.decode("utf-8", errors="replace")
        sys.stdout.write(testo)
        sys.stdout.flush()
        riga += testo
        *complete, riga = riga.split("\n")
        for c in complete:  # nel registro niente righe di avanzamento sovrascritte con \r
            c = c.rstrip("\r").split("\r")[-1].rstrip()  # \r\n di Windows, poi l'ultima sovrascrittura
            gia_completa |= "analisi è già completa" in c
            registro.write(c + "\n")
        registro.flush()
    if riga.strip():
        registro.write(riga.rstrip("\r").split("\r")[-1] + "\n")
    return proc.wait(), gia_completa


def esegui_coda(p: argparse.ArgumentParser, args) -> None:
    lavori, errori = leggi_coda(p, args, sys.argv[1:])
    if errori:
        msg("Problemi nella coda (corregili prima di lasciarla andare di notte):")
        for e in errori:
            msg(f"  - {e}")
        sys.exit(2)
    if not lavori:
        msg("La coda è vuota.")
        return
    cartella_reg = args.coda.expanduser().resolve().parent if args.coda else BASE
    reg_path = cartella_reg / f"coda_{time.strftime('%Y-%m-%d_%H%M')}.log"
    msg(f"Coda: {len(lavori)} video, uno dopo l'altro. Registro completo: {reg_path}")
    for i, l in enumerate(lavori, 1):
        msg(f"  {i}. {l['video'].name}  ->  {l['out']}")
    risultati, inizio = [], time.time()
    with open(reg_path, "w", encoding="utf-8") as reg:
        reg.write(f"Coda avviata il {time.strftime('%Y-%m-%d %H:%M')}\n")
        try:
            for i, l in enumerate(lavori, 1):
                intest = f"\n{'=' * 70}\n[{i}/{len(lavori)}] {l['video'].name}  ({time.strftime('%H:%M')})\n{'=' * 70}"
                msg(intest)
                reg.write(intest + "\n")
                t = time.time()
                try:
                    rc, gia = esegui_lavoro(l, reg)
                except Exception as e:  # non deve fermare i video successivi
                    rc, gia = -1, False
                    reg.write(f"Errore nell'avvio: {e}\n")
                esito = "già completa (saltata)" if gia and rc == 0 else ("ok" if rc == 0 else f"ERRORE (codice {rc})")
                risultati.append((l, esito, time.time() - t))
        except KeyboardInterrupt:
            reg.write("\nCoda interrotta a mano.\n")
            msg("\n\nCoda interrotta. Rilancia lo stesso comando: i video finiti vengono saltati, "
                "quello a metà riprende da dove era.")
            sys.exit(130)
        righe = [f"\n{'=' * 70}\nRiepilogo coda (durata totale {durata_testo(time.time() - inizio)})"]
        for l, esito, durata in risultati:
            righe.append(f"  {esito:<24} {durata_testo(durata):>12}   {l['video'].name}")
        if any(e.startswith("ERRORE") for _, e, _ in risultati):
            righe.append("Per i video in errore cerca nel registro il motivo; rilanciando la coda "
                         "vengono rifatti solo quelli.")
        testo = "\n".join(righe)
        msg(testo)
        reg.write(testo + "\n")
    if args.spegni:
        msg("\nSpegnimento del PC tra 2 minuti (per annullarlo: shutdown /a).")
        subprocess.run(["shutdown", "/s", "/t", "120", "/c", "Coda di analisi lezioni completata"])


# ----------------------------------------------------------------------------- un video
def analizza(args) -> None:
    video = Path(args.video).expanduser().resolve()
    if not video.exists():
        msg(f"File non trovato: {video}")
        sys.exit(2)
    args.ritaglia = leggi_ritaglio(args.ritaglia)
    ff, fp, wh = controlla_ambiente(serve_whisper=not args.solo_frame)
    args._ffprobe = fp
    info = ffprobe_info(fp, video)
    out = cartella_uscita(video, args)
    temp = out / "_temp"
    if (out / "README_analisi.md").exists() and not temp.exists():
        msg(f"L'analisi è già completa in {out}.\nPer rifarla cancella la cartella (o README_analisi.md).")
        return
    temp.mkdir(parents=True, exist_ok=True)
    stato = carica_json(temp / "stato.json", {}) or {}
    if stato.get("video") not in (None, str(video)) or stato.get("dimensione") not in (None, video.stat().st_size):
        msg("La cartella temporanea appartiene a un altro video: la ricreo.")
        shutil.rmtree(temp)
        temp.mkdir(parents=True)
        stato = {}
    stato.update(video=str(video), dimensione=video.stat().st_size)
    salva_stato(temp, stato)

    msg(f"Video: {video.name}  | durata {hms(info['durata'])}  | {info['larghezza']}x{info['altezza']}")
    msg(f"Cartella di uscita: {out}")
    tempi, segmenti, finali = {}, [], []
    t = time.time()
    if not args.solo_frame:
        if not info["ha_audio"]:
            msg("Il video non contiene audio: salto la trascrizione.")
        else:
            segmenti = trascrivi(video, out, temp, ff, fp, wh, args, stato)
            salva_stato(temp, stato)
        tempi["trascrizione"] = time.time() - t
    elif (temp / "trascrizioni").exists() and stato.get("pezzi"):
        for pz in stato["pezzi"]:
            j = temp / "trascrizioni" / (Path(pz["file"]).stem + ".json")
            if j.exists():
                segmenti += leggi_json_whisper(j, int(pz["offset"] * 1000))
    if not args.solo_trascrizione and info["ha_video"]:
        t = time.time()
        finali = elabora_frame(video, info, out, temp, ff, args, stato)
        scrivi_ocr(finali, out, args)
        salva_stato(temp, stato)
        tempi["frame e OCR"] = time.time() - t
    msg("\n[4/4] Scrivo lezione_unificata.md e README_analisi.md...")
    scrivi_unificata(video, segmenti, finali, out, args)
    scrivi_readme(video, info, segmenti, finali, out, args, stato, tempi)
    if args.pulisci:
        shutil.rmtree(temp, ignore_errors=True)
        msg("File temporanei cancellati (--pulisci).")
    msg(f"\nFatto. Materiale in: {out}")
    msg(f"  frame salvati: {len(finali)}, incerti: {sum(1 for c in finali if c.extra.get('incerto'))}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        msg("\n\nInterrotto. Rilancia lo stesso comando per riprendere da dove eri rimasto.")
        sys.exit(130)
