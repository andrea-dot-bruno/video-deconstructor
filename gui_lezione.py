#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
gui_lezione.py - Interfaccia grafica semplice per analizza_lezione.py.

La GUI NON rifà la pipeline: scrive una coda (coda_gui.txt) e lancia
    python analizza_lezione.py --coda coda_gui.txt [opzioni]
in un sottoprocesso, poi legge il suo output per mostrare avanzamento e registro.
Così ogni correzione fatta in analizza_lezione.py vale anche qui, e restano valide
tutte le garanzie della coda: controllo iniziale, un processo per video, ripresa dopo
un'interruzione, registro coda_<data>_<ora>.log.

Avvio: doppio clic su avvia_gui.bat
       (oppure: .\\venv_lezione\\Scripts\\pythonw.exe gui_lezione.py)
"""
from __future__ import annotations

import codecs
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import types
from dataclasses import dataclass
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
from tkinter.scrolledtext import ScrolledText

import analizza_lezione as al

SCRIPT = al.BASE / "analizza_lezione.py"
CODA_GUI = al.BASE / "coda_gui.txt"  # coda*.txt è già in .gitignore
WINDOWS = os.name == "nt"
# Senza console: i processi figli (python, ffmpeg, whisper-cli, powershell) ereditano
# una console nascosta invece di aprire finestre nere.
SENZA_FINESTRA = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LIMITE_PERCORSO = 260 - 45  # i file in _temp\ aggiungono ~45 caratteri (vedi README)
MAX_RIGHE_REGISTRO = 5000

LINGUE = {"it": "Italiano", "en": "English"}  # --lingua di analizza_lezione.py

SCHEDE = {
    "nvidia": "NVIDIA (GeForce / RTX)  -  CUDA",
    "amd": "AMD Radeon  -  Vulkan",
    "intel": "Intel Arc / integrata  -  Vulkan",
    "cpu": "Nessuna GPU  -  solo processore (lento)",
}

# ----------------------------------------------------------------------------- utilità


def python_console() -> str:
    """python.exe accanto a pythonw.exe: il figlio deve avere una console (nascosta),
    altrimenti ffmpeg e whisper-cli aprirebbero ognuno una finestra."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
        return str(exe.with_name("python.exe"))
    return str(exe)


def apri(percorso: Path) -> None:
    if WINDOWS:
        os.startfile(str(percorso))  # noqa: S606 - apre con il programma predefinito
    else:
        subprocess.Popen(["xdg-open", str(percorso)])


def uscita_predefinita(video: Path) -> Path:
    """Stessa regola dello script (cartella_uscita): <video>_analisi accanto al video."""
    return al.cartella_uscita(video, types.SimpleNamespace(uscita=None, suffisso="_analisi"))


def stato_cartella(uscita: Path) -> str:
    if (uscita / "README_analisi.md").exists():
        # con _temp\ presente lo script la rielabora dalla cache (pochi minuti), senza è saltata
        return "già completa" if not (uscita / "_temp").exists() else "completata"
    if (uscita / "_temp").exists():
        return "a metà (riprende)"
    return "da fare"


# ----------------------------------------------------------------------------- scheda grafica


def leggi_scheda() -> str | None:
    if not al.IMPOSTAZIONI.exists():
        return None
    al._impostazioni = None
    try:
        return al.impostazioni()["scheda"]
    except SystemExit:  # valore non valido nel file
        return None


def scrivi_scheda(scheda: str) -> None:
    al.IMPOSTAZIONI.write_text(al.MODELLO_IMPOSTAZIONI.format(scheda=scheda), encoding="utf-8")
    al._impostazioni = None


def rileva_scheda_nascosta() -> str:
    """Usa rileva_scheda() dello script, ma in un processo senza finestra (PowerShell)."""
    try:
        r = subprocess.run([python_console(), "-c", "import analizza_lezione as a; print(a.rileva_scheda())"],
                           cwd=str(al.BASE), capture_output=True, text=True, timeout=60,
                           creationflags=SENZA_FINESTRA)
        scheda = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "cpu"
        return scheda if scheda in SCHEDE else "cpu"
    except Exception:
        return "cpu"


