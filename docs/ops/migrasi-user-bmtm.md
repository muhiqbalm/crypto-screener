# Migrasi BMTM dari root ke user `bmtm`

Status: **persiapan**. Kode dan skrip sudah siap di branch `chore/run-as-user-bmtm`; belum ada yang
dijalankan di VPS. Jadwal cutover ditentukan CEO.

Sekarang semua proses BMTM jalan sebagai root dari `/root`. Sesudah migrasi, semuanya jalan sebagai
user biasa `bmtm` dari `/srv/bmtm`, dan login root hanya untuk Andra. nginx, domain, port 8000/3000,
dan jalur trading (`src/trading`) tidak berubah.

## 1. Susunan folder

Satu akar: `BMTM_HOME` (default `/srv/bmtm`, home user `bmtm`, mode 700). Kode
(`src/config/paths.py`), file ecosystem PM2, dan semua skrip ops menurunkan path dari sini.
Variabel yang lebih spesifik (`LAB_ENGINE_PATH`, `LAB_ENGINE_PYTHON`, `LAB_DB_PATH`, dst.) tetap menang.

| Path baru | Isi | Dulu |
|---|---|---|
| `/srv/bmtm/crypto-screener` | backend live: kode, `.venv`, `.env`, `bmtm_trading.db`, `data/lab/lab.db`, `data/`, `output/` | `/root/crypto-screener` |
| `/srv/bmtm/crypto-screener-fe` | frontend live | `/root/crypto-screener-fe` |
| `/srv/bmtm/bmtm-lab-engine` | engine Lab (`LAB_ENGINE_PATH`) | `/root/bmtm-lab-engine` |
| `/srv/bmtm/bmtm-v2/venv` | Python engine Lab (`LAB_ENGINE_PYTHON`) | `/root/bmtm-v2/venv` |
| `/srv/bmtm/deploy`, `/srv/bmtm/fe-build` | folder kerja `bmtm-deploy` | `/root/deploy`, `/root/fe-build` |
| `/srv/bmtm/backups` | backup harian, mingguan, deploy, ssh | `/root/backups` |
| `/srv/bmtm/logs` | `bmtm-deploy.log`, `bmtm-backup.log`, `bmtm-watchdog.log` | `/var/log/bmtm-*.log` |
| `/srv/bmtm/bin` | `bmtm-deploy`, `bmtm-backup.sh`, `bmtm-restore-test.sh`, `bmtm-watchdog.py` | `/usr/local/bin` |
| `/srv/bmtm/etc` | `bmtm-backup.conf`, `bmtm.crontab`, `requirements/*.lock` | `/etc/default/bmtm-backup` |
| `/srv/bmtm/state` | state watchdog | `/var/lib/bmtm-watchdog` |
| `/srv/bmtm/.pm2` | PM2 milik bmtm; `logs/` = log app | `/root/.pm2` |
| `/srv/bmtm/.ssh/authorized_keys` | key SSH tim | `/root/.ssh/authorized_keys` |

Nama folder sengaja sama dengan yang lama; hanya awalannya pindah dari `/root` ke `/srv/bmtm`.
Alasannya: perpindahan mudah dicek dan mudah di-rollback, `~/crypto-screener` tetap benar untuk tim,
dan `bmtm-deploy` serta kebiasaan tim tidak berubah. Folder baru (`logs`, `bin`, `etc`, `state`)
menggantikan lokasi sistem yang tidak bisa ditulis oleh user biasa. Venv tidak pernah disalin; venv
dibuat ulang dari daftar paket venv lama (`pip freeze`) dan dicek harus sama persis.

PM2 milik bmtm dijalankan oleh unit systemd `pm2-bmtm` (sama dengan hasil `pm2 startup`). Ketiga app
didefinisikan di `ecosystem.config.js` (gabungan `ecosystem.api/lab/web.config.js`). API memakai
`kill_timeout` 30 detik. Cron pindah ke crontab user bmtm (`ops/cron/bmtm.crontab`).

## 2. Sebelum hari H (tanpa downtime)

1. Review lalu merge branch ini ke `main`. Branch ini tidak mengubah `src/trading`.
2. Di VPS, sebagai root, siapkan checkout yang memuat skrip ini, misalnya
   `git clone https://github.com/muhiqbalm/crypto-screener.git /root/bmtm-migrate-src`.
3. `bash ops/migrate-to-user.sh prepare --dry-run`. Baca rencananya, termasuk perbandingan definisi
   PM2 lama dengan yang baru (field yang aman saja, env hanya nama variabel).
4. `bash ops/migrate-to-user.sh prepare`. Langkah ini membuat user `bmtm` (shell bash, tanpa login
   password, grup `adm`), lalu menyalin kode dan data selagi app root tetap jalan. DB disalin lewat
   SQLite backup API, dan `.env` ikut tersalin tanpa dicetak. Sesudah itu prepare membuat venv baru,
   memasang pm2 untuk bmtm di `~/.local`, membuat unit `pm2-bmtm` dan pm2-logrotate (retain 30),
   lalu memasang alat ops ke `~/bin`. Key tim bertanda `bmtm-team:<nama>` ikut disalin.
