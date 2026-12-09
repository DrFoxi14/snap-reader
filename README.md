# snap-reader

Behringer WING `.snap` → readable JSON / Markdown / plain text.

**Web:** https://drfoxi14.github.io/snap-reader/ — tragi fișierul `.snap`
acolo și descarci `.txt` / `.json` / `.md`. Totul rulează în browser,
fișierul nu se trimite nicăieri.

Un fișier `.snap` de la WING-EDIT e deja JSON, dar e ~366 KB de date
dense și criptice: `fdr: -2.399999619`, `-144` în loc de `-inf`,
nume goale, chei ca `peq`, `dynsc`, `ptap`. Niciun AI textual nu-l
citește bine așa.

Readerul ăsta îl transformă în ceva lizibil:

- `scena.readable.json` — curat, cu nume expandate, doar valori
  care contează (pentru upload / analiză structurată)
- `scena.md` — rezumat cu tabele, pentru oameni
- `scena.txt` — text compact, cel mai bun de lipit direct în
  ChatGPT / Claude / Gemini / Grok

## Folosire

```bash
python3 snap_reader.py scena.snap
python3 snap_reader.py scena.snap --out out/
python3 snap_reader.py scena.snap --txt-only    # doar .txt
python3 snap_reader.py scena.snap --json-only   # doar .json
python3 snap_reader.py scena.snap --full        # păstrează și valorile default
```

Fără dependințe, doar Python 3 din standard library.

## Ce face, pe scurt

- rotunjește la 2 zecimale (`-2.399999619` → `-2.4`), `-144 dB` → `-inf`
- rezolvă numele canalelor din eticheta intrării fizice
  (`CH1`, sursa `A1` → `Cor`), pentru că în `.snap` numele
  canalului e de obicei gol, iar eticheta reală stă în `io.in`
- rezolvă tagurile DCA `#D1..#D16` în nume (`DCA1 COR`,
  `DCA2 Amvon`, `DCA9 ORCHESTRA` …) și numerele BUS / MAIN / MTX
  în numele lor (`BUS5 IEM Alb`, `MAIN2 BALCON` …)
- păstrează doar ce contează: benzi EQ cu gain diferit de 0,
  senduri pornite, FX-uri cu model diferit de `NONE`,
  compresor / gate doar dacă sunt pornite
- sendurile mai slabe de -60 dB sunt omise (sunt pornite în
  fișier, dar practic inaudibile); cu `--full` le păstrează
- benzile EQ sunt sortate după frecvență, nu în ordinea brută
  din fișier
- modelele de dinamică diferă (COMP are thr/ratio, LA are
  ingain/peak, L100 are ingain/gr, gate DS902 are f/range),
  așa că sunt păstrați toți parametrii modelului, nu o listă fixă
- v1.1.0: secțiune INPUTS cu preamp gain, phantom 48V și
  polaritate pe fiecare intrare; Q-ul la toate benzile EQ
  (și în `.txt`, nu doar în JSON); inserturi pre/post și
  delay-ul de intrare pe canale; secțiune OUTPUT PATCHING
  (ce ieșire fizică primește ce bus/main/matrice) și SYSTEM
  (delay-urile de monitor și cardul WING-LIVE, 32-track record).
  Ce NU e în niciun `.snap` și nu poate scoate nimeni de acolo:
  modelele boxelor/subwooferelor, microfoanelor, poziționarea
  lor și înregistrări audio — astea vin din sală, nu din mixer.
- v1.1.1 (audit complet al fișierului, cheie cu cheie):
  delay-ul de ieșire pe bus/main/matrice (aliniere difuzoare)
  și flagul mono; în SYSTEM: sample rate 48 kHz, ceas intern,
  USB 48/48, recorder USB 24-bit/4 canale, automix X/Y.
  Verificat că restul lipsește pe motiv, nu din greșeală:
  sidechain-uri (toate OFF/SELF), peq (nefolosit în scenă),
  mute groups (toate default), setări de editor/monitoring
  (ce_data, RTA, solo, layer-e) — nu schimbă sunetul.

## Exemplu — `Multumirii.snap` (BISERICA-TABOR)

```
Multumirii.snap (366 KB) ->
  Multumirii.readable.json (143 KB)
  Multumirii.md (33 KB)
  Multumirii.txt (35 KB)
```

40 canale (9 muted), 16 busuri, 4 mainuri, 8 matrici, 12 FX active.
Din `.txt`:

```
CH1 Cor (A1) fader -2.4 dB pan -14 DCA: DCA1 COR
  Filter: low-cut 188.81 Hz
  EQ (STD): 262.89 Hz -12.4 dB, 660.36 Hz -10.3 dB, ...
  Comp (COMP): thr=-28, ratio=3, ...
  Sends bus: BUS3 Monitor 3 -43.8 dB PRE, BUS4 Monitor 4 -13 dB PRE
  Sends matrix: MTX6 Mama si Copil -0.5 dB POST, MTX7 Reverb Send 0.3 dB POST
  Sends main: MAIN1 MAIN 0 dB, MAIN2 BALCON 1.3 dB, MAIN4 Live 4 dB
```

## Ce NU face

- nu rescrie `.snap`-ul și nu-l trimite înapoi pe mixer
- nu ghicește nume pe care fișierul nu le are: canalele fără
  etichetă pe intrare rămân `CH13` etc., cu sursa (`A15`)