def stato_whisper() -> str:
    scheda = leggi_scheda()
    if scheda is None:
        return "Scegli la scheda grafica qui sopra."
    imp = al.impostazioni()
    wh = al.trova_whisper()
    modelli = list(al.MODELLI_DIR.glob("ggml-large-*.bin")) if al.MODELLI_DIR.exists() else []
    if not wh or not modelli:
        return "Whisper non installato: premi «Installa / aggiorna Whisper» (scarica 2-3 GB, una volta sola)."
    if imp["backend"] and "gpu" not in wh:
        return (f"Whisper installato, ma senza il backend {imp['backend'].upper()} per questa scheda: "
                "premi «Installa / aggiorna Whisper».")
    testo = "Whisper pronto: " + (f"GPU ({imp['backend'].upper()}) + CPU" if "gpu" in wh else "solo CPU")
    bench = al.carica_json(al.BENCH_FILE, {}) or {}
    if bench.get("scelta"):
        testo += (f"   |   benchmark su 60 s di audio: GPU {bench.get('gpu_s')} s, CPU {bench.get('cpu_s')} s"
                  f"  ->  usa {bench['scelta'].upper()}")
    else:
        testo += "   |   il benchmark GPU/CPU si fa al primo video"
    return testo


# ----------------------------------------------------------------------------- lettura dell'output

RE_VIDEO = re.compile(r"^\[(\d+)/(\d+)\] (.+?)  \(\d{1,2}:\d{2}\)$")  # intestazione di esegui_coda
RE_FASE = re.compile(r"^\[(\d)/4\] (.+)$")  # fasi di analizza()
RE_TOTALE = re.compile(r"totale\s+([\d.]+)%")
RE_PERCENTO = re.compile(r"([\d.]+)%")
RE_FRAZIONE = re.compile(r"^\s*(\d+)/(\d+)\b")
ESITI = ("ok", "già completa (saltata)", "ERRORE")


def percentuale(riga: str) -> float | None:
    """Avanzamento 0-100 da una riga sovrascritta con \\r (trascrizione, scene, estrazione, OCR, download)."""
    for regex in (RE_TOTALE, RE_PERCENTO):
        m = regex.search(riga)
        if m:
            try:
                return max(0.0, min(100.0, float(m.group(1))))
            except ValueError:
                return None
    m = RE_FRAZIONE.match(riga)
    if m and int(m.group(2)) > 0:
        return 100.0 * int(m.group(1)) / int(m.group(2))
    return None


class LettoreOutput:
    """Divide l'output del processo in righe finite (per il registro) e riga corrente
    (l'avanzamento che lo script sovrascrive con \\r)."""

    def __init__(self) -> None:
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.resto = ""

    def aggiungi(self, dati: bytes) -> tuple[list[str], str | None]:
        self.resto += self.decoder.decode(dati)
        *finite, self.resto = self.resto.split("\n")
        righe = [r.rstrip("\r").split("\r")[-1].rstrip() for r in finite]  # come esegui_lavoro
        pezzi = [p for p in self.resto.split("\r") if p.strip()]
        return righe, (pezzi[-1].rstrip() if pezzi else None)

    def chiudi(self) -> list[str]:
        self.resto += self.decoder.decode(b"", final=True)
        r = self.resto.rstrip("\r").split("\r")[-1].rstrip()
        self.resto = ""
        return [r] if r else []


