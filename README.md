# Video Deconstructor

Trasforma la registrazione di una videolezione di programmazione (MP4, schermo condiviso, fino a 6+ ore)
in materiale di studio: **trascrizione** del parlato, **schermate** salvate solo quando lo schermo cambia
davvero, **testo e codice letti con l'OCR** e un **file Markdown unificato** con parlato e codice in ordine
di tempo, pensato per essere letto da una persona o passato a un'AI che ne ricava appunti.

Tutto gira **in locale su Windows**: nessun servizio cloud, nessuna API a pagamento.

> Il progetto è nato per lezioni di C# / ASP.NET Core / Entity Framework / Azure registrate con OBS
> (Visual Studio, Swagger, portale Azure, browser), ma non presuppone un layout fisso dello schermo.

---

## Indice

1. [Cosa produce](#cosa-produce)
2. [Installazione](#installazione)
3. [Uso](#uso)
4. [Come funziona (pipeline)](#come-funziona-pipeline)
5. [Struttura del repository](#struttura-del-repository)
6. [Cache e ripresa](#cache-e-ripresa)
7. [Tutte le opzioni](#tutte-le-opzioni)
8. [Scelte tecniche e problemi già risolti](#scelte-tecniche-e-problemi-già-risolti)
9. [Limiti noti e idee](#limiti-noti-e-idee)
10. [Lavorare sul codice](#lavorare-sul-codice)

---

## Cosa produce

Per ogni video crea una cartella (predefinita: `<nome video>_analisi\` accanto al video):

| File | Contenuto |
|---|---|
| `trascrizione.txt` | parlato a paragrafi, ognuno con `[hh:mm:ss]`; si va a capo dopo una pausa ≥ 2 s o dopo ~60 s |
| `trascrizione.srt` | sottotitoli con i tempi di ogni frase (apribili con VLC insieme al video) |
| `frame\frame_NNNN_HHhMMmSSs.png` | schermate a piena risoluzione, il nome contiene il momento del video |
| `codice_estratto.txt` | testo OCR di ogni schermata: codice con numeri di riga, oppure testo diviso per zone |
| `indice.csv` | elenco frame (`file;tempo;confidenza;incerto`, separatore `;`, si apre con Excel) |
| `lezione_unificata.md` | **file principale**: parlato e schermate intercalati per tempo, codice in blocchi ```` ```csharp ````, modifiche successive in ```` ```diff ```` |
| `README_analisi.md` | riepilogo: durata, parametri usati, frame scartati e perché, tempi di elaborazione |
| `_temp\` | cache di lavoro (vedi [Cache e ripresa](#cache-e-ripresa)); si può cancellare a lavoro finito |

`prompt_analisi_lezione.md` è un prompt pronto per far analizzare questi file a un'AI (spiega le
convenzioni di formato e gli errori tipici di OCR e trascrizione).

---

## Installazione

Requisiti: **Windows 10/11**, Python **3.12**, ffmpeg, ~3 GB liberi (modelli + ambiente Python).
Consigliata una GPU (AMD, NVIDIA o Intel): sulla CPU la trascrizione è molto più lenta.

```powershell
winget install --id Python.Python.3.12 --scope user
winget install --id Gyan.FFmpeg
```

Chiudi e riapri il terminale, poi dalla cartella del progetto:

```powershell
py -3.12 -m venv venv_lezione
.\venv_lezione\Scripts\python.exe -m pip install -r requirements.txt
.\venv_lezione\Scripts\python.exe analizza_lezione.py --installa
```

- `venv_lezione\` è l'ambiente Python del progetto (non va su GitHub: ognuno crea il suo).
- `requirements-extra.txt` è facoltativo: `easyocr` (secondo motore OCR, usato solo nei confronti, porta
  con sé PyTorch ~1 GB) e `comtypes` (solo per generare il video di prova).
- `--installa` scarica in `whisper_cpp\` i binari **ufficiali** di whisper.cpp (ggml-org, versione b5907)
  adatti alla tua scheda grafica, i modelli Whisper e il modello VAD. Va rilanciato se cambi scheda.

### Scheda grafica: `impostazioni.ini`

Al primo avvio lo script crea `impostazioni.ini` con la scheda rilevata da Windows. **Controllalo prima
di `--installa`.** È personale per ogni PC e non va su GitHub.

```ini
[gpu]
scheda = nvidia
```

| `scheda` | Per | Backend di whisper.cpp | Driver necessario |
|---|---|---|---|
| `amd` | Radeon | Vulkan: binari CPU + `ggml-vulkan.dll` dalla release ufficiale llama.cpp b13171 | AMD Software: Adrenalin Edition |
| `nvidia` | GeForce / RTX | CUDA 12.4: build ufficiale whisper.cpp (contiene già le DLL CUDA, ~740 MB) | driver NVIDIA recente (serie 550+) |
| `intel` | Arc / integrata | Vulkan (come AMD) | driver Intel Graphics |
| `cpu` | nessuna GPU | solo processore | - |

Al primo uso lo script fa un **benchmark** (1 minuto di audio su GPU e CPU) e sceglie il più veloce;
il risultato resta in `whisper_cpp\benchmark.json` e si rifà da solo se cambiano scheda, eseguibili o
parametri. Se driver o backend mancano lo script lo dice e usa la CPU, senza fermarsi.

> **Stato dei test:** collaudato su AMD Radeon RX Vega (Vulkan) e su NVIDIA GeForce GTX 1080 (CUDA, driver
> 582.78): sul video di prova il benchmark misura GPU 6,6 s e CPU 28,0 s per 60 s di audio.
> Sulla GTX 1080 il **primo** avvio di whisper-cli CUDA dopo l'installazione è stato molto più lento dei
> successivi (30 s invece di 7 s sullo stesso minuto di audio): se il primo benchmark sceglie la CPU su una
> scheda NVIDIA, rilancialo con `--rifai-benchmark`.

---

## Uso

### Interfaccia grafica (il modo più semplice)

Dopo l'installazione, **doppio clic su `avvia_gui.bat`** (oppure `.\venv_lezione\Scripts\pythonw.exe gui_lezione.py`).

1. **Scheda grafica e Whisper:** al primo avvio la GUI rileva la scheda e crea `impostazioni.ini`; se è
   sbagliata, cambiala dal menu. Poi premi **Installa / aggiorna Whisper** (equivale a `--installa`).
2. **Lezioni:** *Aggiungi video...*, eventualmente *Cambia cartella risultati...* (meglio una cartella
   corta, es. `C:\Lezioni`) e *Audio sì / no* per i video con traccia muta (`--solo-frame`).
3. **Lingua parlata:** *Italiano* o *English* (equivale a `--lingua it|en`); vale per tutti i video della coda.
4. **Avvia:** le lezioni vengono elaborate una dopo l'altra; barra e registro mostrano fase e tempo
   stimato. **Ferma** interrompe tutto; premendo di nuovo *Avvia* il lavoro riprende dalla cache.
   Doppio clic su una lezione per aprire la cartella dei risultati.

`gui_lezione.py` **non contiene la pipeline**: scrive `coda_gui.txt` e lancia
`analizza_lezione.py --coda coda_gui.txt --max N --lingua it|en [--pulisci] [--spegni]` in un sottoprocesso senza finestre,
leggendone l'output (le righe `[n/4]`, le intestazioni `[i/N] video` della coda, le righe di avanzamento
sovrascritte con `\r` e il riepilogo finale). Se cambi il formato di questi messaggi, aggiorna le
espressioni regolari `RE_*` in `gui_lezione.py`. Il registro completo resta in `coda_<data>_<ora>.log`.

### Riga di comando

Tutti i comandi sono da PowerShell nella cartella del progetto.

```powershell
# una lezione
.\venv_lezione\Scripts\python.exe analizza_lezione.py "C:\Lezioni\Lezione 01.mp4"

# risultati in una cartella scelta
.\venv_lezione\Scripts\python.exe analizza_lezione.py "C:\Lezioni\Lezione 01.mp4" --uscita "C:\Lezioni\analisi\L01"

# video senza audio (o con traccia audio muta, tipico di OBS)
.\venv_lezione\Scripts\python.exe analizza_lezione.py "C:\Lezioni\Lezione 02.mp4" --solo-frame

# lezione in inglese
.\venv_lezione\Scripts\python.exe analizza_lezione.py "C:\Lezioni\Lecture 01.mp4" --lingua en

# lezione lunga (4+ ore): alza il limite di frame
.\venv_lezione\Scripts\python.exe analizza_lezione.py "C:\Lezioni\Lezione 03.mp4" --max 400
```

> PowerShell: se il **primo** elemento del comando è un percorso tra virgolette (perché contiene spazi)
> serve `&` davanti: `& "C:\percorso con spazi\python.exe" analizza_lezione.py ...`.

### Coda di video (es. di notte)

Copia `coda_esempio.txt` in un tuo file (es. `coda.txt`) e scrivi un video per riga, tra virgolette;
dopo il percorso puoi aggiungere opzioni valide solo per quel video:

```
"C:\Lezioni\Lezione 01.mp4" --uscita "C:\Lezioni\analisi\L01"
"C:\Lezioni\Lezione 02.mp4" --uscita "C:\Lezioni\analisi\L02" --solo-frame
```

```powershell
.\venv_lezione\Scripts\python.exe analizza_lezione.py --coda coda.txt --max 400 [--spegni]
```

- Le opzioni nel comando valgono per tutti; quelle nel file si aggiungono e, se ripetute, vincono.
- **Prima di partire controlla tutto il file** (video esistenti, opzioni valide, cartelle di uscita diverse)
  e si ferma subito se qualcosa non va.
- Ogni video gira in un **processo separato**, uno alla volta: se uno va in errore la coda prosegue.
- Impedisce la sospensione automatica di Windows finché lavora (non quella del coperchio del portatile).
- Accanto al file della coda scrive `coda_<data>_<ora>.log` con tutto l'output e un riepilogo finale.
- Rilanciando la stessa coda: le lezioni completate vengono saltate, quella interrotta riprende.
- `--spegni`: a fine coda spegne il PC dopo 2 minuti (annullabile con `shutdown /a`).
- Tieni corti i percorsi di uscita: Windows di norma non gestisce percorsi oltre **260 caratteri** e i file
  in `_temp\` aggiungono ~45 caratteri al nome della cartella.

### Glossario

`glossario.txt` contiene termini tecnici (uno per riga) passati a Whisper come prompt iniziale: Whisper
tende così a scrivere `JWT`, `DbContext`, `IConfiguration` invece di storpiarli. È un suggerimento, non una
correzione. Whisper legge al massimo ~224 token di prompt: meglio pochi termini che sbaglia davvero.
Il glossario non influisce sull'OCR. Prima dei termini lo script mette una breve frase di contesto nella
lingua della lezione (`CONTESTO` in `analizza_lezione.py`, scelta con `--lingua`); il glossario invece è
lo stesso per tutte le lingue.

### Video di prova

```powershell
.\venv_lezione\Scripts\python.exe -m pip install -r requirements-extra.txt   # serve comtypes
.\venv_lezione\Scripts\python.exe test_lezione\genera_video_prova.py
.\venv_lezione\Scripts\python.exe analizza_lezione.py test_lezione\lezione_prova.mp4
```

In `test_lezione\` ci sono già tre file piccoli e sintetici (nessun contenuto reale): `lezione_prova.mp4`
(~1 min, voce sintetica italiana + schermate C# in stile Visual Studio con finta webcam),
`prova_solo_video.mp4` (stesso video senza audio) e `prova_solo_audio.mp3`.

---

## Come funziona (pipeline)

Tutto il codice è in `analizza_lezione.py` (un solo file, ~1750 righe, commenti e messaggi in italiano).

### 1. Audio e trascrizione (`trascrivi`)

1. ffmpeg estrae l'audio mono 16 kHz (`_temp\audio_16k.wav`) e lo divide in **pezzi da 30 minuti**
   (`--pezzo-minuti`), così un'interruzione costa al massimo un pezzo.
2. **Benchmark** GPU/CPU una volta sola (vedi sopra). Modelli: `large-v3-q5_0` su GPU (più accurato),
   `large-v3-turbo-q8_0` su CPU (più veloce).
3. Ogni pezzo passa a `whisper-cli.exe` con: lingua `it`, beam search 5, prompt = frase di contesto +
   glossario, **VAD Silero** (trascrive solo dove qualcuno parla: niente tempo perso sui silenzi e niente
   frasi inventate tipo "Sottotitoli a cura di..."), uscita JSON. La percentuale viene letta dallo stderr.
4. **Riparazione dei loop** (`inizio_loop`, `ripara_loop`): Whisper a volte entra in loop e ripete la
   stessa frase fino alla fine del pezzo, perdendo il parlato vero (in una lezione erano spariti 38
   minuti). Se trova ≥3 frasi identiche consecutive per ≥60 s, taglia l'audio da quel punto con ffmpeg e
   lo ritrascrive con `-mc 0 --carry-initial-prompt` (senza il testo precedente come contesto, che è la
   causa del loop, ma tenendo il glossario). Fino a 3 tentativi per pezzo; vale anche per pezzi già
   trascritti in passato.
5. Filtro delle frasi "fantasma" tipiche di Whisper sui silenzi (`ALLUCINAZIONI`) e scrittura di
   `.srt` e `.txt` (paragrafi: `paragrafi()`).

Se il video non ha una traccia audio la trascrizione viene saltata da sola. Con una traccia muta (OBS)
usare `--solo-frame`.

### 2. Scelta dei frame (`analizza_scene`, `scegli_tempi`)

L'obiettivo è salvare **una schermata ogni volta che il contenuto cambia in modo significativo**, non
una ogni N secondi.

1. ffmpeg decodifica il video a **2 fps**, in scala di grigi e ridotto a 480 px di larghezza.
2. L'immagine è divisa in celle; il cambiamento tra due fotogrammi si misura come **quota di celle con
   testo cambiato**. Le celle che cambiano di continuo (webcam, video, animazioni) vengono riconosciute
   come "dinamiche" ed escluse dal calcolo.
3. Un momento è candidato quando lo schermo resta **fermo per 3 s** (`--stabile-secondi`) dopo un
   cambiamento ≥ `--soglia` (0.05 = 5% del testo).
4. **Soglia adattiva:** se i candidati superano `--max` × 1,2 la soglia sale (×1,3 per volta); se sono
   meno di uno ogni 4 minuti scende.
5. **Frame forzato** se per 5 minuti (`--forza-ogni-secondi`) non si salva nulla.

Con `--modo intervallo` invece salva un frame ogni `--intervallo-secondi`.

### 3. Estrazione, scarti e OCR (`elabora_frame`)

1. ffmpeg estrae ogni candidato a **piena risoluzione** (`_temp\candidati\`). `--ritaglia x,y,l,a` tiene
   solo un'area (utile per lezioni con layout fisso).
2. Scarti: frame **quasi neri**, **sfocati** (varianza del Laplaciano < 15), **identici al precedente**
   nei pixel.
3. **OCR** con `rapidocr-onnxruntime` (CPU): scala di grigi, ingrandimento 2×, inversione dei colori per
   i temi scuri, `det_limit_side_len=1280`, soglie basse per non perdere testo piccolo. Il risultato
   sono **riquadri** (testo + posizione), salvati in cache `_temp\ocr\*.json`. Pulizia: normalizzazione
   NFKC e correzione dei caratteri cinesi/giapponesi che l'OCR confonde con simboli ASCII.
4. Scarto dei frame con **testo quasi identico** (≥ 98%) al precedente, poi riduzione uniforme nel tempo
   se sono ancora più di `--max`.

### 4. Struttura del testo dello schermo (`struttura_schermate`) — indipendente dal layout

Non usa coordinate fisse: ricava la struttura da ogni schermata.

- **Zona codice:** cerca la **colonna dei numeri di riga** dell'editor (≥4 numeri allineati a destra,
  ≥70% crescenti); il codice è a destra di quella colonna fino al primo grande spazio vuoto verticale.
  Il codice viene ricostruito riga per riga con il numero di riga e l'indentazione misurata dall'inizio
  del codice (`zona_codice`, `ricostruisci_codice`).
- **Altre zone:** il resto dei riquadri viene raggruppato in blocchi vicini (union-find, `zone()`):
  schede aperte, Esplora soluzioni, browser, Swagger...
- **Interfaccia ripetuta:** un riquadro con lo stesso testo nella stessa posizione (griglia 40×40) in
  almeno metà dei frame è "interfaccia" (menu, barre) e viene mostrato solo la prima volta. Nei frame con
  codice, il testo intorno che non è cambiato rispetto al frame precedente viene omesso.
- Se non trova un editor, il frame è marcato "editor non riconosciuto" e il testo è diviso per zone
  (succede legittimamente con browser, portale Azure, Swagger).

### 5. Scrittura dei risultati (`scrivi_ocr`, `scrivi_unificata`, `scrivi_readme`)

- Se il codice di una schermata è simile (> 85%) a quello della precedente, viene scritto solo il
  **diff** (`+`/`-`), altrimenti il codice intero.
- `lezione_unificata.md` intercala i paragrafi della trascrizione e le schermate per tempo.

### Modalità coda (`esegui_coda`)

`main()` → se c'è `--coda` o più di un video, `esegui_coda()` legge e valida tutte le righe
(`leggi_coda`, stesso parser argparse), poi per ogni video lancia **lo stesso script** in un sottoprocesso
(`esegui_lavoro`) con le opzioni comuni + quelle della riga. L'output del figlio va sia sulla console sia
nel `.log` (le righe di avanzamento sovrascritte con `\r` sono ridotte al valore finale). La singola
analisi è `analizza(args)`.

---

## Struttura del repository

```
analizza_lezione.py         tutto il programma
gui_lezione.py              interfaccia grafica (Tkinter): lancia analizza_lezione.py --coda
avvia_gui.bat               doppio clic per aprire la GUI senza console
requirements.txt            dipendenze Python indispensabili
requirements-extra.txt      dipendenze facoltative (easyocr, comtypes)
glossario.txt               termini tecnici per Whisper (condiviso)
coda_esempio.txt            modello per le code di video
prompt_analisi_lezione.md   prompt per far analizzare i risultati a un'AI
test_lezione/
    genera_video_prova.py   genera il video di prova sintetico
    lezione_prova.mp4, prova_solo_video.mp4, prova_solo_audio.mp3
```

Creati sul PC e **esclusi da Git** (`.gitignore`):

```
venv_lezione/               ambiente Python
whisper_cpp/                binari whisper.cpp (cpu/, blas/, vulkan/ o cuda/), modelli/, benchmark.json
impostazioni.ini            scheda grafica di questo PC
ocr_scelta.json, test_ocr/  risultato e immagini del confronto tra motori OCR
coda*.txt, coda_*.log       code personali e loro registri
*_analisi/, *.mp4 ...       risultati e lezioni (non vanno MAI nel repository)
```

---

## Cache e ripresa

Ogni fase salva il proprio lavoro in `<uscita>\_temp\` e lo riusa:

| File in `_temp\` | Contenuto | Riuso |
|---|---|---|
| `stato.json` | video (percorso + dimensione), pezzi, lingua, dispositivo, soglia usata, scarti | se il video cambia, `_temp` viene ricreato; se cambia `--lingua`, la trascrizione si rifà |
| `audio_16k.wav`, `pezzi\` | audio estratto e diviso | |
| `trascrizioni\pezzo_NNN.json` | uscita di Whisper per pezzo | i pezzi presenti non vengono ritrascritti |
| `analisi_scene.npz` | miniature e tempi dell'analisi a 2 fps | l'analisi delle scene non si ripete |
| `candidati\c_<ms>.png` | frame a piena risoluzione | non si riestraggono |
| `ocr\<file>.json` | riquadri OCR (`versione: 2`) | l'OCR si rifà solo per frame nuovi o versione diversa |

- **Interruzione** (Ctrl+C, crash, corrente): rilancia lo stesso comando, riprende da dove era.
- **Cambiare parametri** (es. `--max 400`) con `_temp\` presente: rifà solo ciò che serve, di solito in
  pochi minuti invece di ore.
- Un'analisi è considerata **completa** se esistono `README_analisi.md` e nessun `_temp\`. Con `_temp\`
  presente, rilanciare rielabora (velocemente, dalla cache). `--pulisci` cancella `_temp\` a fine lavoro.

---

## Tutte le opzioni

| Opzione | Default | Significato |
|---|---|---|
| `video ...` | | uno o più file video (più di uno = coda) |
| `--uscita "cartella"` | `<video><suffisso>` | dove salvare i risultati |
| `--suffisso` | `_analisi` | finale del nome della cartella di uscita se non si usa `--uscita` |
| `--coda file.txt` | | elabora i video elencati nel file, uno dopo l'altro |
| `--spegni` | | con la coda: spegne il PC alla fine |
| **Trascrizione** | | |
| `--lingua` | it | lingua parlata nella lezione: `it` (italiano) o `en` (inglese) |
| `--pezzo-minuti` | 30 | durata dei pezzi audio |
| `--modello` | auto | nome modello GGML (senza `ggml-` e `.bin`); auto = `large-v3-q5_0` GPU, `large-v3-turbo-q8_0` CPU |
| `--dispositivo` | auto | `gpu` / `cpu` per forzare; auto = benchmark |
| `--rifai-benchmark` | | ripete il confronto GPU/CPU |
| `--thread` | metà dei core | thread CPU di Whisper |
| `--beam` | 5 | beam search (1 = più veloce, meno accurato) |
| `--no-vad` | | disattiva il VAD Silero |
| `--pausa-secondi` | 2.0 | pausa che manda a capo nel `.txt` |
| **Frame** | | |
| `--modo` | scene | `scene` oppure `intervallo` |
| `--soglia` | 0.05 | quota di testo cambiata per un nuovo frame (punto di partenza, adattata) |
| `--stabile-secondi` | 3.0 | quanto lo schermo deve restare fermo |
| `--soglia-stabilita` | 0.0002 | frazione di pixel cambiati sotto cui lo schermo è "fermo" |
| `--forza-ogni-secondi` | 300 | frame forzato se per tanto tempo non si salva nulla |
| `--fps-analisi` | 2.0 | fotogrammi al secondo dell'analisi delle scene |
| `--intervallo-secondi` | 30 | passo per `--modo intervallo` |
| `--max` | 250 | limite di frame (400 consigliato per lezioni di 4 ore) |
| `--ritaglia x,y,l,a` | | tiene solo quest'area dello schermo |
| `--soglia-sfocatura` | 15.0 | varianza del Laplaciano minima |
| **OCR** | | |
| `--ocr` | auto | `rapidocr` / `easyocr`; auto = il migliore nel confronto (`ocr_scelta.json`) |
| `--scala-ocr` | 2.0 | ingrandimento prima dell'OCR |
| `--soglia-confidenza` | 0.80 | sotto questa media il frame è "OCR incerto" |
| **Varie** | | |
| `--pulisci` | | cancella `_temp\` a fine analisi |
| `--solo-trascrizione` / `--solo-frame` | | esegue solo una parte |
| `--installa` | | scarica whisper.cpp e i modelli per la scheda di `impostazioni.ini` |
| `--test-ocr` | | rifà il confronto tra motori OCR |

---

## Scelte tecniche e problemi già risolti

Cose scoperte provando, utili prima di cambiare il codice:

- **whisper.cpp invece di openai-whisper/faster-whisper:** gira su GPU AMD via Vulkan senza CUDA/ROCm, e
  su NVIDIA via CUDA, con binari ufficiali pronti per Windows. I binari Windows ufficiali non includono
  Vulkan: si usa `ggml-vulkan.dll` della release ufficiale di llama.cpp b13171, compatibile con
  whisper.cpp b5907 (stesso progetto ggml; **non aggiornare una delle due versioni senza l'altra**).
- **L'opzione `-ot` (offset) di whisper-cli con il VAD attivo dà risultati sbagliati** (salta quasi alla
  fine): per trascrivere da un certo punto si taglia l'audio con ffmpeg (`-ss t -c copy` sul WAV, preciso
  e senza perdite).
- **Loop di Whisper:** vedi la riparazione sopra. `-mc 0` da solo farebbe perdere il glossario: serve
  anche `--carry-initial-prompt`.
- **rapidocr** ha battuto easyocr nel confronto su codice C# (99,7% contro 98,0% di caratteri corretti,
  4 s contro 17 s per immagine).
- **Niente coordinate fisse per l'OCR:** le lezioni hanno layout diversi (Teams, OBS, webcam, zoom
  diversi); la struttura si ricava dalla colonna dei numeri di riga e dalla vicinanza dei riquadri.
  `--ritaglia` esiste ma va deciso lezione per lezione.
- **Coda in sottoprocessi:** isola errori, `sys.exit()` e memoria di ogni video.
- **Percorsi lunghi:** con nomi di lezione molto lunghi i file in `_temp\` superano 260 caratteri e
  ffmpeg/Whisper falliscono: usare `--uscita` con nomi brevi.
- **Console Windows:** l'output è forzato in UTF-8; nei sottoprocessi `PYTHONIOENCODING=utf-8`; nel log
  le righe finiscono con `\r\n` (attenzione quando si separano le righe di avanzamento con `\r`).

---

## Limiti noti e idee

- Solo **Windows** (binari `.exe`, controlli su `System32`, `shutdown`, voce SAPI del video di prova).
- Percorso **NVIDIA/CUDA non ancora collaudato** su hardware reale.
- Nella trascrizione riparata dopo un loop la punteggiatura è più povera.
- L'OCR perde spesso gli spazi nel testo con font proporzionali (pagine web).
- Con `--solo-frame` `README_analisi.md` elenca comunque `trascrizione.txt/.srt` tra i file.
- Pensato per lezioni con **codice**: con slide o scrittura a mano funziona (frame + trascrizione), ma la
  parte "codice" non si attiva.
- Idee non ancora fatte: glossario per corso (`--glossario file`), opzione `--ocr nessuno`, supporto
  Linux/macOS.

---

## Lavorare sul codice

- Lingua: **italiano** per nomi di funzioni e variabili, commenti, messaggi e documentazione.
- Mantenere la **riprendibilità**: ogni fase lunga deve scrivere la sua cache in `_temp\` e saltare il
  lavoro già fatto; le scritture importanti sono atomiche (`scrivi_atomico`, `.tmp` + `os.replace`).
- Se cambia il formato della cache OCR, aumentare `versione` (oggi 2) così le vecchie cache si rifanno.
- Prova rapida dopo una modifica (~1-2 minuti):

  ```powershell
  .\venv_lezione\Scripts\python.exe -m py_compile analizza_lezione.py
  .\venv_lezione\Scripts\python.exe analizza_lezione.py test_lezione\lezione_prova.mp4 --uscita "$env:TEMP\prova_vd"
  .\venv_lezione\Scripts\python.exe analizza_lezione.py test_lezione\prova_solo_video.mp4 --uscita "$env:TEMP\prova_vd2"
  ```

  Atteso sul video di prova: 4 frame, codice con numeri di riga, ~9 segmenti di trascrizione.
- Non mettere mai nel repository lezioni, risultati o file con percorsi personali.
