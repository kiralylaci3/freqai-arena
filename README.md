# FreqAI Arena

[Magyar](#magyar) | [English](#english)

> **Figyelmeztetés (HU):** Ez egy személyes / hobbi projekt. **Mindenki a saját felelősségére használja.** Nem pénzügyi tanácsadás; a kriptokereskedés tőkevesztéssel járhat, a szoftverre semmilyen garancia nincs. Ha valaki támogatni szeretné a fejlesztést, azért hálás vagyok: **[PayPal (paypal.me/palffylaszlo)](https://paypal.me/palffylaszlo)** (további lehetőségek lent a [Támogatás](#támogatás) résznél).
>
> **Disclaimer (EN):** This is a personal / hobby project. **Everyone uses it at their own risk.** This is not financial advice; cryptocurrency trading involves substantial risk of loss, and this software is provided with no warranty. If you'd like to support development, I'm grateful: **[PayPal (paypal.me/palffylaszlo)](https://paypal.me/palffylaszlo)** (see also [Donations](#donations) below).

---

<a id="magyar"></a>
## Magyar

### Mi ez a projekt?

A **FreqAI Arena** egy saját fejlesztésű, szétválasztott **LONG / SHORT** kriptós tesztrendszer és kereskedőbot-csomag **Ubuntu asztali (Desktop) szerverre**, két különálló stratégiával, saját pontozással, oldalazás-tiltással, elosztott heti Aréna-versennyel és közös tőkekoordinátorral:

- **Szétválasztott LONG / SHORT architektúra (Top 70 piac, nincs átfedés):**
  - **SHORT rendszer (Binance USD-M Futures, 39 pár, port 8080):** `GrokArenaFuturesGenericV1` — kizárólag short irányú belépések, jelenlegi győztes: `s03_ema_trend_pullback` + **XGBoost** + lépcsős profitvétel (`stepped_tp`), belépési küszöb `0.60`, 1× tőkeáttétel.
  - **LONG rendszer (Binance Spot USDC, 31 extra pár, port 8081):** `GrokArenaSpotGenericV1` — kizárólag long irányú belépések, jelenlegi győztes: `L05_vcp_breakout` (VCP kitörés) + magasabb idősíkú emelkedő trend szűrő (`coin_htf_up`) + `be_trail` kilépés.
  - **Oldalazás-tiltás (`strategies/split_system_common.py`):** nem nyit új pozíciót egyik oldalon sem, ha **BTC ADX(14) < 20 ÉS a coin ADX(14) < 25**.
- **Közös tőkekoordinátor és kockázatvédelem:**
  - **`strategies/live_portfolio_coord.py`:** közös, legfeljebb **2 nyitott pozíció** a Spot és a Futures bot között (az egyenleg **97%-a**). Mind automata, mind kézi nyitás előtt automatikusan átmozgatja a tőkét a Binance Universal Transfer API-val (Futures ↔ Spot), zárás után és időzített üresjárati söpréssel visszaviszi a Futures számlára; sikertelen átutalás esetén hibabiztosan megszakítja a nyitást.
  - **`strategies/daily_loss_limit.py`:** **2%-os napi (UTC) veszteségfék** — ha a napi realizált/nyitott veszteség eléri a 2%-ot, aznap nem nyit új pozíciót.
  - **`arena/bnb_fee_keeper.py`:** automatikus BNB díj-utántöltő.
- **Külön heti LONG és SHORT Aréna-verseny (`freqtrade-arena-weekly.timer`, vasárnap 23:00):**
  - `arena/weekly_arena_retest.py` (short / futures) + `arena/weekly_arena_long.py` (long / spot) + `arena/switch_demo_winner.py` (`allow_live_weekly_swap` biztonsági zárral).
  - Mindkét oldal külön versenyez; kihívó csak akkor váltja a győztest, ha költségek után mindkét tesztidőszakban jobb eredményt ér el, nagyobb visszaesés (drawdown) nélkül. Sikertelen teszt megtartja az aktuális győztest, nyitott pozíciót nem zár le erőszakkal, hiba esetén automatikusan visszaáll (rollback).
- **Dashboardok és kutatórendszer:**
  - `dashboard/ftdash_arena.py` (egyesített Futures + Spot pozíciók, P&L és megerősített kézi zárás) és `dashboard/ftdash_rsi.py` (Top 70 pontozótábla külön LONG/SHORT pontokkal, oldalazás-jelzéssel és megerősített kézi nyitással).
  - `arena4/`: long-stratégia kutató keretrendszer (fázis-szkriptek + `arena4/evaluate.py` + `arena4/RESULTS.md` összefoglaló).
- **AI modellek tanítása:** a bináris modellek (`*.joblib`, `*.cbm`, `*.pkl`) és a piaci adatok nincsenek a repóban; helyi tanításhoz futtasd az `arena/train_ft20_winner.py` vagy a teljes `arena/weekly_arena_retest.py` szkriptet.
- **A szerver egyedül is mindent elvégez** (kereskedés, adatbázis, koordinálás, tesztek, automatikus indulás újraindítás után). A helyi hálózaton lévő Windows és Linux gépek opcionálisan gyorsítják a teszteket.

> **Legutóbbi backtest összefoglaló (szétválasztott LONG / SHORT rendszer):**
> - **16 walk-forward ablak:** **+155,7%** kumulált nettó eredmény, **14/16 pozitív ablak** (kiválasztási időszak: **+39,4%**, max. visszaesés 10,3%; ellenőrző időszak: **+62,6%**, max. visszaesés 7,0%).
> - **Fontos megkötés:** Az oldalazás-tiltás ADX-határértékei ugyanezeken az adatokon (in-sample) lettek kiválasztva, ezért **az éles eredmény valószínűleg gyengébb lesz a backtestnél**. **Ez nem pénzügyi tanácsadás; mindenki saját felelősségére használja.**

---

### 1. Új szerver telepítése egy kattintással (hardverhiba / költözés esetén)

A telepítő és az ellenőrző program minden üzenetet **egyszerű angol nyelven** ír ki (`[OK]` / `[FAIL]` listával). Alább minden fontos angol üzenet magyar magyarázata is szerepel.

#### Előkészület
1. Telepíts egy friss **Ubuntu Desktop** rendszert (64 bites, ajánlott legalább 4 GB RAM és 4 GB szabad tárhely).
2. Töltsd le a projektet. A repó privát, ezért a `git clone` bejelentkezést kér. Egyszerűbb a ZIP:
   - GitHubon: **Code → Download ZIP**, majd csomagold ki (a mappa neve gyakran `freqai-arena-main`).
   - Vagy: `git clone <REPO_URL> ~/freqai-arena`
3. Nyisd meg a kicsomagolt mappát a Fájlokban. A gyökérben lévő `.desktop` fájlt a GNOME Fájlok egy szokásos mappában **nem indítja** (szövegszerkesztőben nyitja meg). Az első grafikus indítás:
   - jobb klikk a `start.sh` fájlon → **Run as a Program** *(Futtatás programként)*
   - vagy terminálban: `./start.sh`
   A `start.sh` terminálablakot nyit, és hiba esetén nyitva hagyja az angol hibaüzenetet.
4. Az első kérdések angolul, a hosszú teszt előtt:
   - `Trade on a demo account?` — alap: yes
   - ha igen: `Local demo or Binance demo?` — Local demo alapból 5000 USDC szimulált egyenleg, kulcs nélkül; Binance demo kulcs + titok (rejtett)
   - ha nem: figyelmeztetés, pontosan `LIVE` begépelése, majd élő kulcs + titok
   - kulcsos módnál: `Type YES to confirm the old server is turned off`
   - opcionális: nyitás/zárás hang 20% hangerőn (alap: nem)
5. Ezután jön az adatletöltés és a friss Aréna-teszt. Kis 2 magos szerveren a teszt nagyjából **30–40 perc** (becslés), plusz az adatletöltés és a tanítás.

#### Credits Trading Mode (élő Binance számla)
A telepítő a LIVE kulcs ellenőrzésekor **csak olvasó** hívással lekéri a `GET /fapi/v1/multiAssetsMargin` választ. Nem kapcsolja át a számlát, és nem küld megbízást.
- Ha `multiAssetsMargin` true: a bot **cross** margint, **BNFCR** proxyt és **USDC** piacokat használ, és a venv-be települ a BNFCR egyenlegjavítás. Enélkül a bot isolated móddal el sem indul (`Multi-Asset Mode is not supported by freqtrade`), a ccxt 4.5.98 pedig a 0 `updateTime` miatt eldobhatja a BNFCR sort, így a szabad egyenleg 0-nak látszik.
- Ha a számla egyszeres eszközös (single-asset), és a demo módokban: megmarad az **isolated** margin, BNFCR javítás nélkül.
- Hedge Mode esetén a telepítő megáll: a Freqtrade One-way Mode-ot vár. A módot a Binance felületen kell átállítani.

#### 39 USDC futures pár, BTC megjegyzés
A kereskedési whitelist a 39 USDC-M párt tartalmazza, BTC-vel együtt. A BTC futures lépésköz **0,001**, a minimum megbízás **50 USDC**, ezért kis slotra a BTC megbízás csak akkor megy át, ha a BTC árfolyam legalább **50 000**. A BTC megbízás méretét a csomag **nem növeli**.

#### Modellpontszám-tábla, kézi nyitás és kézi zárás
A `FreqAI Arena Score Table` ablak angolul mutatja a figyelt coinok modellpontját és RSI-jét. Gyakorláshoz: `ftdash-rsi --dry` — a kattintás működik, megbízás nem megy ki.
Minden coin, amelyik még nincs nyitva, kattintható ▶ ikont kap. A megerősítésnek két választása van: **START** vagy **CANCEL**. Az irányt a bot választja (4 órás trend, ha nincs tiszta trend, a jobb modellpont). START a `POST /forceenter` hívást küldi `entry_tag=force_entry` értékkel; a méret, a stop, a kilépés, a 72 órás limit és a max. 4 pozíció a bottól jön. A megerősítés 30 másodperc után magától megszakad, és véd a dupla kattintás ellen. `force_entry_enable` true, a force-entry megbízás market.

Ha van nyitott pozíció, a coin-táblák és az alsó panel között megjelenik az **Open positions (n/4)** sáv. Minden nyitott pozíción piros **■** záróikon, coin, LONG/SHORT és az aktuális eredmény % / USDC látszik. A coin-sorokon csak a ▶ nyitóikon marad; nyitott coin sorában nincs ikon. A ■ kattintása **Close XRP LONG?** megerősítést nyit belépő árral, aktuális árral, eredménnyel (kb., díjak előtt), és csak **CLOSE** / **CANCEL** gombbal. CLOSE a `POST /api/v1/forceexit` hívást küldi `{"tradeid": id, "ordertype": "market"}` törzzsel. Ugyanaz a 0,7 mp-es duplakattintás-védelem, 30 mp-es automatikus megszakítás és egyszeri küldés érvényes. Ha a pozíció közben lezárul, a panel bezárul; ha a trade id megváltozott, a zárást nem küldi el. `--dry` csak kiírja, mi ment volna el. A force-exit megbízás market.

#### Nyitás/zárás hang
Opcionális. Bekapcsolva a szerver 20% hangerőn jelez, amikor pozíció nyílik vagy zárul.

#### Mit csinál a telepítő automatikusan?
1. **Előellenőrzés (Preflight):** ellenőrzi az operációs rendszert, processzor-architektúrát, RAM-ot, szabad tárhelyet, internetkapcsolatot, portokat (`5432`, `8080`, `8091`) és a már telepített programokat.
2. **Hiányzó függőségek telepítése:** csak azt telepíti, ami hiányzik (`git`, `curl`, `postgresql`, `sqlite3`, `openssl`, `tailscale`, `uv`, Python 3.12 virtuális környezet), pontosan a jelenlegi szerver csomagverzióival (`requirements-lock.txt`).
3. **Beállítás (Configure):** beállítja a PostgreSQL adatbázist (`freqai_arena` és `freqai_hub`, helyi hálózati és Tailscale hozzáféréssel), bemásolja mind a 12 stratégiát, a generikus `GrokArenaFuturesGenericV1` stratégiát, a heti Aréna-újratesztet (`freqtrade-arena-weekly.timer`, vasárnap 23:00), a koordinátort, az orchestratort, a helyi workert, az AI API gateway-t, a BNB díjfigyelőt, a havi AI-újratanítást, a pillanatkép-mentőt, a kijelzőt (dashboard autostart) és a `loginctl enable-linger` automatikus újraindulást.
4. **Automatikus adatletöltés és AI-betanítás üres gépen (mentés nélkül is):** ha nincs visszaállított mentés (vagy hiányzik a győztes modellje), a telepítő automatikusan letölti a top 20 USD-M Futures pár történeti adatait a Binance nyilvános végpontjairól (`data.binance.vision` + `fapi.binance.com`), felépíti a 1h jellemzőket (`features_1h.parquet`), és betanítja az aktív győztes modelljét — **adat és modell nélkül a demo bot soha nem indul el**. Mentés visszaállításakor megtartja a mentett modellt és frissíti az elavult adatokat.
5. **Folytathatóság megszakítás után:** a telepítő elmenti a kész lépéseket (`~/.local/share/freqai-arena/install.state`). Ha áramszünet, hálózati hiba vagy `Ctrl+C` miatt megáll, a következő indításnál onnan folytatja, ahol abbahagyta.
6. **Önellenőrzés (Verification):** a végén lefut a `./scripts/verify.sh`, amely `[OK]` / `[FAIL]` listát ad a Python csomagokról, adatbázisokról, szolgáltatásokról, időzítőkről, WebUI-ról és a biztonsági zárról (éles bot = KI).

#### Elkerülhetetlen kézi lépések (őszintén)
- **Első indítás:** GNOME Fájlokban a mappában lévő `.desktop` nem megbízható indító. Használd a `start.sh` → *Run as a Program* útvonalat. A telepítő később létrehoz egy Asztal parancsikont a helyes abszolút útvonallal; azon első alkalommal jobb klikk → *Allow Launching*.
- **`sudo` jelszó:** a rendszer csomagok (`apt`), a PostgreSQL és a Tailscale telepítéséhez az Ubuntu kérni fogja a felhasználói jelszavadat.
- **Mentés visszaállítása vagy mód/kulcsok:** a telepítő megkérdezi:
  - `Do you have an encrypted backup file (.tar.gz.enc) to restore? [y/N]:` *(Van-e titkosított mentésfájlod visszaállításhoz?)*
  - Ha nincs, rejtett bevitellel bekéri a Binance Demo API kulcsot és titkos kulcsot (`Binance DEMO API Key:`, `Binance DEMO API Secret:`), a helyi adatbázis- és WebUI-jelszavakat pedig magától legenerálja.
- **Kettős kereskedés elleni biztonsági megerősítés:** a demo bot indítása előtt rákérdez:
  - `Type YES to confirm the old server is turned off (or press Enter to leave demo bot stopped):` *(Írd be, hogy `YES`, ha biztosan ki van kapcsolva a régi szerver; különben Enterrel leállítva marad a bot. Két élő bot soha ne fusson ugyanazon a számlán).*
- **Tailscale bejelentkezés (távoli eléréshez):** telepítés után egyszer futtasd:
  ```bash
  sudo tailscale up
  ```
  és nyisd meg a megjelenő linket a böngészőben.

#### A `Start FreqAI Arena` parancsikon későbbi használata
Az első telepítés után a `start.sh` vagy az Asztal parancsikon minden későbbi indításkor a megjegyzett módot használja, elindítja/ellenőrzi a szolgáltatásokat, kiírja a WebUI címét (`http://localhost:8080`) és az aktív módot (**Local demo** / **Binance demo** / **LIVE**), majd lefuttatja az ellenőrzést. Módváltás: `./start.sh --change-mode` (nyitott pozícióknál megtagadja). A végén: `Press Enter to close this window...`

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
A bot felülete: `http://localhost:8080` (vagy Tailscale IP-n: `http://<TAILSCALE_IP>:8080`). Az aktív mód a verify és a dashboard jelvényén látszik: Local demo / Binance demo / LIVE.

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
- `[FAIL] Legacy freqtrade-arena-live.service is active` → Állítsd le: `systemctl --user disable --now freqtrade-arena-live.service`. Az aktív bot a `freqtrade-arena.service`.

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

<a id="támogatás"></a>
### 6. Támogatás

Ez egy személyes projekt — ha valaki támogatni szeretné a fejlesztést, azért hálás vagyok:

- **PayPal:** [https://paypal.me/palffylaszlo](https://paypal.me/palffylaszlo)

Kriptós támogatási címek (önkéntes, memo / tag nem szükséges):

- **BTC (Bitcoin hálózat):** `16rAfN19aXy1jp71x1XWKeDM4YADZWvTan`
- **ETH (Ethereum / ERC20 hálózat):** `0xa7bc2dc5bcc70813575aaed87f51eb4c56e1ca93`
- **USDC (Solana hálózat):** `6mp3izVBuT1kYG9agViGxaUPiALnmNXUyCurMtaQb3mH`

> **Fontos:** Csak a megnevezett kriptovalutát küldd a megnevezett hálózaton, ellenkező esetben az összeg végleg elveszhet. A támogatás teljes mértékben önkéntes, nem minősül befektetésnek, és semmilyen nyereségrészesedést nem biztosít.

---
---

<a id="english"></a>
## English

### What is this project?

**FreqAI Arena** is a personal, self-contained **split LONG / SHORT** crypto strategy tournament and trading bot package for an **Ubuntu Desktop server**, featuring separate long and short systems, a sideways-market filter, a dual weekly Arena competition, and a shared capital coordinator:

- **Split LONG / SHORT architecture (Top 70 universe, no overlap):**
  - **SHORT system (Binance USD-M Futures, 39 pairs, port 8080):** `GrokArenaFuturesGenericV1` — short-only entries; current winner: `s03_ema_trend_pullback` + **XGBoost** + stepped take-profit (`stepped_tp`), threshold `0.60`, 1× leverage.
  - **LONG system (Binance Spot USDC, 31 extra pairs, port 8081):** `GrokArenaSpotGenericV1` — long-only entries; current winner: `L05_vcp_breakout` (VCP breakout) + higher-timeframe uptrend gate (`coin_htf_up`) + `be_trail` exit.
  - **Sideways market block (`strategies/split_system_common.py`):** blocks new entries on both sides when **BTC ADX(14) < 20 AND coin ADX(14) < 25**.
- **Shared capital coordinator & risk guards:**
  - **`strategies/live_portfolio_coord.py`:** enforces a shared **max 2 open positions** across Spot and Futures (**97%** capital utilization). Automatically moves funds via Binance Universal Transfer (Futures ↔ Spot) before both automatic and manual entries, sweeps idle balances back to Futures after exits and on a periodic timer, and aborts entry fail-safe if a transfer fails.
  - **`strategies/daily_loss_limit.py`:** **2% UTC daily loss brake** — pauses new entries for the rest of the UTC day once the daily loss limit is reached.
  - **`arena/bnb_fee_keeper.py`:** automatic BNB fee top-up helper.
- **Weekly dual LONG & SHORT Arena (`freqtrade-arena-weekly.timer`, Sunday 23:00):**
  - `arena/weekly_arena_retest.py` (short / futures) + `arena/weekly_arena_long.py` (long / spot) + `arena/switch_demo_winner.py` (with `allow_live_weekly_swap` guard).
  - Long and short sides compete separately; a challenger replaces the incumbent only if it beats it after costs in both test periods with no larger drawdown. Failed runs keep the incumbent, open trades are never force-closed, and health failures roll back automatically.
- **Dashboards & research harness:**
  - `dashboard/ftdash_arena.py` (unified Futures + Spot open/closed trades, P&L, confirmed manual close) and `dashboard/ftdash_rsi.py` (Top 70 score table with separate LONG/SHORT scores, sideways indicator, and confirmed manual entry).
  - `arena4/`: overnight long-strategy research harness (stage scripts + `arena4/evaluate.py` + `arena4/RESULTS.md` summary).
- **Training models locally:** binary model artifacts (`*.joblib`, `*.cbm`, `*.pkl`) and market data are excluded from GitHub; run `arena/train_ft20_winner.py` or `arena/weekly_arena_retest.py` on your server to download data and train models.
- **The server works completely on its own** (trading, PostgreSQL job coordination, tests, automatic startup after reboot). Additional LAN/Tailscale Windows or Linux workers are optional speed-ups.

> **Latest backtest summary (split LONG / SHORT system):**
> - **16 walk-forward windows:** **+155.7%** cumulative net return, **14/16 positive windows** (Selection period: **+39.4%**, max DD 10.3%; Holdout period: **+62.6%**, max DD 7.0%).
> - **Important caveat:** The sideways ADX thresholds were chosen **in-sample** on these same windows, so **live performance will likely be lower than the backtest**. **This is not financial advice; everyone uses this software at their own risk.**

---

### 1. One-Click New-Server Install (Hardware Failure / Migration)

All installer, startup, backup/restore, worker, and verification messages are printed in **plain English** with an `[OK]` / `[FAIL]` checklist.

#### Preparation
1. Install a fresh **Ubuntu Desktop** (64-bit, recommended at least 4 GB RAM and 4 GB free disk space).
2. Download the project. The repository is private, so `git clone` needs a GitHub login. The ZIP route is simpler:
   - On GitHub: **Code → Download ZIP**, then extract it (the folder is often named `freqai-arena-main`).
   - Or: `git clone <REPO_URL> ~/freqai-arena`
3. Open the extracted folder in Files. On stock Ubuntu GNOME, a `.desktop` file inside a normal folder is **not launched** (it opens in the text editor). The graphical first-run path is:
   - right-click `start.sh` → **Run as a Program**
   - or in a terminal: `./start.sh`
   `start.sh` opens a terminal and keeps it open with a clear English error if something fails.
4. Answer the first-run questions in English, before the long test:
   - `Trade on a demo account?` — default yes
   - if yes: `Local demo or Binance demo?` — Local demo uses a simulated wallet (default 5000 USDC) and needs no API keys; Binance demo asks for the demo key and secret (hidden)
   - if no: a live-money warning, type `LIVE` exactly, then the live key and secret
   - for keyed modes: `Type YES to confirm the old server is turned off`
   - optional: open/close sounds at 20% volume (default no)
5. Then market data is downloaded and the fresh Arena test runs. On a small 2-core server the test is roughly **30–40 minutes** (an estimate), plus data download and training.

#### Credits Trading Mode (live Binance account)
When LIVE keys are checked, the installer makes a **read-only** `GET /fapi/v1/multiAssetsMargin` call. It never switches the account mode and never places an order.
- If `multiAssetsMargin` is true, the bot uses **cross** margin, **BNFCR** as `proxy_coin`, **USDC** markets, and installs the BNFCR balance fix in the venv. Without that, isolated margin fails at startup with `Multi-Asset Mode is not supported by freqtrade`, and ccxt 4.5.98 can drop the BNFCR row while `updateTime` is 0, so free balance reads as 0.
- An ordinary single-asset account and both demo modes keep **isolated** margin and do not install the BNFCR fix.
- Hedge Mode stops setup: Freqtrade needs One-way Mode. Change that on Binance yourself.

#### 39 USDC futures coins and the BTC note
The trading whitelist contains the 39 USDC-M pairs, including BTC. BTC futures step size is **0.001** and the minimum order is **50 USDC**, so with a small slot a BTC order only passes when the BTC price is at least **50,000**. The package does **not** increase the BTC order size.

#### Model score table, manual entry, and manual close
The `FreqAI Arena Score Table` window shows model scores and RSI in English. Practice mode: `ftdash-rsi --dry` — clicks work, no order is sent.
Each coin that is not already open has a clickable ▶ icon. Confirmation has only two choices: **START** or **CANCEL**. The bot chooses long or short (4h trend, or if there is no clear trend, the side with the better model score) and the confirmation shows that direction. START sends `POST /forceenter` with `entry_tag=force_entry`, so size, stop, exit, the 72 h limit and the max 4 positions all come from the bot. Confirmation auto-cancels after 30 seconds and ignores double clicks. `force_entry_enable` is true and force-entry orders are market orders.

When positions are open, an **Open positions (n/4)** strip appears between the coin tables and the bottom panel. Each open position shows a red **■** close icon, the coin, LONG/SHORT, and the current result in % and USDC. Coin rows keep only the ▶ entry icon; an open coin's row has no icon. Clicking ■ opens **Close XRP LONG?** with entry price, current price, and result % and USDC (approx., before fees), and only **CLOSE** and **CANCEL**. CLOSE sends `POST /api/v1/forceexit` with `{"tradeid": id, "ordertype": "market"}`. The same 0.7 s double-click guard, 30 s auto-cancel, and single attempt apply. The panel closes if the position closes meanwhile, and a close is refused if the trade id changed. `--dry` only prints what would be sent. Force-exit orders are market orders.

#### Open/close sound
Optional. When enabled, the server plays a short sound at 20% volume when a position opens or closes.

#### What the installer does automatically
1. **Preflight checks:** checks OS version, CPU architecture, RAM, free disk space, internet reachability, required ports (`5432`, `8080`, `8091`), and already-installed components.
2. **Installs only what is missing:** installs missing system packages (`git`, `curl`, `postgresql`, `sqlite3`, `openssl`, `tailscale`, `uv`) and builds the Python 3.12 virtual environment with versions pinned to the production server (`requirements-lock.txt`).
3. **Configures everything:** configures PostgreSQL (`freqai_arena` and `freqai_hub` with LAN/Tailscale worker access), deploys all 12 strategies, the generic `GrokArenaFuturesGenericV1` strategy, weekly Arena retest (`freqtrade-arena-weekly.timer`, Sunday 23:00), Arena coordinator, orchestrator, local worker, AI API gateway, BNB fee keeper, monthly retrain timer, snapshot logger, desktop dashboard autostart, and `loginctl enable-linger` for automatic startup after reboot.
4. **Automatic data download & AI training on a fresh machine (even without backup):** if no backup is restored (or the active winner's model is missing), the installer automatically downloads the top-20 USD-M Futures history from Binance public endpoints (`data.binance.vision` + `fapi.binance.com`), builds 1h features (`features_1h.parquet`), and trains the active winner's model — **the demo bot never starts without both data and a trained model**. When restoring from a backup, the saved model is kept and stale market data is refreshed automatically.
5. **Resumes after interruption:** completed steps are saved in `~/.local/share/freqai-arena/install.state`. If interrupted by power loss, network drop, or `Ctrl+C`, re-running continues cleanly from the last completed step.
6. **Verification:** runs `./scripts/verify.sh` at the end, printing an `[OK]` / `[FAIL]` checklist covering Python packages/versions, PostgreSQL schemas, services, timers, WebUI, and the safety check confirming live trading is OFF.

#### Unavoidable manual steps (honestly documented)
- **First launch:** GNOME Files does not reliably launch a `.desktop` file from a normal folder. Use `start.sh` → *Run as a Program*. After install, the Desktop shortcut is written with the correct absolute path; on first use there, right-click → *Allow Launching*.
- **`sudo` password:** Ubuntu will prompt for your password to install system packages, configure PostgreSQL, and install Tailscale.
- **Backup restore or mode/keys:** the installer asks:
  - `Do you have an encrypted backup file (.tar.gz.enc) to restore? [y/N]:`
  - Without a backup, it prompts for your Binance Demo API key and secret with hidden input (`Binance DEMO API Key:`, `Binance DEMO API Secret:`) and automatically generates fresh local passwords for PostgreSQL and FreqUI.
- **Double-trading safety confirmation:** before starting the demo bot, it asks:
  - `Type YES to confirm the old server is turned off (or press Enter to leave demo bot stopped):`
  - This prevents two servers from ever trading the same Binance account simultaneously. Two live bots must never run on one account.
- **Tailscale login (for remote access):** after install, run once:
  ```bash
  sudo tailscale up
  ```
  and open the login URL in your browser.

#### Later clicks on `Start FreqAI Arena`
After the initial installation, `start.sh` or the Desktop shortcut reuses the remembered mode, starts/checks services, prints the WebUI URL (`http://localhost:8080`) and the active mode (**Local demo** / **Binance demo** / **LIVE**), and runs verification. Change mode with `./start.sh --change-mode` (refused while positions are open). It waits at `Press Enter to close this window...`.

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
- `[FAIL] Legacy freqtrade-arena-live.service is active` → Stop it with `systemctl --user disable --now freqtrade-arena-live.service`. The active bot is `freqtrade-arena.service`.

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

<a id="donations"></a>
### 6. Donations

This is a personal project — if you'd like to support development, I'm grateful:

- **PayPal:** [https://paypal.me/palffylaszlo](https://paypal.me/palffylaszlo)

Voluntary crypto donation addresses (no memo/tag needed):

- **BTC (Bitcoin network):** `16rAfN19aXy1jp71x1XWKeDM4YADZWvTan`
- **ETH (Ethereum / ERC20 network):** `0xa7bc2dc5bcc70813575aaed87f51eb4c56e1ca93`
- **USDC (Solana network):** `6mp3izVBuT1kYG9agViGxaUPiALnmNXUyCurMtaQb3mH`

> **Important:** Send only the named coin on the named network, otherwise funds may be permanently lost. Donations are completely voluntary, are not an investment, and give no share of profit.