5. File `.env` (backend, frontend, `fe-build`) dan `/etc/default/bmtm-backup` tidak ikut rsync.
   Masing-masing disalin sendiri (600, milik bmtm). Sesudah itu, di **salinannya saja**, nilai yang
   menunjuk ke `/root/...` diganti menjadi `/srv/bmtm/...`, misalnya `LAB_ENGINE_PATH` dan
   `LAB_ENGINE_PYTHON` (tanda kutip tetap dipertahankan, begitu juga daftar yang dipisah koma).
   File asli di `/root` tidak pernah ditulis. Yang dicetak hanya nama key-nya, nilainya tidak.
   Penggantian ini perlu karena tanpa itu nilai lama menang atas `BMTM_HOME`, padahal user bmtm
   tidak bisa membaca `/root`. Kalau sesudah penggantian masih ada nilai berisi `/root`, prepare
   **gagal** dan mencetak nama key-nya; ubah nilai itu di salinan di `/srv/bmtm`, lalu ulangi.
   Ubah `.env` di `/root` saja sampai cutover selesai, karena cutover menyalin ulang dari sana.
6. Uji: login `ssh bmtm@<server>` dengan key sendiri, lalu `pm2 ls` (baru ada pm2-logrotate).
   Kalau repo GitHub privat, siapkan akses baca untuk user bmtm (prepare memberi peringatan).

## 3. Hari H: cutover

Syarat: menit :15–:44 UTC, jauh dari close candle 4H (00/04/08/12/16/20 UTC); tidak ada job Lab
yang sedang jalan; API lama sehat; tidak ada deploy lain; salinan `.env` bersih dari `/root`
(dicek lagi di awal cutover).

```
bash ops/migrate-to-user.sh cutover --dry-run
bash ops/migrate-to-user.sh cutover        # ketik CUTOVER untuk lanjut
```

Urutannya:

1. Sinkron awal selagi app root masih jalan. `.env` disalin ulang dari `/root`, ditulis ulang,
   lalu dicek. Kalau masih ada `/root`, cutover berhenti di sini, sebelum ada yang dimatikan.
2. Cron root (`/etc/cron.d/bmtm-backup`, `bmtm-watchdog`) dipindah, supaya watchdog lama tidak
   mengirim alarm palsu.
3. App root dihentikan dengan urutan worker, web, lalu API. **Downtime mulai di sini.** Sesudah itu
   `pm2 save` root, supaya reboot tidak menyalakan app lama.
4. Sinkron akhir: folder backend, `lab.db` dan `bmtm_trading.db` (salinan konsisten),
   `TRADING_HALT`, dan log.
5. App bmtm dinyalakan, API lebih dulu. Webhook kembali begitu API baru sehat dan menolak passphrase
   yang salah (401). Sesudah itu worker dan web dinyalakan, lalu `pm2 save`.
6. Crontab bmtm dipasang. `/usr/local/bin/bmtm-deploy` milik root diganti penunjuk ke user bmtm.
7. Cek akhir.

Kalau ada error sesudah cron root dipindah, skrip langsung mengembalikan cron itu dan menyalakan
lagi app root. Kalau API baru sudah sempat jalan, skrip menjalankan rollback penuh.

**Perkiraan downtime.** Webhook dan API mati sejak `pm2 stop bmtm-api` sampai API baru menjawab:

- stop API: beberapa detik, paling lama 30 detik (`kill_timeout`);
- sinkron akhir: beberapa detik sampai sekitar 20 detik, tergantung ukuran `lab.db`;
- start API baru: sekitar 5–10 detik.

Totalnya sekitar **20–60 detik**, paling lama sekitar 2 menit. Web mati kurang lebih selama itu
ditambah sekitar 5 detik untuk start Next.js. Skrip mencetak angka sebenarnya. Webhook TradingView
yang datang di jendela ini **hilang**, karena TradingView tidak mengulang. Karena itu cutover hanya
dijalankan di menit :15–:44. Pastikan juga tidak ada strategi live di timeframe kecil yang mengirim
alert di jam itu.

## 4. Cara memastikan berhasil

Skrip mengecek sendiri:

- `GET /api/v1/health` 200;
- webhook dengan passphrase salah ditolak 401 (tidak pernah alert sungguhan);
- web `/login` 200;
- ketiga app online di PM2 bmtm tanpa restart;
- `bmtm-watchdog.py --status` OK semua, termasuk antrean Lab dan log webhook nginx.

Cek manual:

- buka web lalu login;
- `bmtm-deploy status` (sebagai bmtm);
- di close 4H berikutnya, cek live check dan Telegram;
- keesokan harinya, cek backup 02:30 di `~/backups/daily` dan `~/logs/bmtm-backup.log`;
- hari Senin, cek drill restore.

## 5. Rollback

```
bash ops/migrate-to-user.sh rollback       # root; ketik ROLLBACK
```

Rollback mencabut crontab bmtm, lalu menghentikan app bmtm dan menjalankan `pm2 save`. Data yang
ditulis instance baru disalin balik ke `/root`:

