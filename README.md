# FreqAI Arena

[Magyar](#magyar) | [English](#english)

---

<a id="magyar"></a>
## Magyar

### Mi ez a projekt?

A **FreqAI Arena** egy saját kriptós tesztrendszer és kereskedőbot-csomag **Ubuntu asztali (Desktop) szerverre**:
- **12 saját stratégia** versenyez egymással **6 AI-modellel** és **3 kilépési szabállyal** elosztott tesztelésben.
- A jelenlegi győztest futtatja a **Binance Demo USD-M Futures** bot a **8080-as porton**:
  - Stratégia: generikus `GrokArenaFuturesGenericV1` (dinamikusan tölti az `active_winner_futures.json` alapján mind a 12 saját stratégia × 6 AI-modell × 3 kilépés bármelyikét; jelenlegi alap győztes: **EMA Trend Pullback** `s03_ema_trend_pullback`)
  - AI-szűrő: **CatBoost** (belépési küszöb: `0.60`)
  - Kilépés: `be_trail` (3 másodpercenkénti ellenőrzés, legfeljebb 72 órás tartás)
- **Automatikus heti Aréna-újrateszt (`freqtrade-arena-weekly.timer`, minden vasárnap 23:00):** 330 napos kiválasztási + legutóbbi 90 napos ellenőrző ablakon újraversenyezteti mind a 12 stratégiát (elosztva a LAN/Tailscale gépeken). Győztest csak a kódolt szabályok teljesülése esetén vált (és csak a demo boton); hibás vagy félbeszakadt teszt megtartja az aktuális győztest; váltáskor a nyitott pozíciókat nem zárja le erőszakkal, hiba esetén automatikusan visszaáll (rollback).
  - Pénzkezelés: 1× tőkeáttétel (Long + Short, isolated), 20 top USDC Futures pár, az egyenleg 97%-a, legfeljebb 5 nyitott pozíció.
- **Az éles kereskedőbot (`freqtrade-arena-live.service`) alapból KI VAN KAPCSOLVA és LE VAN TILTVA.** A telepítő soha nem indítja el az éles kereskedést.
- **A szerver egyedül is mindent elvégez** (kereskedés, adatbázis, koordinálás, tesztek, havi AI-újratanítás, automatikus indulás újraindítás után). A helyi hálózaton lévő Windows és Linux gépek csak gyorsítják a teszteket, de sosem kötelezőek.

> **Őszinte megjegyzés az eredményekről:** A múltbeli teszt eredménye (kiválasztási időszak: +20,50%, ellenőrző hónapok: +16,25%, 5,85% visszaesés) túlnyomórészt eső piacon, short pozíciókkal született. Éles pénzes eredmény még nincs. **Ez nem pénzügyi tanácsadás.**

---

### 1. Új szerver telepítése egy kattintással (hardverhiba / költözés esetén)

A telepítő és az ellenőrző program minden üzenetet **egyszerű angol nyelven** ír ki (`[OK]` / `[FAIL]` listával). Alább minden fontos angol üzenet magyar magyarázata is szerepel.

#### Előkészület
1. Telepíts egy friss **Ubuntu Desktop** rendszert (64 bites, ajánlott legalább 4 GB RAM és 4 GB szabad tárhely).
2. Töltsd le ezt a projektet:
   ```bash
   git clone <REPO_URL> ~/freqai-arena
   cd ~/freqai-arena
   ```
3. Kattints jobb gombbal a `Start-FreqAI-Arena.desktop` fájlra és válaszd az **Allow Launching** *(Indítás engedélyezése)* menüpontot, majd kattints rá duplán — vagy indítsd terminálból:
   ```bash
   ./start.sh
   ```

#### Mit csinál a telepítő automatikusan?
1. **Előellenőrzés (Preflight):** ellenőrzi az operációs rendszert, processzor-architektúrát, RAM-ot, szabad tárhelyet, internetkapcsolatot, portokat (`5432`, `8080`, `8091`) és a már telepített programokat.
2. **Hiányzó függőségek telepítése:** csak azt telepíti, ami hiányzik (`git`, `curl`, `postgresql`, `sqlite3`, `openssl`, `tailscale`, `uv`, Python 3.12 virtuális környezet), pontosan a jelenlegi szerver csomagverzióival (`requirements-lock.txt`).
3. **Beállítás (Configure):** beállítja a PostgreSQL adatbázist (`freqai_arena` és `freqai_hub`, helyi hálózati és Tailscale hozzáféréssel), bemásolja mind a 12 stratégiát, a generikus `GrokArenaFuturesGenericV1` stratégiát, a heti Aréna-újratesztet (`freqtrade-arena-weekly.timer`, vasárnap 23:00), a koordinátort, az orchestratort, a helyi workert, az AI API gateway-t, a BNB díjfigyelőt, a havi AI-újratanítást, a pillanatkép-mentőt, a kijelzőt (dashboard autostart) és a `loginctl enable-linger` automatikus újraindulást.
4. **Automatikus adatletöltés és AI-betanítás üres gépen (mentés nélkül is):** ha nincs visszaállított mentés (vagy hiányzik a győztes modellje), a telepítő automatikusan letölti a top 20 USD-M Futures pár történeti adatait a Binance nyilvános végpontjairól (`data.binance.vision` + `fapi.binance.com`), felépíti a 1h jellemzőket (`features_1h.parquet`), és betanítja az aktív győztes modelljét — **adat és modell nélkül a demo bot soha nem indul el**. Mentés visszaállításakor megtartja a mentett modellt és frissíti az elavult adatokat.
5. **Folytathatóság megszakítás után:** a telepítő elmenti a kész lépéseket (`~/.local/share/freqai-arena/install.state`). Ha áramszünet, hálózati hiba vagy `Ctrl+C` miatt megáll, a következő indításnál onnan folytatja, ahol abbahagyta.
6. **Önellenőrzés (Verification):** a végén lefut a `./scripts/verify.sh`, amely `[OK]` / `[FAIL]` listát ad a Python csomagokról, adatbázisokról, szolgáltatásokról, időzítőkről, WebUI-ról és a biztonsági zárról (éles bot = KI).

#### Elkerülhetetlen kézi lépések (őszintén)
- **Ubuntu ikon engedélyezése:** első alkalommal a `.desktop` fájlon jobb klikk → *Allow Launching*.
- **`sudo` jelszó:** a rendszer csomagok (`apt`), a PostgreSQL és a Tailscale telepítéséhez az Ubuntu kérni fogja a felhasználói jelszavadat.
- **Mentés visszaállítása vagy Demo kulcsok:** a telepítő megkérdezi:
  - `Do you have an encrypted backup file (.tar.gz.enc) to restore? [y/N]:` *(Van-e titkosított mentésfájlod visszaállításhoz?)*
  - Ha nincs, rejtett bevitellel bekéri a Binance Demo API kulcsot és titkos kulcsot (`Binance DEMO API Key:`, `Binance DEMO API Secret:`), a helyi adatbázis- és WebUI-jelszavakat pedig magától legenerálja.
- **Kettős kereskedés elleni biztonsági megerősítés:** a demo bot indítása előtt rákérdez:
  - `Type YES to confirm the old server is turned off (or press Enter to leave demo bot stopped):` *(Írd be, hogy `YES`, ha biztosan ki van kapcsolva a régi szerver; különben Enterrel leállítva marad a demo bot, hogy két gép soha ne kereskedjen egyszerre ugyanazon a számlán).*
- **Tailscale bejelentkezés (távoli eléréshez):** telepítés után egyszer futtasd:
  ```bash
  sudo tailscale up
  ```
  és nyisd meg a megjelenő linket a böngészőben.

#### A `Start FreqAI Arena` parancsikon későbbi használata
Az első telepítés után a parancsikon minden későbbi kattintáskor elindítja/ellenőrzi az aktív szolgáltatásokat, kiírja a WebUI címét (`http://localhost:8080`), és lefuttatja a teljes `[OK]` / `[FAIL]` ellenőrzést. A végén kiírja: `Press Enter to close this window...` *(Nyomj Entert az ablak bezárásához)*.

---

### 2. Biztonsági mentés és visszaállítás

Minden titkos adat, adatbázis, az aktív győztes (`active_winner_futures.json`), a rollback állapotfájlok, a heti eredmények (`results_auto/weekly_*.json`) és bármelyik aktív győztes betanított modellje **egyetlen jelszóval titkosított fájlba** (`.tar.gz.enc`, AES-256-CBC + PBKDF2) kerül. A futó PostgreSQL (`pg_dump`) és SQLite (`.backup`) adatbázisokról konzisztens mentés készül.

#### Mentés készítése a működő szerveren
```bash
cd ~/freqai-arena
./scripts/backup.sh
```
- Rejtett bevitellel kéri a titkosítási jelszót: `Enter backup encryption passphrase (minimum 8 characters):` *(Add meg a mentés jelszavát, legalább 8 karakter)*.
- A kész fájlt (pl. `~/freqai-arena-backup-20261222-101500.tar.gz.enc`) másold le pendrive-ra vagy egy másik gépre. **SOHA ne töltsd fel GitHubra!**

#### Visszaállítás új szerveren
- A telepítő automatikusan felajánlja a visszaállítást, vagy közvetlenül megadhatod:
  ```bash
  ./install.sh --restore /utvonal/freqai-arena-backup.tar.gz.enc
  ```
- Önálló visszaállítás:
  ```bash
  ./scripts/restore.sh /utvonal/freqai-arena-backup.tar.gz.enc
  ```

---

### 3. További gépek hozzáadása a terheléselosztáshoz (Windows 10/11 és Linux)

- A feladatok bérleti ideje **60 másodperc**, a szívverés **10 másodperc**: ha egy segédgép kikapcsol vagy leszakad, a feladat kb. 1 percen belül automatikusan visszakerül a többiekhez.
- Az **XGBoost** feladatok mindig **Linuxon (a szerveren)** maradnak.
- A szerver egyedül is befejez minden tesztet, ha a többi gép ki van kapcsolva.

A csatlakoztatáshoz szükséged lesz a szerver LAN vagy Tailscale IP-címére és az `ARENA_DB_PASS` jelszóra a szerver `~/.config/freqai-secrets/arena_db.env` fájljából.

#### Windows 10/11 gép hozzáadása
Nyiss egy **PowerShell** ablakot a projekt mappájában, és futtasd:
```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\workers\join_windows_worker.ps1 -CoordinatorHost <SZERVER_IP> -Workers 2
```
- Ha van tartalék cím (pl. elsődleges a LAN IP, tartalék a Tailscale IP): add hozzá a `-FallbackHost <TAILSCALE_IP>` kapcsolót.
- A szkript ellenőrzi a rendszert, szükség esetén telepíti a Python 3.12-t és a rögzített csomagokat, bekéri az `ARENA_DB_PASS` jelszót, **automatikusan letölti és SHA-256-tal ellenőrzi a top 20 Binance nyilvános piaci adatot** (vagy opcionálisan `-DataFromSsh` kapcsolóval a szerverről szinkronizál), beállítja a háttérben induló Windows ütemezett feladatot (`FreqAI_Arena_AutoWorker`), és lefuttatja az `[OK]` / `[FAIL]` ellenőrzést. A kódfrissítéseket a worker automatikusan PostgreSQL-ből húzza — **kézi fájlmásolásra nincs szükség**.

#### Linux gép hozzáadása
```bash
cd ~/freqai-arena
./workers/join_linux_worker.sh --host <SZERVER_IP> --workers 2
```
- Tartalék címmel: `--fallback <TAILSCALE_IP>`.
- A szkript automatikusan telepíti a hiányzó Python 3.12 csomagokat, **automatikusan letölti és SHA-256-tal ellenőrzi a top 20 Binance nyilvános piaci adatot** (vagy opcionálisan `--data-from-ssh` kapcsolóval a szerverről szinkronizál), beállítja a `freqai-arena-worker.service` szolgáltatást és a `linger`-t, majd ellenőrzi az adatbázis-kapcsolatot és az adatok épségét. **Kézi fájlmásolásra nincs szükség.**

#### Meglévő worker átirányítása új szerverre (szervercsere után)
- **Linuxon:**
  ```bash
  ./workers/repoint_worker.sh <UJ_SZERVER_IP> [TARTALEK_IP]
  ```
- **Windowson (PowerShell):**
  ```powershell
  .\workers\repoint_worker.ps1 -NewHost <UJ_SZERVER_IP> -NewFallback <TARTALEK_IP>
  ```

#### Gép eltávolítása a terheléselosztásból
- **Windowson (PowerShell):**
  ```powershell
  Stop-ScheduledTask -TaskName "FreqAI_Arena_AutoWorker"
  Unregister-ScheduledTask -TaskName "FreqAI_Arena_AutoWorker" -Confirm:$false
  ```
- **Linuxon:**
  ```bash
  systemctl --user disable --now freqai-arena-worker.service
  rm -f ~/.config/systemd/user/freqai-arena-worker.service
  systemctl --user daemon-reload
  ```

---

### 4. Állapot ellenőrzése, frissítés, hibaelhárítás

#### Állapot ellenőrzése
```bash
./scripts/verify.sh
```
Online workerek listázása a szerveren:
```bash
~/freqtrade/.venv/bin/python ~/freqtrade/arena/arena_registry.py status
```
Demo bot felülete: `http://localhost:8080` (vagy Tailscale IP-n: `http://<TAILSCALE_IP>:8080`).

#### Frissítés
```bash
cd ~/freqai-arena
git pull
./install.sh --confirm-old-server-off
```

#### Hibaelhárítás (gyakori `[FAIL]` üzenetek magyarul)
- `[FAIL] Service not active: ...` → Egy szolgáltatás nem fut. Nézd meg a naplóját: `journalctl --user -u <szolgaltatas> -n 40 --no-pager`, majd indítsd el: `systemctl --user start <szolgaltatas>`.
- `[FAIL] PostgreSQL freqai_arena check failed` → Nem érhető el az adatbázis. Ellenőrizd: `sudo systemctl status postgresql`, szükség esetén `sudo systemctl start postgresql`, majd futtasd újra a `./install.sh`-t.
- `[FAIL] Demo Bot WebUI not responding on http://127.0.0.1:8080` → A demo bot még indul (várj 15–30 mp-et) vagy nincs elindítva (ellenőrizd: `systemctl --user status freqtrade-arena.service`).
- `[FAIL] Python package check failed` → Hiányzik vagy eltér egy csomagverzió. Futtasd újra a `./install.sh` szkriptet.
- `[FAIL] Safety check: freqtrade-arena-live.service MUST stay stopped` → Az éles botot azonnal állítsd le: `systemctl --user disable --now freqtrade-arena-live.service`.

---

### 5. Mi NINCS a GitHubon?

Biztonsági okokból az alábbiak **soha nem kerülnek** a repóba:
- Binance API kulcsok és titkos kulcsok (`binance_demo.env`, `binance_live.env`)
- Adatbázis- és WebUI-jelszavak (`arena_db.env`, `pg_credentials.env`, valós `config*.json`)
- Kereskedési adatbázisok (`*.sqlite`) és PostgreSQL mentések
- Betanított AI-modellek (`*.cbm`, `*.pkl`, `*.joblib`)
- Személyes IP-címek, Tailscale nevek, számlaadatok

Ezeket kizárólag a titkosított `./scripts/backup.sh` mentés őrzi.

---

### 6. Támogatás

Ha hasznosnak találod a projektet, az alábbi nyilvános címeken önkéntesen támogathatod a fejlesztést (memo / tag nem szükséges):

- **BTC (Bitcoin hálózat):** `16rAfN19aXy1jp71x1XWKeDM4YADZWvTan`
- **ETH (Ethereum / ERC20 hálózat):** `0xa7bc2dc5bcc70813575aaed87f51eb4c56e1ca93`
- **USDC (Solana hálózat):** `6mp3izVBuT1kYG9agViGxaUPiALnmNXUyCurMtaQb3mH`

> **Fontos:** Csak a megnevezett kriptovalutát küldd a megnevezett hálózaton, ellenkező esetben az összeg végleg elveszhet. A támogatás teljes mértékben önkéntes, nem minősül befektetésnek, és semmilyen nyereségrészesedést nem biztosít.

---
---

<a id="english"></a>
## English

### What is this project?

**FreqAI Arena** is a self-contained crypto strategy tournament and trading bot package for an **Ubuntu Desktop server**:
- **12 strategies** compete across **6 AI models** and **3 exit rules** using distributed PostgreSQL job scheduling.
- The current winner runs on the **Binance Demo USD-M Futures** bot on port **8080**:
  - Strategy: generic `GrokArenaFuturesGenericV1` (dynamically loads any of the 12 own strategies × 6 AI models × 3 exit modes from `active_winner_futures.json`; current default winner: **EMA Trend Pullback** `s03_ema_trend_pullback`)
  - AI filter: **CatBoost** (entry threshold: `0.60`)
  - Exit: `be_trail` (3-second exit check interval, 72-hour max hold)
- **Automatic weekly Arena retest (`freqtrade-arena-weekly.timer`, every Sunday 23:00):** re-evaluates all 12 strategies across a rolling 330-day selection window + latest 90-day check window (distributed across LAN/Tailscale machines). Replaces the winner only when the coded rules are met (demo bot only); a failed or incomplete run keeps the current winner; open positions are never force-closed on a switch, and any health failure triggers automatic rollback.
  - Position sizing: 1× leverage (Long + Short, isolated), top 20 USDC Futures pairs, 97% of USDC balance, max 5 open trades.
- **The live trading bot (`freqtrade-arena-live.service`) is DISABLED and STOPPED by default.** The installer never starts live trading.
- **The server always works on its own** (trading, database, job coordination, tests, monthly AI retraining, automatic startup after reboot). Additional Windows and Linux machines on your LAN/Tailscale only speed up tests and are never required.

> **Honest note on backtest results:** Backtest numbers (+20.50% selection period, +16.25% held-out months, 5.85% drawdown) were achieved mainly via shorts during a falling market. There are no live trading results yet. **Not financial advice.**

---

### 1. One-Click New-Server Install (Hardware Failure / Migration)

All installer, startup, backup/restore, worker, and verification messages are printed in **plain English** with an `[OK]` / `[FAIL]` checklist.

#### Preparation
1. Install a fresh **Ubuntu Desktop** (64-bit, recommended at least 4 GB RAM and 4 GB free disk space).
2. Clone this repository:
   ```bash
   git clone <REPO_URL> ~/freqai-arena
   cd ~/freqai-arena
   ```
3. Right-click `Start-FreqAI-Arena.desktop` → choose **Allow Launching**, then double-click it — or launch from a terminal:
   ```bash
   ./start.sh
   ```

#### What the installer does automatically
1. **Preflight checks:** checks OS version, CPU architecture, RAM, free disk space, internet reachability, required ports (`5432`, `8080`, `8091`), and already-installed components.
2. **Installs only what is missing:** installs missing system packages (`git`, `curl`, `postgresql`, `sqlite3`, `openssl`, `tailscale`, `uv`) and builds the Python 3.12 virtual environment with versions pinned to the production server (`requirements-lock.txt`).
3. **Configures everything:** configures PostgreSQL (`freqai_arena` and `freqai_hub` with LAN/Tailscale worker access), deploys all 12 strategies, the generic `GrokArenaFuturesGenericV1` strategy, weekly Arena retest (`freqtrade-arena-weekly.timer`, Sunday 23:00), Arena coordinator, orchestrator, local worker, AI API gateway, BNB fee keeper, monthly retrain timer, snapshot logger, desktop dashboard autostart, and `loginctl enable-linger` for automatic startup after reboot.
4. **Automatic data download & AI training on a fresh machine (even without backup):** if no backup is restored (or the active winner's model is missing), the installer automatically downloads the top-20 USD-M Futures history from Binance public endpoints (`data.binance.vision` + `fapi.binance.com`), builds 1h features (`features_1h.parquet`), and trains the active winner's model — **the demo bot never starts without both data and a trained model**. When restoring from a backup, the saved model is kept and stale market data is refreshed automatically.
5. **Resumes after interruption:** completed steps are saved in `~/.local/share/freqai-arena/install.state`. If interrupted by power loss, network drop, or `Ctrl+C`, re-running continues cleanly from the last completed step.
6. **Verification:** runs `./scripts/verify.sh` at the end, printing an `[OK]` / `[FAIL]` checklist covering Python packages/versions, PostgreSQL schemas, services, timers, WebUI, and the safety check confirming live trading is OFF.

#### Unavoidable manual steps (honestly documented)
- **Ubuntu shortcut trust:** on first use, right-click `.desktop` → *Allow Launching*.
- **`sudo` password:** Ubuntu will prompt for your password to install system packages, configure PostgreSQL, and install Tailscale.
- **Backup restore or Demo keys:** the installer asks:
  - `Do you have an encrypted backup file (.tar.gz.enc) to restore? [y/N]:`
  - Without a backup, it prompts for your Binance Demo API key and secret with hidden input (`Binance DEMO API Key:`, `Binance DEMO API Secret:`) and automatically generates fresh local passwords for PostgreSQL and FreqUI.
- **Double-trading safety confirmation:** before starting the demo bot, it asks:
  - `Type YES to confirm the old server is turned off (or press Enter to leave demo bot stopped):`
  - This prevents two servers from ever trading the same Binance account simultaneously.
- **Tailscale login (for remote access):** after install, run once:
  ```bash
  sudo tailscale up
  ```
  and open the login URL in your browser.

#### Later clicks on `Start FreqAI Arena`
After the initial installation, double-clicking the shortcut starts/checks all enabled services, prints the WebUI URL (`http://localhost:8080`), and runs the full `[OK]` / `[FAIL]` verification report, waiting at `Press Enter to close this window...`.

---

### 2. Encrypted Backup & Restore

All secrets, real configs, live databases, active winner (`active_winner_futures.json`), rollback state files, weekly results (`results_auto/weekly_*.json`), and whichever winner's trained models are active are packed into **one passphrase-protected encrypted file** (`.tar.gz.enc`, AES-256-CBC + PBKDF2). Live PostgreSQL (`pg_dump`) and SQLite (`.backup`) databases are dumped consistently.

#### Create a backup on the running server
```bash
cd ~/freqai-arena
./scripts/backup.sh
```
- Prompts with hidden input: `Enter backup encryption passphrase (minimum 8 characters):`.
- Copy the resulting file (e.g. `~/freqai-arena-backup-20261222-101500.tar.gz.enc`) to an offline USB drive or another computer. **NEVER upload it to GitHub!**

#### Restore on a new server
- Offered automatically by the installer, or pass it directly:
  ```bash
  ./install.sh --restore /path/to/freqai-arena-backup.tar.gz.enc
  ```
- Standalone restore:
  ```bash
  ./scripts/restore.sh /path/to/freqai-arena-backup.tar.gz.enc
  ```

---

### 3. Adding Windows 10/11 & Linux Machines for Load Distribution

- Job lease is **60 seconds** and heartbeat is **10 seconds**: if a helper machine powers off or disconnects, its job returns to the queue automatically in ~1 minute.
- **XGBoost** jobs stay pinned to **Linux (the server)**.
- The server alone always suffices if helper machines are offline.

You will need the server's LAN or Tailscale IP and `ARENA_DB_PASS` from the server's `~/.config/freqai-secrets/arena_db.env`.

#### Add a Windows 10/11 machine
Open **PowerShell** in the repository folder and run:
```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\workers\join_windows_worker.ps1 -CoordinatorHost <SERVER_IP> -Workers 2
```
- Optional fallback address (e.g. Tailscale IP when primary is LAN): add `-FallbackHost <TAILSCALE_IP>`.
- The script runs preflight checks, installs Python 3.12 (via `winget` if missing) and pinned packages, prompts securely for `ARENA_DB_PASS`, **automatically downloads and SHA-256-verifies the top-20 Binance public market data** (or optionally syncs from the server via `-DataFromSsh`), registers the hidden logon task `FreqAI_Arena_AutoWorker`, and runs `[OK]` / `[FAIL]` verification. Code bundles are pulled automatically from PostgreSQL — **no manual file copying is required**.

#### Add a Linux machine
```bash
cd ~/freqai-arena
./workers/join_linux_worker.sh --host <SERVER_IP> --workers 2
```
- Optional fallback address: `--fallback <TAILSCALE_IP>`.
- Automatically installs missing Python 3.12 packages, **automatically downloads and SHA-256-verifies the top-20 Binance public market data** (or optionally syncs from the server via `--data-from-ssh`), configures `freqai-arena-worker.service` + linger, and verifies both the database connection and dataset integrity. **No manual file copying is required.**

#### Repoint an existing worker to a replacement server
- **On Linux:**
  ```bash
  ./workers/repoint_worker.sh <NEW_SERVER_IP> [FALLBACK_IP]
  ```
- **On Windows (PowerShell):**
  ```powershell
  .\workers\repoint_worker.ps1 -NewHost <NEW_SERVER_IP> -NewFallback <FALLBACK_IP>
  ```

#### Remove a worker machine
- **On Windows (PowerShell):**
  ```powershell
  Stop-ScheduledTask -TaskName "FreqAI_Arena_AutoWorker"
  Unregister-ScheduledTask -TaskName "FreqAI_Arena_AutoWorker" -Confirm:$false
  ```
- **On Linux:**
  ```bash
  systemctl --user disable --now freqai-arena-worker.service
  rm -f ~/.config/systemd/user/freqai-arena-worker.service
  systemctl --user daemon-reload
  ```

---

### 4. Checking Status, Updating & Troubleshooting

#### Check status
```bash
./scripts/verify.sh
```
List online workers on the server:
```bash
~/freqtrade/.venv/bin/python ~/freqtrade/arena/arena_registry.py status
```
Demo Bot WebUI: `http://localhost:8080` (or via Tailscale: `http://<TAILSCALE_IP>:8080`).

#### Update
```bash
cd ~/freqai-arena
git pull
./install.sh --confirm-old-server-off
```

#### Troubleshooting common `[FAIL]` messages
- `[FAIL] Service not active: ...` → Inspect logs with `journalctl --user -u <service> -n 40 --no-pager`, then start with `systemctl --user start <service>`.
- `[FAIL] PostgreSQL freqai_arena check failed` → Check `sudo systemctl status postgresql`, start if stopped (`sudo systemctl start postgresql`), and re-run `./install.sh`.
- `[FAIL] Demo Bot WebUI not responding on http://127.0.0.1:8080` → Wait 15–30 seconds after startup or check `systemctl --user status freqtrade-arena.service`.
- `[FAIL] Python package check failed` → Re-run `./install.sh` to repair missing or mismatched pinned packages.
- `[FAIL] Safety check: freqtrade-arena-live.service MUST stay stopped` → Immediately stop it with `systemctl --user disable --now freqtrade-arena-live.service`.

---

### 5. What is NOT in GitHub?

For security, the following are **never stored** in this repository:
- Binance API keys and secrets (`binance_demo.env`, `binance_live.env`)
- Database and WebUI passwords (`arena_db.env`, `pg_credentials.env`, real `config*.json`)
- SQLite trade databases (`*.sqlite`) and PostgreSQL dumps
- Trained AI model files (`*.cbm`, `*.pkl`, `*.joblib`)
- Personal IP addresses, Tailscale tailnet names, or account data

All of those are stored exclusively in your encrypted `./scripts/backup.sh` archive.

---

### 6. Donations

If you find this project useful, voluntary donations are welcome at the public addresses below (no memo/tag needed):

- **BTC (Bitcoin network):** `16rAfN19aXy1jp71x1XWKeDM4YADZWvTan`
- **ETH (Ethereum / ERC20 network):** `0xa7bc2dc5bcc70813575aaed87f51eb4c56e1ca93`
- **USDC (Solana network):** `6mp3izVBuT1kYG9agViGxaUPiALnmNXUyCurMtaQb3mH`

> **Important:** Send only the named coin on the named network, otherwise funds may be permanently lost. Donations are completely voluntary, are not an investment, and give no share of profit.