class Processo:
    """Un sottoprocesso di analizza_lezione.py letto da un thread; gli eventi vanno in una coda
    che la GUI svuota dal thread principale (Tkinter non è thread-safe)."""

    def __init__(self, argomenti: list[str], eventi: queue.Queue) -> None:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen(
            [python_console(), "-u", str(SCRIPT), *argomenti], cwd=str(al.BASE), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=SENZA_FINESTRA, start_new_session=not WINDOWS)
        self.eventi = eventi
        threading.Thread(target=self._leggi, daemon=True).start()

    def _leggi(self) -> None:
        lettore = LettoreOutput()
        while True:
            dati = self.proc.stdout.read1(4096)
            if not dati:
                break
            righe, corrente = lettore.aggiungi(dati)
            self.eventi.put(("output", righe, corrente))
        self.eventi.put(("output", lettore.chiudi(), None))
        self.eventi.put(("fine", self.proc.wait()))

    def ferma(self) -> None:
        """Ferma lo script e tutti i suoi figli (ffmpeg, whisper-cli). La cache in _temp\\ resta:
        rilanciando, il lavoro riprende da dove era (come dopo Ctrl+C o un crash)."""
        if self.proc.poll() is not None:
            return
        if WINDOWS:
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                           capture_output=True, creationflags=SENZA_FINESTRA)
        else:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


# ----------------------------------------------------------------------------- finestra