- `lab.db` dan `bmtm_trading.db`, lewat SQLite backup API. Salinan `/root` sebelumnya disimpan di
  `/var/backups/bmtm-migrate/rollback-*`.
- `data/` dan `output/`.
- status `TRADING_HALT`.

Sesudah itu cron root dan `bmtm-deploy` root dipulihkan, app root dinyalakan (API dulu), lalu dicek.
Yang tidak ikut disalin balik: perubahan `.env` di `/srv/bmtm` dan log PM2 bmtm. Bukti webhook sudah
tersimpan di `lab.db`. Folder `/srv/bmtm` dibiarkan, jadi prepare dan cutover bisa diulang.
Rollback hanya bisa dilakukan sebelum finalize.

## 6. Finalize (beberapa hari kemudian, kalau sudah stabil)

```
bash ops/migrate-to-user.sh finalize       # root; ketik FINALIZE
```

Finalize menghapus ketiga app dari PM2 root (lalu `pm2 save`). Folder lama di `/root` diarsipkan ke
`/var/backups/bmtm-migrate/root-bmtm-<tanggal>.tar.gz`, tanpa venv, `node_modules`, dan `.next`.
Arsip itu dicek dulu; kalau lolos, folder lama dihapus. Log PM2 lama dan alat lama di
`/usr/local/bin` disimpan, dan `/root/BMTM-SUDAH-PINDAH.txt` ditinggalkan sebagai penunjuk. Terakhir,
kalau PM2 root tidak memegang app lain, pm2-logrotate root dilepas, unit `pm2-root` dinonaktifkan, dan
daemon PM2 root dihentikan. Sesudah finalize, rollback lewat skrip sudah tidak bisa.

## 7. Yang tetap butuh root (lewat Andra)

- **nginx**: situs, reload, log. **certbot**: sertifikat.
- **apt**: paket sistem, misalnya `python3.12-venv`, Node, `rsync`.
- **systemd**: unit `pm2-bmtm` (dibuat sekali oleh prepare) dan reboot server.
- **Grup `adm` untuk bmtm** (dipasang oleh prepare). Grup ini dibutuhkan untuk membaca
  `/var/log/nginx/webhook.log` (watchdog) dan `access.log` (live check). Tanpa grup ini, watchdog
  melaporkan "log webhook nginx tidak bisa dibaca".
- **sshd config**, misalnya `PermitRootLogin`, dan opsional `AcceptEnv BMTM_DEPLOYER` supaya nama
  pelaku deploy terisi otomatis dari `SetEnv` di laptop masing-masing.
- fail2ban, needrestart, `ops/vps-hardening.sh`, dan membuat user lain.

Langkah root di dalam skrip migrasi ditandai `[ROOT]` di keluarannya.

## 8. Cara kerja tim sesudah root dikunci

- **Login**: `ssh bmtm@<server>` dengan key masing-masing. Key baru ditambahkan dengan
  `bash ~/crypto-screener/ops/add_team_ssh_key.sh <nama> <file.pub> --apply`, oleh bmtm atau root.
- **Deploy** (sebagai bmtm, tanpa sudo): `BMTM_DEPLOYER=<nama> bmtm-deploy be <ref>`,
  `bmtm-deploy fe <ref>`, `bmtm-deploy status`. Aturannya sama seperti sebelumnya:
  - backend hanya di menit :15–:44 UTC;
  - perubahan `src/trading` butuh `--allow-trading` dan OK dari CEO;
  - tes, backup, cek kesehatan, dan rollback otomatis tetap jalan.
- **Proses**: `pm2 ls`, `pm2 logs bmtm-api`, `pm2 restart bmtm-web`.
- **Log**: `~/.pm2/logs` (app), `~/logs` (deploy, backup, watchdog), `~/crypto-screener/output/logs`.
- **Backup**: `~/backups/daily`, `~/backups/weekly`, `~/backups/deploy-*`. **Cron**: `crontab -l`.
- **Memperbarui alat ops** sesudah deploy yang mengubahnya, misalnya
  `install -m 700 ~/crypto-screener/ops/bmtm-deploy.sh ~/bin/bmtm-deploy`.
- Semua yang butuh root lewat Andra (bagian 7).

## 9. Catatan

- Paket riset `_research/kit/kit.conf` masih menunjuk `/root/crypto-screener/...` dan
  `/root/research/inbox`. Sesudah migrasi, ganti ke `/srv/bmtm/...` dan login sebagai bmtm. Prepare
  ikut menyalin `/root/research` kalau folder itu ada.
- Workflow GitHub `.github/workflows/deploy.yml` (SSH lalu `./deploy.sh`) tidak lewat pengaman
  `bmtm-deploy`. Sebaiknya dimatikan; `bmtm-deploy` tetap satu-satunya jalur deploy.
- Kode di branch ini tetap aman kalau sempat ter-deploy ke instance root sebelum cutover. Log PM2
  milik user yang menjalankan proses dan log lama di `/var/log` tetap dibaca sampai file barunya ada.