@dataclass
class Lezione:
    video: Path
    uscita: Path
    senza_audio: bool = False
    stato: str = "da fare"


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.lezioni: list[Lezione] = []
        self.processo: Processo | None = None
        self.tipo_lavoro = ""
        self.eventi: queue.Queue = queue.Queue()
        self.inizio = 0.0
        self.in_riepilogo = False
        self.problemi_coda: list[str] = []
        self.indice_corrente: int | None = None
        self.errori = 0

        # Zoom dello schermo (Windows: 100% = 96 DPI, 250% = 240 DPI). Tk ingrandisce da solo i testi
        # (misurati in punti) ma non le misure in pixel: tutte le misure in pixel passano da px().
        self.scala = max(1.0, root.winfo_fpixels("1i") / 96.0)
        root.title("Video Deconstructor")
        larg, alt = self.px(1040), self.px(820)
        schermo_l, schermo_a = root.winfo_screenwidth(), root.winfo_screenheight()
        larg, alt = min(larg, int(schermo_l * 0.92)), min(alt, int(schermo_a * 0.88))
        root.geometry(f"{larg}x{alt}+{(schermo_l - larg) // 2}+{max(0, (schermo_a - alt) // 3)}")
        root.minsize(min(self.px(820), larg), min(self.px(600), alt))
        stile = ttk.Style()
        if not WINDOWS and "clam" in stile.theme_names():
            stile.theme_use("clam")
        # Treeview non adatta l'altezza delle righe al font: senza questo, ad alto DPI il testo si sovrappone
        riga_px = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        stile.configure("Treeview", rowheight=riga_px + self.px(6))
        root.protocol("WM_DELETE_WINDOW", self.chiudi)

        self._sezione_scheda()
        self._sezione_lezioni()
        self._sezione_avvio()
        self._sezione_registro()
        self.aggiorna_scheda()
        self.root.after(100, self._svuota_eventi)
        self.root.after(1000, self._orologio)

    # ---------------------------------------------------------------- costruzione
    def px(self, valore):
        """Converte pixel "a zoom 100%" in pixel reali dello schermo (accetta anche una coppia)."""
        if isinstance(valore, tuple):
            return tuple(int(round(v * self.scala)) for v in valore)
        return int(round(valore * self.scala))

    def _sezione_scheda(self) -> None:
        f = ttk.LabelFrame(self.root, text="1. Scheda grafica e Whisper (una volta per PC)", padding=self.px(8))
        f.pack(fill="x", padx=self.px(10), pady=self.px((10, 5)))
        ttk.Label(f, text="Scheda:").grid(row=0, column=0, sticky="w")
        self.var_scheda = tk.StringVar()
        self.combo_scheda = ttk.Combobox(f, textvariable=self.var_scheda, state="readonly", width=42,
                                         values=list(SCHEDE.values()))
        self.combo_scheda.grid(row=0, column=1, sticky="w", padx=self.px(6))
        self.combo_scheda.bind("<<ComboboxSelected>>", self.cambia_scheda)
        self.btn_installa = ttk.Button(f, text="Installa / aggiorna Whisper", command=self.installa)
        self.btn_installa.grid(row=0, column=2, padx=self.px(6))
        self.lbl_whisper = ttk.Label(f, text="", wraplength=self.px(900))
        self.lbl_whisper.grid(row=1, column=0, columnspan=4, sticky="w", pady=self.px((6, 0)))
        # il testo va a capo in base alla larghezza reale del riquadro (che cambia ridimensionando)
        f.bind("<Configure>", lambda e: self.lbl_whisper.configure(wraplength=max(self.px(200), e.width - self.px(24))))

    def _sezione_lezioni(self) -> None:
        f = ttk.LabelFrame(self.root, text="2. Lezioni da analizzare (una dopo l'altra)", padding=self.px(8))
        # espandibile insieme al registro: ingrandendo la finestra si vedono più lezioni
        f.pack(fill="both", expand=True, padx=self.px(10), pady=self.px(5))
        colonne = ("video", "audio", "uscita", "stato")
        self.tabella = ttk.Treeview(f, columns=colonne, show="headings", height=5, selectmode="extended")
        for col, titolo, larg in (("video", "Video", 250), ("audio", "Audio", 140),
                                  ("uscita", "Cartella dei risultati", 420), ("stato", "Stato", 150)):
            self.tabella.heading(col, text=titolo)
            self.tabella.column(col, width=self.px(larg), minwidth=self.px(60), stretch=col in ("video", "uscita"))
        self.tabella.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(f, orient="vertical", command=self.tabella.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.tabella.configure(yscrollcommand=sb.set)
        self.tabella.bind("<Double-1>", lambda e: self.apri_risultati())
        f.columnconfigure(0, weight=1)
        f.rowconfigure(0, weight=1)

        bott = ttk.Frame(f)
        bott.grid(row=1, column=0, columnspan=2, sticky="w", pady=self.px((6, 0)))
        self.btn_lezioni = []
        for testo, cmd in (("Aggiungi video...", self.aggiungi_video),
                           ("Rimuovi", self.rimuovi),
                           ("Cambia cartella risultati...", self.cambia_uscita),
                           ("Audio sì / no", self.inverti_audio),
                           ("Apri risultati", self.apri_risultati)):
            b = ttk.Button(bott, text=testo, command=cmd)
            b.pack(side="left", padx=self.px((0, 6)))
            if cmd != self.apri_risultati:
                self.btn_lezioni.append(b)

    def _sezione_avvio(self) -> None:
        f = ttk.LabelFrame(self.root, text="3. Avvio", padding=self.px(8))
        f.pack(fill="x", padx=self.px(10), pady=self.px(5))
        ttk.Label(f, text="Schermate massime per video:").grid(row=0, column=0, sticky="w")
        self.var_max = tk.IntVar(value=250)
        self.spin_max = ttk.Spinbox(f, from_=20, to=2000, increment=50, width=7, textvariable=self.var_max)
        self.spin_max.grid(row=0, column=1, sticky="w", padx=self.px((4, 4)))
        ttk.Label(f, text="(250 va bene fino a ~3 ore; 400 per lezioni di 4+ ore)").grid(row=0, column=2, sticky="w")
        ttk.Label(f, text="Lingua parlata:").grid(row=1, column=0, sticky="w", pady=self.px((4, 0)))
        self.var_lingua = tk.StringVar(value=LINGUE["it"])
        self.combo_lingua = ttk.Combobox(f, textvariable=self.var_lingua, state="readonly", width=10,
                                         values=list(LINGUE.values()))
        self.combo_lingua.grid(row=1, column=1, sticky="w", padx=self.px((4, 4)), pady=self.px((4, 0)))
        ttk.Label(f, text="(vale per tutti i video della coda)").grid(row=1, column=2, sticky="w", pady=self.px((4, 0)))
        self.var_pulisci = tk.BooleanVar(value=False)
        self.var_spegni = tk.BooleanVar(value=False)
        self.chk_pulisci = ttk.Checkbutton(f, text="Cancella i file temporanei a fine lavoro (non si potrà rielaborare velocemente)",
                                           variable=self.var_pulisci)
        self.chk_pulisci.grid(row=2, column=0, columnspan=3, sticky="w", pady=self.px((4, 0)))
        self.chk_spegni = ttk.Checkbutton(f, text="Spegni il PC a fine coda (2 minuti dopo; annullabile con shutdown /a)",
                                          variable=self.var_spegni)
        self.chk_spegni.grid(row=3, column=0, columnspan=3, sticky="w")
        if not WINDOWS:
            self.chk_spegni.state(["disabled"])

        riga = ttk.Frame(f)
        riga.grid(row=4, column=0, columnspan=4, sticky="we", pady=self.px((8, 0)))
        self.btn_avvia = ttk.Button(riga, text="▶  Avvia", command=self.avvia)
        self.btn_avvia.pack(side="left")
        self.btn_ferma = ttk.Button(riga, text="■  Ferma", command=self.ferma, state="disabled")
        self.btn_ferma.pack(side="left", padx=self.px(6))
        self.lbl_tempo = ttk.Label(riga, text="")
        self.lbl_tempo.pack(side="right")

        self.lbl_video = ttk.Label(f, text="Pronto.", font=("TkDefaultFont", 10, "bold"))
        self.lbl_video.grid(row=5, column=0, columnspan=4, sticky="w", pady=self.px((8, 0)))
        self.lbl_fase = ttk.Label(f, text="")
        self.lbl_fase.grid(row=6, column=0, columnspan=4, sticky="w")
        self.barra = ttk.Progressbar(f, maximum=100, mode="determinate")
        self.barra.grid(row=7, column=0, columnspan=4, sticky="we", pady=self.px((4, 0)))
        self.lbl_corrente = ttk.Label(f, text="", font=("Consolas" if WINDOWS else "DejaVu Sans Mono", 9))
        self.lbl_corrente.grid(row=8, column=0, columnspan=4, sticky="w")
        f.columnconfigure(3, weight=1)

    def _sezione_registro(self) -> None:
        f = ttk.LabelFrame(self.root, text="Registro", padding=self.px(4))
        f.pack(fill="both", expand=True, padx=self.px(10), pady=self.px((5, 10)))
        self.registro = ScrolledText(f, height=10, wrap="word", state="disabled",
                                     font=("Consolas" if WINDOWS else "DejaVu Sans Mono", 9))
        self.registro.pack(fill="both", expand=True)

    # ---------------------------------------------------------------- scheda grafica
    def aggiorna_scheda(self) -> None:
        scheda = leggi_scheda()
        if scheda is None and not al.IMPOSTAZIONI.exists():
            self.lbl_whisper.configure(text="Rilevo la scheda grafica...")
            def lavoro():
                s = rileva_scheda_nascosta()
                self.eventi.put(("scheda_rilevata", s))
            threading.Thread(target=lavoro, daemon=True).start()
            return
        self.var_scheda.set(SCHEDE.get(scheda, ""))
        self.lbl_whisper.configure(text=stato_whisper())

    def cambia_scheda(self, _evento=None) -> None:
        scheda = next(k for k, v in SCHEDE.items() if v == self.var_scheda.get())
        if scheda == leggi_scheda():
            return
        scrivi_scheda(scheda)
        self.scrivi(f"Scheda impostata: {scheda} (salvata in {al.IMPOSTAZIONI.name}).")
        self.aggiorna_scheda()
        if "gpu" not in al.trova_whisper() and scheda != "cpu":
            messagebox.showinfo("Scheda grafica",
                                "Scheda cambiata. Ora premi «Installa / aggiorna Whisper» per scaricare "
                                "la versione adatta a questa scheda.")

    def installa(self) -> None:
        if leggi_scheda() is None:
            messagebox.showwarning("Scheda grafica", "Prima scegli la scheda grafica.")
            return
        if not messagebox.askyesno("Installa Whisper",
                                   "Scarico whisper.cpp e i modelli (2-3 GB; con NVIDIA altri ~740 MB).\n"
                                   "Può richiedere parecchi minuti. Continuo?"):
            return
        self._avvia_processo(["--installa"], "installazione")

    # ---------------------------------------------------------------- lezioni
    def aggiorna_tabella(self) -> None:
        sel = self.tabella.selection()
        self.tabella.delete(*self.tabella.get_children())
        for i, l in enumerate(self.lezioni):
            stato = l.stato
            if len(str(l.uscita)) > LIMITE_PERCORSO and stato in ("da fare", "a metà (riprende)"):
                stato = "⚠ percorso troppo lungo"
            self.tabella.insert("", "end", iid=str(i), values=(
                l.video.name, "no: solo schermate" if l.senza_audio else "sì", str(l.uscita), stato))
        for s in sel:
            if self.tabella.exists(s):
                self.tabella.selection_add(s)

    def selezionate(self) -> list[int]:
        return sorted(int(s) for s in self.tabella.selection())

    def aggiungi_video(self) -> None:
        files = filedialog.askopenfilenames(title="Scegli le videolezioni", filetypes=[
            ("Video", "*.mp4 *.mkv *.mov *.avi"), ("Tutti i file", "*.*")])
        gia = {l.video for l in self.lezioni}
        for f in files:
            video = Path(f).resolve()
            if video in gia:
                continue
            uscita = uscita_predefinita(video)
            self.lezioni.append(Lezione(video, uscita, stato=stato_cartella(uscita)))
        self.aggiorna_tabella()

    def rimuovi(self) -> None:
        for i in reversed(self.selezionate()):
            del self.lezioni[i]
        self.aggiorna_tabella()

    def cambia_uscita(self) -> None:
        sel = self.selezionate()
        if not sel:
            messagebox.showinfo("Cartella risultati", "Seleziona prima una o più lezioni nella tabella.")
            return
        cartella = filedialog.askdirectory(title="Dove salvo i risultati? (una sottocartella per video)")
        if not cartella:
            return
        for i in sel:
            l = self.lezioni[i]
            l.uscita = Path(cartella).resolve() / f"{l.video.stem}_analisi"
            l.stato = stato_cartella(l.uscita)
        self.aggiorna_tabella()

    def inverti_audio(self) -> None:
        for i in self.selezionate():
            self.lezioni[i].senza_audio = not self.lezioni[i].senza_audio
        self.aggiorna_tabella()

    def apri_risultati(self) -> None:
        sel = self.selezionate()
        if not sel:
            return
        l = self.lezioni[sel[0]]
        if l.uscita.exists():
            apri(l.uscita)
        else:
            messagebox.showinfo("Risultati", f"La cartella non esiste ancora:\n{l.uscita}")

    # ---------------------------------------------------------------- avvio e arresto
    def avvia(self) -> None:
        if not self.lezioni:
            messagebox.showinfo("Avvio", "Aggiungi almeno un video.")
            return
        try:
            massimo = int(self.var_max.get())
        except (tk.TclError, ValueError):
            messagebox.showwarning("Avvio", "Il numero di schermate massime non è valido.")
            return
        lunghi = [l.video.name for l in self.lezioni if len(str(l.uscita)) > LIMITE_PERCORSO]
        if lunghi and not messagebox.askyesno(
                "Percorsi lunghi",
                "Queste cartelle di risultati hanno un percorso molto lungo: Windows potrebbe non gestire "
                "i file temporanei (limite di 260 caratteri).\n\n" + "\n".join(lunghi) +
                "\n\nConsiglio: «Cambia cartella risultati...» con una cartella corta (es. C:\\Lezioni).\n"
                "Avvio lo stesso?"):
            return
        if self.var_spegni.get() and not messagebox.askyesno(
                "Spegnimento", "A fine coda il PC si spegnerà da solo. Confermi?"):
            return
        righe = ["# Coda generata da gui_lezione.py: viene riscritta a ogni avvio."]
        for l in self.lezioni:
            riga = f'"{l.video}" --uscita "{l.uscita}"'
            if l.senza_audio:
                riga += " --solo-frame"
            righe.append(riga)
        al.scrivi_atomico(CODA_GUI, "\n".join(righe) + "\n")
        lingua = next(k for k, v in LINGUE.items() if v == self.var_lingua.get())
        argomenti = ["--coda", str(CODA_GUI), "--max", str(massimo), "--lingua", lingua]
        if self.var_pulisci.get():
            argomenti.append("--pulisci")
        if self.var_spegni.get():
            argomenti.append("--spegni")
        for l in self.lezioni:
            if l.stato not in ("già completa",):
                l.stato = "in coda"
        self.aggiorna_tabella()
        self._avvia_processo(argomenti, "coda")

    def _avvia_processo(self, argomenti: list[str], tipo: str) -> None:
        self.tipo_lavoro = tipo
        self.in_riepilogo = False
        self.problemi_coda = []
        self.indice_corrente = None
        self.errori = 0
        self.inizio = time.time()
        self.barra.configure(value=0)
        self.lbl_video.configure(text="Installazione di Whisper..." if tipo == "installazione" else "Avvio...")
        self.lbl_fase.configure(text="")
        self.lbl_corrente.configure(text="")
        self.scrivi(f"\n>>> {time.strftime('%H:%M')}  analizza_lezione.py {' '.join(argomenti)}")
        try:
            self.processo = Processo(argomenti, self.eventi)
        except OSError as e:
            messagebox.showerror("Errore", f"Non riesco ad avviare Python:\n{e}")
            return
        self._occupato(True)

    def ferma(self) -> None:
        if self.processo and messagebox.askyesno(
                "Ferma", "Fermo il lavoro? La parte già fatta resta in cache: premendo di nuovo «Avvia» "
                         "riprende da dove era."):
            self.scrivi(">>> Fermato a mano.")
            self.processo.ferma()

    def chiudi(self) -> None:
        if self.processo:
            if not messagebox.askyesno("Esci", "C'è un lavoro in corso. Lo fermo ed esco?"):
                return
            self.processo.ferma()
        self.root.destroy()

    def _occupato(self, occupato: bool) -> None:
        stato = ["disabled"] if occupato else ["!disabled"]
        for w in (self.btn_avvia, self.btn_installa, self.spin_max, self.chk_pulisci, *self.btn_lezioni):
            w.state(stato)
        if WINDOWS:
            self.chk_spegni.state(stato)
        self.combo_scheda.state(["disabled"] if occupato else ["!disabled", "readonly"])
        self.combo_lingua.state(["disabled"] if occupato else ["!disabled", "readonly"])
        self.btn_ferma.state(["!disabled"] if occupato else ["disabled"])

    # ---------------------------------------------------------------- eventi dal processo
    def _svuota_eventi(self) -> None:
        try:
            while True:
                evento = self.eventi.get_nowait()
                if evento[0] == "output":
                    for riga in evento[1]:
                        self._riga_finita(riga)
                    if evento[2] is not None:
                        self._riga_corrente(evento[2])
                elif evento[0] == "fine":
                    self._fine(evento[1])
                elif evento[0] == "scheda_rilevata":
                    scrivi_scheda(evento[1])
                    self.scrivi(f"Scheda grafica rilevata: {evento[1]} (salvata in {al.IMPOSTAZIONI.name}; "
                                "se è sbagliata cambiala dal menu).")
                    self.aggiorna_scheda()
        except queue.Empty:
            pass
        self.root.after(100, self._svuota_eventi)

    def _riga_finita(self, riga: str) -> None:
        self.scrivi(riga)
        testo = riga.strip()
        m = RE_VIDEO.match(testo)
        if m and self.tipo_lavoro == "coda":
            self.indice_corrente = self._indice_per_nome(m.group(3), int(m.group(1)) - 1)
            if self.indice_corrente is not None:
                self.lezioni[self.indice_corrente].stato = "in corso"
                self.aggiorna_tabella()
            self.lbl_video.configure(text=f"Video {m.group(1)} di {m.group(2)}: {m.group(3)}")
            self.lbl_fase.configure(text="")
            self.barra.configure(value=0)
            return
        m = RE_FASE.match(testo)
        if m:
            self.lbl_fase.configure(text=f"Fase {m.group(1)} di 4: {m.group(2)}")
            self.lbl_corrente.configure(text="")
            self.barra.configure(value=0)
            return
        if testo.startswith("Problemi nella coda"):
            self.problemi_coda.append(testo)
        elif self.problemi_coda and testo.startswith("- "):
            self.problemi_coda.append(testo)
        if testo.startswith("Riepilogo coda"):
            self.in_riepilogo = True
        elif self.in_riepilogo:
            self._esito(riga)
        elif testo.startswith("Benchmark") or testo.startswith("Installazione"):
            self.lbl_fase.configure(text=testo)
        elif testo.startswith("completato ("):
            self.barra.configure(value=100)

    def _riga_corrente(self, riga: str) -> None:
        self.lbl_corrente.configure(text=riga.strip()[:140])
        pct = percentuale(riga)
        if pct is not None:
            self.barra.configure(value=pct)

    def _indice_per_nome(self, nome: str, predefinito: int) -> int | None:
        if 0 <= predefinito < len(self.lezioni) and self.lezioni[predefinito].video.name == nome:
            return predefinito
        return next((i for i, l in enumerate(self.lezioni) if l.video.name == nome), None)

    def _esito(self, riga: str) -> None:
        """Righe del riepilogo: '  <esito>  <durata>   <nome video>'."""
        testo = riga.strip()
        for esito in ESITI:
            if testo.startswith(esito):
                for l in self.lezioni:
                    if riga.rstrip().endswith("   " + l.video.name):
                        l.stato = "completata" if esito == "ok" else (
                            "già completa" if esito.startswith("già") else "ERRORE (vedi registro)")
                        self.errori += esito == "ERRORE"
                self.aggiorna_tabella()
                return

    def _fine(self, codice: int) -> None:
        self.processo = None
        self._occupato(False)
        durata = al.durata_testo(time.time() - self.inizio)
        if self.tipo_lavoro == "installazione":
            self.aggiorna_scheda()
            ok = codice == 0
            self.lbl_video.configure(text="Installazione completata." if ok else f"Installazione fallita (codice {codice}).")
            if not ok:
                messagebox.showerror("Installazione", "L'installazione non è riuscita: guarda il registro.")
            return
        for l in self.lezioni:  # video rimasti a metà (fermato a mano o errore prima del riepilogo)
            if l.stato in ("in corso", "in coda"):
                l.stato = "interrotta (riprende)" if l.stato == "in corso" else "da fare"
        self.aggiorna_tabella()
        self.aggiorna_scheda()  # il benchmark potrebbe essere appena stato fatto
        if self.problemi_coda:
            self.lbl_video.configure(text="La coda non è partita: ci sono problemi.")
            messagebox.showerror("Problemi nella coda", "\n".join(self.problemi_coda))
        elif codice == 0:
            if self.errori:
                self.lbl_video.configure(text=f"Finito in {durata}, ma {self.errori} video in ERRORE: cerca il motivo "
                                              "nel registro, poi premi «Avvia» per riprovare.")
            else:
                self.lbl_video.configure(text=f"Finito in {durata}. Doppio clic su una lezione per aprire i risultati.")
            self.barra.configure(value=100)
            self.lbl_fase.configure(text="")
            self.lbl_corrente.configure(text="")
        else:
            self.lbl_video.configure(text=f"Interrotto dopo {durata} (codice {codice}). "
                                          "Premi «Avvia» per riprendere.")

    def _orologio(self) -> None:
        if self.processo:
            self.lbl_tempo.configure(text="trascorso " + al.hms(time.time() - self.inizio))
        self.root.after(1000, self._orologio)

    def scrivi(self, testo: str) -> None:
        self.registro.configure(state="normal")
        self.registro.insert("end", testo + "\n")
        righe = int(self.registro.index("end-1c").split(".")[0])
        if righe > MAX_RIGHE_REGISTRO:
            self.registro.delete("1.0", f"{righe - MAX_RIGHE_REGISTRO}.0")
        self.registro.see("end")
        self.registro.configure(state="disabled")


def main() -> None:
    if WINDOWS:
        try:  # testo nitido sugli schermi ad alta risoluzione
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
