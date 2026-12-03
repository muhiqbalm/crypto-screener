#!/bin/bash
# migrate-to-user.sh — pindahkan BMTM dari root (/root/...) ke user bmtm (BMTM_HOME, default /srv/bmtm).
# Alat root (Andra), sekali pakai, dijalankan dari checkout repo yang berisi file ini.
# JANGAN dijalankan sebelum dijadwalkan CEO. Panduan: docs/ops/migrasi-user-bmtm.md
#
#   bash ops/migrate-to-user.sh prepare  [--dry-run]  user+folder, salin kode/data, venv baru, PM2 user (tanpa downtime)
#   bash ops/migrate-to-user.sh cutover  [--dry-run]  stop app root -> sinkron akhir -> start app bmtm -> cron -> cek
#   bash ops/migrate-to-user.sh rollback [--dry-run]  stop app bmtm -> salin balik DB/data -> cron + app root lagi
#   bash ops/migrate-to-user.sh finalize [--dry-run]  (beberapa hari kemudian) app keluar dari PM2 root, /root lama diarsip
#   bash ops/migrate-to-user.sh status                ringkasan, read-only
#
# --dry-run mencetak setiap perintah yang mengubah sesuatu tanpa menjalankannya (boleh oleh user mana
# pun; cek yang butuh root dilewati). Tanpa --dry-run: wajib root, minta konfirmasi (--yes untuk
# melewati), berhenti di error pertama, semua keluaran dicatat di /var/log/bmtm-migrate.log.
# cutover: --allow-running-jobs kalau job Lab yang sedang jalan boleh terpotong.
# Tidak pernah mencetak isi .env atau key. Menolak BMTM_HOME yang bukan folder milik user bmtm.
set -Eeuo pipefail
umask 077

BMTM_USER=${BMTM_USER:-bmtm}
BMTM_HOME=${BMTM_HOME:-/srv/bmtm}; BMTM_HOME=${BMTM_HOME%/}
OLD=${BMTM_OLD_HOME:-/root}; OLD=${OLD%/}          # lokasi lama (sumber migrasi)
OLD_PM2=$OLD/.pm2
SRC=$(cd "$(dirname "$0")/.." && pwd)              # checkout repo ini: ecosystem, ops/, crontab
PY=${PY:-/usr/bin/python3}
ENVTOOL=$SRC/ops/migrate_env_paths.py              # /root -> BMTM_HOME di salinan .env (nama key saja yang dicetak)
LOG=/var/log/bmtm-migrate.log
STASH=/var/backups/bmtm-migrate                    # milik root: cron root lama, salinan DB saat rollback, arsip
STATE_FILE=$STASH/state
API=http://127.0.0.1:8000
WEB=http://127.0.0.1:3000
SYS_PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
U_PATH=$BMTM_HOME/bin:$BMTM_HOME/.local/bin:$SYS_PATH
# Folder di $OLD yang ikut pindah (yang tidak ada dilewati).
CODE_DIRS="crypto-screener crypto-screener-fe bmtm-lab-engine bmtm-v2 research"
ROOT_CRON="bmtm-backup bmtm-watchdog"
OPS_LOGS="bmtm-deploy.log bmtm-backup.log bmtm-watchdog.log"
DB_EXCL=(--exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' --exclude='*.db-journal')

CMD=${1:-}; [ $# -gt 0 ] && shift
DRY=0; YES=0; ALLOW_JOBS=0
for a in "$@"; do
  case $a in
    --dry-run) DRY=1 ;;
    --yes) YES=1 ;;
    --allow-running-jobs) ALLOW_JOBS=1 ;;
    *) echo "opsi tidak dikenal: $a" >&2; exit 2 ;;
  esac
done
IS_ROOT=0; [ "$(id -u)" = 0 ] && IS_ROOT=1

ts()   { date -u +%FT%TZ; }
log()  { echo "[$(ts)] $*"; }
die()  { log "GAGAL: $*" >&2; emergency; exit 1; }
warn() { log "PERINGATAN: $*" >&2; }
# Cek persiapan: dry-run cukup memperingatkan (supaya rencananya tetap tercetak utuh).
fail() { if [ $DRY = 1 ]; then warn "$*"; else die "$*"; fi; }
# Setiap perintah yang mengubah sesuatu lewat run: dry-run hanya mencetak.
run()  { if [ $DRY = 1 ]; then echo "  [dry-run] $*"; else echo "  \$ $*"; "$@"; fi; }
# Bisa diperiksa sekarang? (cek yang butuh root dilewati saat dry-run oleh non-root)
can_probe() { [ $IS_ROOT = 1 ]; }
BMTM_ENV=(env HOME="$BMTM_HOME" BMTM_HOME="$BMTM_HOME" PM2_HOME="$BMTM_HOME/.pm2" PATH="$U_PATH" GIT_TERMINAL_PROMPT=0)
as_bmtm() { run runuser -u "$BMTM_USER" -- "${BMTM_ENV[@]}" "$@"; }      # mengubah, sebagai bmtm
q_bmtm()  { runuser -u "$BMTM_USER" -- "${BMTM_ENV[@]}" "$@"; }          # hanya membaca, sebagai bmtm
pm2_root() { run env PM2_HOME="$OLD_PM2" pm2 "$@"; }
own()     { echo "$BMTM_USER:$BMTM_USER"; }
code_of() { curl -s -o /dev/null -w '%{http_code}' -m 5 "$@" 2>/dev/null || true; }
wait_200() { local _; for _ in $(seq 1 "${2:-60}"); do [ "$(code_of "$1")" = 200 ] && return 0; sleep 1; done; return 1; }
# Webhook dengan passphrase salah harus 401 (tidak pernah alert sungguhan; sama dengan bmtm-deploy).
webhook_code() {
  code_of -X POST -H 'Content-Type: application/json' \
    -d '{"action":"open","symbol":"ETH/USDT:USDT","side":"long","size_type":"percent","size_value":1,"exchange":"binance","passphrase":"bmtm-migrate-healthcheck-invalid"}' \
    "$API/webhook/tradingview"
}
state() { if [ -r "$STATE_FILE" ]; then awk '{print $1}' "$STATE_FILE"; else echo none; fi; }
set_state() {
  if [ $DRY = 1 ]; then echo "  [dry-run] echo '$1' > $STATE_FILE"; return 0; fi
  mkdir -p "$STASH"; chmod 700 "$STASH"; echo "$1 $(ts)" > "$STATE_FILE"; log "status migrasi: $1"
}
confirm() {
  if [ $DRY = 1 ] || [ $YES = 1 ]; then return 0; fi
  printf 'Ketik %s untuk lanjut: ' "$1"; read -r ans
  [ "$ans" = "$1" ] || die "dibatalkan"
}
usage() { sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

# ---- pengaman ---------------------------------------------------------------------------------
guard() {
  case $BMTM_HOME in /*/*) ;; *) die "BMTM_HOME tidak valid: '$BMTM_HOME'" ;; esac
  case "$BMTM_HOME$OLD" in *[!A-Za-z0-9._/-]*) die "path hanya boleh huruf, angka, . _ - /: '$BMTM_HOME' '$OLD'" ;; esac
  case "$BMTM_HOME/" in *"/../"*|*"/./"*) die "BMTM_HOME tidak valid: '$BMTM_HOME'" ;; esac
  case $OLD in /*) ;; *) die "BMTM_OLD_HOME tidak valid: '$OLD'" ;; esac
  [ "${BMTM_HOME##*/}" = "$BMTM_USER" ] || die "BMTM_HOME harus berakhiran /$BMTM_USER (sekarang $BMTM_HOME)"
  case "$BMTM_HOME/" in "$OLD"/*) die "BMTM_HOME tidak boleh di dalam $OLD" ;; esac
  case "$OLD/" in "$BMTM_HOME"/*) die "$OLD tidak boleh di dalam BMTM_HOME" ;; esac
  # Jangan pernah mengambil alih folder user lain.
  if [ -e "$BMTM_HOME" ]; then
    local o; o=$(ls -ld "$BMTM_HOME" | awk '{print $3}')
    [ "$o" = "$BMTM_USER" ] || die "$BMTM_HOME sudah ada dan milik '$o', bukan $BMTM_USER; berhenti"
  fi
  if [ $IS_ROOT = 0 ]; then
    [ $DRY = 1 ] || die "jalankan sebagai root: sudo bash ops/migrate-to-user.sh $CMD"
    warn "bukan root: dry-run saja, cek yang butuh root dilewati"
  fi
  if [ $DRY = 0 ]; then
    mkdir -p "$STASH" "$(dirname "$LOG")"; chmod 700 "$STASH"
    exec > >(tee -a "$LOG") 2>&1
    log "=== migrate-to-user $CMD (BMTM_HOME=$BMTM_HOME, sumber $OLD, checkout $SRC) ==="
  fi
  trap 'on_err $? $LINENO' ERR
}
on_err() { log "BERHENTI: perintah gagal (exit $1) di baris $2; langkah berikutnya tidak dijalankan" >&2; emergency; exit "$1"; }
# Error di tengah cutover tidak boleh meninggalkan webhook mati.
#   CRIT=1: cron root sudah dipindah / app root (mungkin) stop, API bmtm belum start -> data di $OLD
#           belum berubah: cron + app root dinyalakan lagi.
#   CRIT=2: API bmtm sudah start (mungkin sudah menerima webhook) -> rollback penuh (DB disalin balik).
CRIT=0
emergency() {
  local c=$CRIT
  [ "$c" != 0 ] && [ $DRY = 0 ] || return 0
  CRIT=0; trap - ERR; set +e
  if [ "$c" = 2 ]; then
    log "PEMULIHAN OTOMATIS: rollback penuh ke app root" >&2
    do_rollback_steps
  else
    log "PEMULIHAN OTOMATIS: app root dinyalakan lagi (data di $OLD belum berubah)" >&2
    restore_root_cron
    env PM2_HOME="$OLD_PM2" pm2 start bmtm-api bmtm-lab-worker bmtm-web
    env PM2_HOME="$OLD_PM2" pm2 save
    wait_200 "$API/api/v1/health" 90 && log "API root sehat lagi" >&2 || log "API root BELUM sehat: cek SEGERA (pm2 logs bmtm-api)" >&2
  fi
}
in_home() { case "$1/" in "$BMTM_HOME"/*) ;; *) die "tujuan di luar BMTM_HOME: $1" ;; esac; }
in_old()  { case "$1/" in "$OLD"/*) ;; *) die "tujuan di luar $OLD: $1" ;; esac; }
# Jendela aman: menit :15-:44 UTC, jauh dari close candle 4H (00/04/08/12/16/20 UTC).
window() {
  local m; m=$((10#$(date -u +%M)))
  if [ "$m" -lt 15 ] || [ "$m" -gt 44 ]; then
    fail "$CMD hanya di menit :15-:44 UTC (sekarang $(date -u +%H:%M)): TradingView tidak mengulang webhook"
  fi
}

# ---- salin -------------------------------------------------------------------------------------
# sync_in SRC DST [opsi rsync]: $OLD -> BMTM_HOME, hasil milik bmtm, prioritas IO rendah.
sync_in() {
  local s=$1 d=$2; shift 2
  in_home "$d"
  [ -d "$s" ] || { log "  (lewati, tidak ada: $s)"; return 0; }
  run nice -n 19 ionice -c3 rsync -a --chown="$(own)" "$@" "$s/" "$d/"
}
# sync_back SRC DST [opsi]: BMTM_HOME -> $OLD (rollback), hasil milik root, tanpa --delete.
sync_back() {
  local s=$1 d=$2; shift 2
  in_old "$d"
  [ -d "$s" ] || [ $DRY = 1 ] || return 0
  run rsync -rlpt "$@" "$s/" "$d/"
}
# sqlite_copy SRC DST: salinan konsisten (online-backup API) + quick_check, ganti atomik,
# -wal/-shm lama di tujuan dibuang.
sqlite_copy() {
  run "$PY" - "$1" "$2" <<'PY'
import os, sqlite3, sys
src, dst = sys.argv[1:3]
tmp = dst + ".migrate-tmp"
if os.path.exists(tmp):
    os.remove(tmp)
s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
d = sqlite3.connect(tmp)
s.backup(d)
res = d.execute("PRAGMA quick_check").fetchone()[0]
d.close(); s.close()
if res != "ok":
    os.remove(tmp)
    sys.exit(f"quick_check {src}: {res}")
for ext in ("-wal", "-shm", "-journal"):
    if os.path.exists(dst + ext):
        os.remove(dst + ext)
os.replace(tmp, dst)
os.chmod(dst, 0o600)
PY
}
# Semua DB SQLite di folder backend lama (relatif terhadap folder itu).
dbs_in() { [ -d "$1" ] || return 0; (cd "$1" && find . -name '*.db' -type f -not -path './.venv/*' | sed 's#^\./##'); }
old_dbs() { dbs_in "$OLD/crypto-screener"; }
copy_dbs_in() {
  local rel
  for rel in $(old_dbs); do
    sqlite_copy "$OLD/crypto-screener/$rel" "$BMTM_HOME/crypto-screener/$rel"
    run chown "$(own)" "$BMTM_HOME/crypto-screener/$rel"
  done
}
# Backend: kode, .env, data/, output/, TRADING_HALT; DB tidak (lewat sqlite_copy).
sync_backend() {
  sync_in "$OLD/crypto-screener" "$BMTM_HOME/crypto-screener" --delete --exclude=.venv --exclude=__pycache__ \
    --exclude='.env*' "${DB_EXCL[@]}"
}
sync_pm2_logs() { sync_in "$OLD_PM2/logs" "$BMTM_HOME/.pm2/logs" --include='bmtm-*' --exclude='*'; }
# Semua kode + data tanpa DB. Kedua kalinya (cutover) hanya mengirim yang berubah.
sync_code_and_data() {
  sync_backend
  sync_in "$OLD/crypto-screener-fe" "$BMTM_HOME/crypto-screener-fe" --delete --exclude=.next/cache --exclude='.env*'
  sync_in "$OLD/bmtm-lab-engine" "$BMTM_HOME/bmtm-lab-engine" --delete
  sync_in "$OLD/bmtm-v2" "$BMTM_HOME/bmtm-v2" --delete --exclude=venv --exclude=__pycache__
  sync_in "$OLD/research" "$BMTM_HOME/research"
  sync_in "$OLD/backups/daily" "$BMTM_HOME/backups/daily"
  sync_in "$OLD/backups/weekly" "$BMTM_HOME/backups/weekly"
  sync_in "$OLD/deploy/state" "$BMTM_HOME/deploy/state"
  sync_in "$OLD/deploy/repos" "$BMTM_HOME/deploy/repos"
  local f
  for f in "$OLD"/bmtm_webhook_evidence*.log; do
    if [ -f "$f" ]; then run install -m 600 -o "$BMTM_USER" -g "$BMTM_USER" "$f" "$BMTM_HOME/${f##*/}"; fi
  done
}
# .env* dan config backup: disalin tanpa rsync, lalu path lama ($OLD/...) di NILAI-nya diganti ke
# BMTM_HOME, hanya di salinan (file asli di $OLD tidak pernah ditulis). Tanpa ini, misalnya
# LAB_ENGINE_PATH=$OLD/bmtm-lab-engine menang atas BMTM_HOME, padahal bmtm tidak bisa membaca $OLD.
env_copy() {  # env_copy SRC DST
  local s=$1 d=$2
  in_home "$d"
  run install -m 600 -o "$BMTM_USER" -g "$BMTM_USER" "$s" "$d"
  if [ $DRY = 1 ] && [ -r "$s" ]; then "$PY" "$ENVTOOL" plan --old "$OLD" --new "$BMTM_HOME" "$s"; fi
  run "$PY" "$ENVTOOL" rewrite --old "$OLD" --new "$BMTM_HOME" "$d"
}
env_files_new() {  # salinan yang sekarang ada di BMTM_HOME
  local d f
  for d in crypto-screener crypto-screener-fe fe-build; do
    for f in "$BMTM_HOME/$d"/.env*; do if [ -f "$f" ]; then echo "$f"; fi; done
  done
  if [ -f "$BMTM_HOME/etc/bmtm-backup.conf" ]; then echo "$BMTM_HOME/etc/bmtm-backup.conf"; fi
}
copy_env_files() {
  local d f
  for d in crypto-screener crypto-screener-fe fe-build; do
    for f in "$OLD/$d"/.env*; do
      [ -f "$f" ] || continue
      [ -d "$BMTM_HOME/$d" ] || run install -d -m 700 -o "$BMTM_USER" -g "$BMTM_USER" "$BMTM_HOME/$d"
      env_copy "$f" "$BMTM_HOME/$d/${f##*/}"
    done
  done
  if [ -f /etc/default/bmtm-backup ]; then env_copy /etc/default/bmtm-backup "$BMTM_HOME/etc/bmtm-backup.conf"; fi
}
env_check() {  # tidak boleh ada nilai yang masih menunjuk ke $OLD (hanya nama key yang dicetak)
  local files
  files=$(env_files_new)
  if [ -z "$files" ]; then log "  (belum ada salinan .env untuk dicek)"; return 0; fi
  # shellcheck disable=SC2086
  "$PY" "$ENVTOOL" check --old "$OLD" --new "$BMTM_HOME" $files \
    || fail "salinan .env masih berisi $OLD (nama key di atas): ubah nilainya di $BMTM_HOME, lalu ulangi"
  log "  salinan .env bersih dari $OLD"
}

# Ecosystem PM2 + alat ops dari checkout ini (sync --delete di atas bisa menimpanya).
install_ops_files() {
  local f
  for f in ecosystem.config.js ecosystem.api.config.js ecosystem.lab.config.js ecosystem.web.config.js; do
    run install -m 600 -o "$BMTM_USER" -g "$BMTM_USER" "$SRC/$f" "$BMTM_HOME/crypto-screener/$f"
  done
  run install -m 700 -o "$BMTM_USER" -g "$BMTM_USER" "$SRC/ops/bmtm-deploy.sh" "$BMTM_HOME/bin/bmtm-deploy"
  run install -m 700 -o "$BMTM_USER" -g "$BMTM_USER" "$SRC/ops/backup/bmtm-backup.sh" "$BMTM_HOME/bin/bmtm-backup.sh"
  run install -m 700 -o "$BMTM_USER" -g "$BMTM_USER" "$SRC/ops/backup/bmtm-restore-test.sh" "$BMTM_HOME/bin/bmtm-restore-test.sh"
  run install -m 700 -o "$BMTM_USER" -g "$BMTM_USER" "$SRC/ops/watchdog/bmtm-watchdog.py" "$BMTM_HOME/bin/bmtm-watchdog.py"
  render "$SRC/ops/cron/bmtm.crontab" "$BMTM_HOME/etc/bmtm.crontab" 600 "$(own)"
}
# render SRC DST MODE OWNER: salin template dengan /srv/bmtm diganti BMTM_HOME.
render() {
  if [ $DRY = 1 ]; then echo "  [dry-run] sed 's#/srv/bmtm#$BMTM_HOME#g' $1 > $2 (mode $3, $4)"; return 0; fi
  sed -e "s#/srv/bmtm#$BMTM_HOME#g" -e "s#^User=bmtm\$#User=$BMTM_USER#" "$1" > "$2.tmp"
  chmod "$3" "$2.tmp"; chown "$4" "$2.tmp"; mv -f "$2.tmp" "$2"
  echo "  \$ render $1 -> $2"
}

# ---- venv (dibuat ulang dari daftar paket venv lama, tidak pernah disalin) ---------------------
base_python() {  # venv lama -> interpreter dasar (harus di luar $OLD)
  local cfg=$1/pyvenv.cfg home ver py
  [ -r "$cfg" ] || { fail "tidak bisa membaca $cfg"; echo /usr/bin/python3; return 0; }
  home=$(sed -n 's/^home *= *//p' "$cfg")
  ver=$(sed -n 's/^version\(_info\)\{0,1\} *= *\([0-9]*\.[0-9]*\).*/\2/p' "$cfg" | head -1)
  py=$home/python$ver; [ -x "$py" ] || py=$home/python3
  case "$py/" in "$OLD"/*) fail "venv $1 dibuat dari Python di $OLD ($py); root perlu memasang python$ver sistem (apt)" ;; esac
  [ -x "$py" ] || fail "Python dasar venv tidak ada: $py (root: apt install python$ver python$ver-venv)"
  echo "$py"
}
rebuild_venv() {  # rebuild_venv VENV_LAMA VENV_BARU NAMA
  local old=$1 new=$2 lock=$BMTM_HOME/etc/requirements/$3.lock py
  in_home "$new"
  [ -x "$old/bin/python" ] || { fail "venv lama tidak ada: $old"; return 0; }
  py=$(base_python "$old")
  if can_probe; then
    "$py" -c 'import ensurepip' 2>/dev/null || fail "$py tanpa modul venv (root: apt install python3-venv untuk versi itu)"
    if "$old/bin/python" -m pip freeze 2>/dev/null | grep -qE '^-e |@ file://'; then
      fail "$old punya paket editable/lokal; buat venv baru secara manual"
    fi
  fi
  run sh -c "'$old/bin/python' -m pip freeze --disable-pip-version-check > '$lock'"
  run chown "$(own)" "$lock"
  [ -x "$new/bin/python" ] || as_bmtm "$py" -m venv "$new"
  as_bmtm "$new/bin/python" -m pip install -q --disable-pip-version-check -r "$lock"
  venv_same "$old" "$new"
}
venv_same() {  # paket venv baru harus sama persis dengan yang lama
  if ! can_probe || [ ! -x "$2/bin/python" ]; then echo "  [dry-run] bandingkan pip freeze $1 vs $2"; return 0; fi
  if ! diff <("$1/bin/python" -m pip freeze --disable-pip-version-check) \
            <(q_bmtm "$2/bin/python" -m pip freeze --disable-pip-version-check) >/dev/null; then
    fail "paket $2 beda dengan $1; jalankan prepare lagi"
  else
    log "  venv $2 = $1 (pip freeze sama)"
  fi
}

# ---- PM2 milik bmtm ----------------------------------------------------------------------------
setup_pm2() {
  local ver=latest pkg major
  command -v node >/dev/null || fail "node tidak ada (root: pasang Node 20)"
  major=$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)
  [ "$major" -ge 20 ] || fail "Node $major terlalu lama, butuh >= 20 (root)"
  if command -v pm2 >/dev/null; then   # versi PM2 root yang sekarang, supaya perilakunya sama
    pkg=$(dirname "$(dirname "$(readlink -f "$(command -v pm2)")")")/package.json
    [ -f "$pkg" ] && ver=$(node -p "require('$pkg').version" 2>/dev/null || echo latest)
  fi
  [ -x "$BMTM_HOME/.local/bin/pm2" ] || as_bmtm npm install -g --no-fund --no-audit --prefix "$BMTM_HOME/.local" "pm2@$ver"
  local unit=/etc/systemd/system/pm2-$BMTM_USER.service
  if [ ! -f "$unit" ]; then
    render "$SRC/ops/systemd/pm2-bmtm.service" "$unit" 644 root:root
    run systemctl daemon-reload
    run systemctl enable "pm2-$BMTM_USER"
  fi
  run systemctl start "pm2-$BMTM_USER"
  [ -d "$BMTM_HOME/.pm2/modules/pm2-logrotate" ] || as_bmtm pm2 install pm2-logrotate
  # setelan pm2-logrotate root ikut dipakai; retain tetap 30
  if [ -r "$OLD_PM2/module_conf.json" ]; then
    local k v
    while IFS=$'\t' read -r k v; do
      [ -n "$k" ] && [ "$k" != retain ] && as_bmtm pm2 set "pm2-logrotate:$k" "$v"
    done < <("$PY" -c 'import json,sys
for k, v in (json.load(open(sys.argv[1])).get("pm2-logrotate") or {}).items():
    if isinstance(v, bool):
        v = str(v).lower()
    if isinstance(v, (str, int, float)):
        print("%s\t%s" % (k, v))' "$OLD_PM2/module_conf.json")
  fi
  as_bmtm pm2 set pm2-logrotate:retain 30
}

# Definisi app di PM2 root vs ecosystem baru: hanya field aman, env hanya NAMA variabel.
compare_pm2() {
  can_probe || { log "  (perbandingan PM2 root dilewati: butuh root)"; return 0; }
  log "Definisi PM2 root sekarang (bandingkan dengan ecosystem baru di bawahnya):"
  PM2_HOME=$OLD_PM2 pm2 jlist 2>/dev/null | "$PY" -c 'import json,sys
for p in json.load(sys.stdin):
    if not str(p.get("name","")).startswith("bmtm-"): continue
    e = p.get("pm2_env") or {}
    keys = ("pm_cwd", "pm_exec_path", "args", "exec_interpreter", "kill_timeout", "max_memory_restart", "status")
    print("  %s: " % p["name"] + " ".join("%s=%s" % (k, e.get(k)) for k in keys))
    print("     env:", " ".join(sorted(k for k in (e.get("env") or {}) if k.startswith(("LAB_", "BMTM", "PYTHON", "NODE")))))' || warn "pm2 jlist root gagal dibaca"
  BMTM_HOME=$BMTM_HOME node -e 'for (const a of require(process.argv[1]).apps) console.log(`  baru ${a.name}: cwd=${a.cwd} script=${a.script} args=${a.args||""} interpreter=${a.interpreter||""} kill_timeout=${a.kill_timeout||""} max_memory_restart=${a.max_memory_restart||""}\n     env: ${Object.keys(a.env||{}).filter(k=>/^(LAB_|BMTM|PYTHON|NODE)/.test(k)).sort().join(" ")}`)' "$SRC/ecosystem.config.js"
}

# ---- prepare -----------------------------------------------------------------------------------
do_prepare() {
  guard
  case $(state) in none|prepared|rolledback) ;; *) die "status migrasi '$(state)': prepare hanya sebelum cutover (atau sesudah rollback)" ;; esac
  for f in ecosystem.config.js ecosystem.api.config.js ecosystem.web.config.js ops/cron/bmtm.crontab ops/systemd/pm2-bmtm.service \
           ops/migrate_env_paths.py; do
    [ -f "$SRC/$f" ] || die "checkout $SRC tidak berisi $f (pakai checkout yang memuat perubahan ini)"
  done
  for t in rsync runuser curl node; do command -v "$t" >/dev/null || fail "perintah $t tidak ada"; done
  [ -x "$PY" ] || fail "$PY tidak ada"
  if [ -f /etc/cron.allow ] && ! grep -qx "$BMTM_USER" /etc/cron.allow; then fail "root: tambahkan $BMTM_USER ke /etc/cron.allow"; fi
  if can_probe; then  # ruang disk: semua yang disalin + 10%
    local need=0 d free
    for d in $CODE_DIRS; do [ -d "$OLD/$d" ] && need=$((need + $(du -sk --exclude=.venv --exclude=venv "$OLD/$d" | awk '{print $1}'))); done
    free=$(df -Pk "$(dirname "$BMTM_HOME")" | awk 'NR==2 {print $4}')
    log "ruang disk: perlu ~$((need * 11 / 10 / 1024)) MB, tersedia $((free / 1024)) MB"
    [ $((need * 11 / 10)) -lt "$free" ] || fail "ruang disk tidak cukup untuk salinan di $BMTM_HOME"
  fi
  log "Rencana prepare (tanpa downtime; app root tetap jalan). Langkah [ROOT] hanya bisa oleh root."
  confirm PREPARE

  log "1. [ROOT] user $BMTM_USER: shell bash, tanpa login password, home $BMTM_HOME (700), grup adm (baca log nginx)"
  if ! getent passwd "$BMTM_USER" >/dev/null 2>&1; then
    run useradd --create-home --home-dir "$BMTM_HOME" --shell /bin/bash --user-group "$BMTM_USER"
  elif [ "$(getent passwd "$BMTM_USER" | cut -d: -f6)" != "$BMTM_HOME" ]; then
    die "user $BMTM_USER sudah ada dengan home lain: $(getent passwd "$BMTM_USER" | cut -d: -f6)"
  fi
  run usermod -p '*' "$BMTM_USER"          # tidak ada password yang cocok: hanya key SSH
  run usermod -aG adm "$BMTM_USER"
  run chmod 700 "$BMTM_HOME"
  run install -d -m 700 -o "$BMTM_USER" -g "$BMTM_USER" "$BMTM_HOME/bin" "$BMTM_HOME/etc" "$BMTM_HOME/etc/requirements" \
    "$BMTM_HOME/logs" "$BMTM_HOME/state" "$BMTM_HOME/tmp" "$BMTM_HOME/backups" "$BMTM_HOME/deploy" "$BMTM_HOME/.ssh" "$BMTM_HOME/.pm2"

  log "2. [ROOT] salin kode + data (DB lewat SQLite backup API), .env ikut tanpa dicetak"
  sync_code_and_data
  copy_dbs_in
  log "   .env*: salin (600, milik $BMTM_USER), lalu $OLD/... di nilainya -> $BMTM_HOME/... (salinan saja)"
  copy_env_files
  env_check
  if [ -f "$OLD/.config/rclone/rclone.conf" ]; then
    run install -d -m 700 -o "$BMTM_USER" -g "$BMTM_USER" "$BMTM_HOME/.config" "$BMTM_HOME/.config/rclone"
    run install -m 600 -o "$BMTM_USER" -g "$BMTM_USER" "$OLD/.config/rclone/rclone.conf" "$BMTM_HOME/.config/rclone/rclone.conf"
  fi
  copy_team_keys

  log "3. venv baru sebagai $BMTM_USER (paket persis sama dengan venv lama, dari PyPI)"
  rebuild_venv "$OLD/crypto-screener/.venv" "$BMTM_HOME/crypto-screener/.venv" screener
  rebuild_venv "$OLD/bmtm-v2/venv" "$BMTM_HOME/bmtm-v2/venv" lab-engine
  local plock=$BMTM_HOME/etc/requirements/pytools.lock
  if [ -d "$OLD/deploy/pytools" ]; then
    run sh -c "'$OLD/crypto-screener/.venv/bin/python' -m pip freeze --path '$OLD/deploy/pytools' > '$plock'"
  else
    run sh -c "grep -vE '^[[:space:]]*(-r|#|\$)' '$SRC/requirements-dev.txt' > '$plock'"
  fi
  run chown "$(own)" "$plock"
  as_bmtm "$BMTM_HOME/crypto-screener/.venv/bin/python" -m pip install -q --disable-pip-version-check --upgrade --target "$BMTM_HOME/deploy/pytools" -r "$plock"

  log "4. PM2 untuk $BMTM_USER: pm2 di ~/.local, [ROOT] unit systemd pm2-$BMTM_USER (sekali), pm2-logrotate"
  setup_pm2

  log "5. alat ops ke ~/bin, crontab (dipasang saat cutover), ecosystem PM2, PATH di ~/.profile"
  install_ops_files
  add_profile

  log "6. cek"
  compare_pm2
  if can_probe && [ -d "$BMTM_HOME/deploy/repos/be/.git" ]; then
    q_bmtm git -C "$BMTM_HOME/deploy/repos/be" ls-remote -q origin HEAD >/dev/null 2>&1 \
      || warn "user $BMTM_USER belum bisa fetch repo GitHub (repo privat?): siapkan akses read untuk bmtm sebelum bmtm-deploy"
  fi
  set_state prepared
  log "prepare selesai. Berikutnya (dijadwalkan, menit :15-:44 UTC): bash ops/migrate-to-user.sh cutover --dry-run, lalu cutover"
}

copy_team_keys() {  # key aktif bertanda bmtm-team:<nama> dari authorized_keys root -> user bmtm
  local src=$OLD/.ssh/authorized_keys dst=$BMTM_HOME/.ssh/authorized_keys
  if ! can_probe; then echo "  [dry-run] salin key aktif 'bmtm-team:*' dari $src ke $dst (600, milik $BMTM_USER)"; return 0; fi
  [ -f "$src" ] || { warn "tidak ada $src; tambahkan key tim dengan ops/add_team_ssh_key.sh"; return 0; }
  local keys names other
  keys=$(grep -vE '^[[:space:]]*#' "$src" | grep -E ' bmtm-team:[a-z][a-z0-9-]*( |$)' || true)
  names=$(printf '%s\n' "$keys" | grep -oE 'bmtm-team:[a-z][a-z0-9-]*' | tr '\n' ' ' || true)
  other=$(grep -vE '^[[:space:]]*#' "$src" | grep -E '(ssh-|ecdsa-|sk-)' | grep -vcE ' bmtm-team:' || true)
  log "  key tim yang disalin: ${names:-tidak ada}; key lain di root (tidak disalin): $other"
  if [ $DRY = 1 ]; then echo "  [dry-run] tambahkan key itu ke $dst (600, milik $BMTM_USER)"; return 0; fi
  [ -n "$keys" ] || return 0
  [ -f "$dst" ] || install -m 600 -o "$BMTM_USER" -g "$BMTM_USER" /dev/null "$dst"
  local line blob
  while IFS= read -r line; do
    blob=$(printf '%s\n' "$line" | awk '{for (i = 1; i < NF; i++) if ($i ~ /^(ssh-|ecdsa-|sk-)/) { print $(i+1); exit }}')
    [ -n "$blob" ] && ! grep -qF "$blob" "$dst" && printf '%s\n' "$line" >> "$dst"
  done <<< "$keys"
  chmod 600 "$dst"; chown "$(own)" "$dst"
}

add_profile() {
  local f=$BMTM_HOME/.profile
  if [ -f "$f" ] && grep -q '>>> bmtm >>>' "$f"; then return 0; fi
  if [ $DRY = 1 ]; then echo "  [dry-run] tambah blok BMTM_HOME/PM2_HOME/PATH ke $f"; return 0; fi
  printf '%s\n' '# >>> bmtm >>> (ops/migrate-to-user.sh)' "export BMTM_HOME=$BMTM_HOME" \
    "export PM2_HOME=$BMTM_HOME/.pm2" "PATH=\"$BMTM_HOME/bin:$BMTM_HOME/.local/bin:\$PATH\"" '# <<< bmtm <<<' >> "$f"
  chown "$(own)" "$f"
}

# ---- cutover -----------------------------------------------------------------------------------
preflight_cutover() {
  local p
  for p in "$BMTM_HOME/crypto-screener/.venv/bin/python" "$BMTM_HOME/bmtm-v2/venv/bin/python" \
           "$BMTM_HOME/.local/bin/pm2" "$BMTM_HOME/etc/bmtm.crontab" "$BMTM_HOME/crypto-screener/.env" \
           "$BMTM_HOME/crypto-screener-fe/.next" "$BMTM_HOME/crypto-screener-fe/node_modules" \
           "/etc/systemd/system/pm2-$BMTM_USER.service"; do
    [ -e "$p" ] || fail "belum ada: $p (jalankan prepare dulu)"
  done
  env_check
  can_probe || return 0
  id -nG "$BMTM_USER" | tr ' ' '\n' | grep -qx adm || fail "$BMTM_USER belum di grup adm"
  venv_same "$OLD/crypto-screener/.venv" "$BMTM_HOME/crypto-screener/.venv"
  venv_same "$OLD/bmtm-v2/venv" "$BMTM_HOME/bmtm-v2/venv"
  [ "$(code_of "$API/api/v1/health")" = 200 ] || fail "API root sekarang tidak sehat; jangan migrasi sistem yang sedang rusak"
  local lab=$OLD/crypto-screener/data/lab/lab.db n=0
  [ -f "$lab" ] && n=$("$PY" -c 'import sqlite3,sys
c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=10)
print(c.execute("select count(*) from lab_jobs where status = ?", ("running",)).fetchone()[0])' "$lab")
  if [ "$n" -gt 0 ] && [ $ALLOW_JOBS = 0 ]; then
    fail "$n job Lab sedang jalan; tunggu selesai, atau --allow-running-jobs (job itu terpotong)"
  fi
}
stash_root_cron() {  # pindahkan cron root (supaya watchdog lama tidak alarm palsu saat app root berhenti)
  local c
  run install -d -m 700 "$STASH/cron.d"
  for c in $ROOT_CRON; do
    if [ -f "/etc/cron.d/$c" ] || [ $DRY = 1 ]; then run mv -f "/etc/cron.d/$c" "$STASH/cron.d/$c"; fi
  done
}
restore_root_cron() {
  local c
  for c in $ROOT_CRON; do
    if [ -f "$STASH/cron.d/$c" ] || [ $DRY = 1 ]; then run cp -p "$STASH/cron.d/$c" "/etc/cron.d/$c"; fi
  done
}
final_sync() {  # app root sudah berhenti: hanya yang ditulis app (folder lain sudah di langkah 2)
  sync_backend
  copy_dbs_in
  sync_pm2_logs
  local f
  for f in $OPS_LOGS; do  # riwayat log ops lama; jangan menimpa log baru
    if [ -f "/var/log/$f" ] && [ ! -e "$BMTM_HOME/logs/$f" ]; then
      run install -m 600 -o "$BMTM_USER" -g "$BMTM_USER" "/var/log/$f" "$BMTM_HOME/logs/$f"
    fi
  done
  if [ -f /var/lib/bmtm-watchdog/state.json ] && [ ! -e "$BMTM_HOME/state/bmtm-watchdog.json" ]; then
    run install -m 600 -o "$BMTM_USER" -g "$BMTM_USER" /var/lib/bmtm-watchdog/state.json "$BMTM_HOME/state/bmtm-watchdog.json"
  fi
  install_ops_files
}
pm2_user_names() { can_probe || return 0; q_bmtm pm2 jlist 2>/dev/null | "$PY" -c 'import json,sys
print(" ".join(p["name"] for p in json.load(sys.stdin) if p["name"].startswith("bmtm-")))' 2>/dev/null || true; }
start_user_app() { as_bmtm pm2 start "$BMTM_HOME/crypto-screener/ecosystem.config.js" --only "$1"; }

do_cutover() {
  guard
  case $(state) in prepared|rolledback) ;; *) fail "status migrasi '$(state)': cutover butuh prepare dulu" ;; esac
  window
  preflight_cutover
  log "Rencana cutover: sinkron awal (online) + cek .env -> cron root dipindah -> stop app root -> sinkron akhir"
  log "-> start app bmtm (API dulu) -> cek -> crontab bmtm. Webhook mati dari stop bmtm-api sampai API baru sehat."
  confirm CUTOVER
  local t0 t1 tw0 tw1 old
  log "1. sinkron awal (app root masih jalan); .env disalin ulang dari $OLD lalu ditulis ulang + dicek"
  sync_code_and_data
  sync_pm2_logs
  copy_env_files
  env_check
  log "2. [ROOT] cron root dipindah ke $STASH/cron.d (supaya watchdog lama tidak alarm palsu)"
  stash_root_cron
  CRIT=1   # dari sini, error apa pun -> cron + app root dipulihkan otomatis
  log "3. [ROOT] stop app root: worker, web, lalu API (DOWNTIME mulai); pm2 save root supaya reboot tidak menyalakannya"
  pm2_root stop bmtm-lab-worker
  tw0=$(date +%s); pm2_root stop bmtm-web
  t0=$(date +%s); pm2_root stop bmtm-api
  pm2_root save
  log "4. sinkron akhir: DB (SQLite backup API), data/, output/, TRADING_HALT, log"
  final_sync
  log "5. start app bmtm (API dulu)"
  run systemctl start "pm2-$BMTM_USER"
  old=$(pm2_user_names)
  if [ -n "$old" ]; then as_bmtm pm2 delete $old; fi
  CRIT=2
  start_user_app bmtm-api
  if [ $DRY = 0 ] && ! { wait_200 "$API/api/v1/health" 90 && [ "$(webhook_code)" = 401 ]; }; then
    die "API bmtm tidak sehat atau webhook tidak menolak passphrase salah; cutover dibatalkan (rollback otomatis)"
  fi
  CRIT=0
  t1=$(date +%s)
  set_state cutover      # sejak API bmtm melayani webhook, masalah berikutnya ditangani dengan rollback
  start_user_app bmtm-lab-worker
  start_user_app bmtm-web
  as_bmtm pm2 save
  if [ $DRY = 0 ]; then
    wait_200 "$WEB/login" 90 || die "web /login tidak 200 (API + webhook sudah jalan). Cek: pm2 logs bmtm-web; rollback kalau perlu"
    tw1=$(date +%s)
    log "downtime webhook/API: $((t1 - t0)) dtk; web: $((tw1 - tw0)) dtk"
  fi
  log "6. [ROOT] crontab user $BMTM_USER dipasang; bmtm-deploy root diganti penunjuk ke user bmtm"
  run crontab -u "$BMTM_USER" "$BMTM_HOME/etc/bmtm.crontab"
  if [ -f /usr/local/bin/bmtm-deploy ] && [ ! -f "$STASH/usr-local-bin/bmtm-deploy" ]; then
    run install -d -m 700 "$STASH/usr-local-bin"
    run mv /usr/local/bin/bmtm-deploy "$STASH/usr-local-bin/bmtm-deploy"
    render "$SRC/ops/bmtm-deploy-moved.sh" /usr/local/bin/bmtm-deploy 755 root:root
  fi
  log "7. cek akhir"
  check_user_instance
  log "cutover selesai. Pantau 1 jam: pm2 ls (sebagai bmtm), $BMTM_HOME/logs, Telegram watchdog. finalize setelah beberapa hari stabil."
}
check_user_instance() {
  [ $DRY = 1 ] && { echo "  [dry-run] cek: API 200, webhook passphrase salah 401, web /login 200, PM2 bmtm online, watchdog --status"; return 0; }
  local bad=0 c
  c=$(code_of "$API/api/v1/health"); log "  API /api/v1/health: $c"; [ "$c" = 200 ] || bad=1
  c=$(webhook_code); log "  webhook passphrase salah: $c (harus 401)"; [ "$c" = 401 ] || bad=1
  c=$(code_of "$WEB/login"); log "  web /login: $c"; [ "$c" = 200 ] || bad=1
  sleep 15   # app yang crash-loop terlihat dari jumlah restart
  q_bmtm pm2 jlist | "$PY" -c 'import json,sys
bad = 0
for p in json.load(sys.stdin):
    if not p["name"].startswith("bmtm-"): continue
    e = p["pm2_env"]
    print("  pm2 %s: %s, restart %s" % (p["name"], e["status"], e.get("restart_time", 0)))
    bad |= e["status"] != "online"
sys.exit(1 if bad else 0)' || bad=1
  q_bmtm "$PY" "$BMTM_HOME/bin/bmtm-watchdog.py" --status | sed 's/^/  watchdog /'
  q_bmtm "$PY" "$BMTM_HOME/bin/bmtm-watchdog.py" --status | grep -q MASALAH && bad=1
  [ $bad = 0 ] || die "ada cek yang gagal (lihat di atas); API/webhook diputuskan operator: perbaiki, atau rollback"
  log "  semua cek OK"
}

# ---- rollback ----------------------------------------------------------------------------------
do_rollback() {
  guard
  case $(state) in cutover) ;; *) fail "status migrasi '$(state)': rollback hanya sesudah cutover (sebelum finalize)" ;; esac
  local m; m=$((10#$(date -u +%M)))
  if [ "$m" -lt 15 ] || [ "$m" -gt 44 ]; then warn "di luar menit :15-:44 UTC; lanjutkan hanya kalau instance bmtm rusak"; fi
  log "Rencana rollback: crontab bmtm dicabut -> stop app bmtm -> DB/data yang ditulis instance bmtm disalin balik"
  log "ke $OLD (salinan $OLD sekarang disimpan dulu) -> cron root + bmtm-deploy root pulih -> start app root -> cek"
  confirm ROLLBACK
  do_rollback_steps
  set_state rolledback
  log "rollback selesai. Folder $BMTM_HOME dibiarkan (prepare/cutover bisa diulang)."
}
do_rollback_steps() {
  local keep rel
  keep=$STASH/rollback-$(date -u +%Y%m%dT%H%M%SZ)
  log "R1. [ROOT] crontab $BMTM_USER dicabut (disimpan di $keep)"
  run install -d -m 700 "$keep"
  if [ $DRY = 1 ]; then echo "  [dry-run] crontab -u $BMTM_USER -l > $keep/bmtm.crontab; crontab -u $BMTM_USER -r"
  elif crontab -u "$BMTM_USER" -l > "$keep/bmtm.crontab" 2>/dev/null; then run crontab -u "$BMTM_USER" -r; fi
  log "R2. stop app bmtm; pm2 save bmtm (reboot tidak menyalakannya)"
  as_bmtm pm2 stop bmtm-lab-worker bmtm-web bmtm-api || true
  as_bmtm pm2 save || true
  log "R3. [ROOT] data yang ditulis instance bmtm -> $OLD: DB (lab.db, bmtm_trading.db, ...), data/, output/, TRADING_HALT"
  for rel in $( { dbs_in "$BMTM_HOME/crypto-screener"; old_dbs; } | sort -u); do
    if [ ! -f "$BMTM_HOME/crypto-screener/$rel" ] && [ $DRY = 0 ]; then continue; fi
    if [ -f "$OLD/crypto-screener/$rel" ]; then run install -D -m 600 "$OLD/crypto-screener/$rel" "$keep/db/$rel"; fi
    sqlite_copy "$BMTM_HOME/crypto-screener/$rel" "$OLD/crypto-screener/$rel"
  done
  sync_back "$BMTM_HOME/crypto-screener/data" "$OLD/crypto-screener/data" "${DB_EXCL[@]}"
  sync_back "$BMTM_HOME/crypto-screener/output" "$OLD/crypto-screener/output"
  if [ -f "$BMTM_HOME/crypto-screener/TRADING_HALT" ]; then
    run cp -p "$BMTM_HOME/crypto-screener/TRADING_HALT" "$OLD/crypto-screener/TRADING_HALT"
  elif [ -f "$OLD/crypto-screener/TRADING_HALT" ]; then
    run rm -f "$OLD/crypto-screener/TRADING_HALT"
  fi
  log "R4. [ROOT] cron root + bmtm-deploy root dipulihkan"
  restore_root_cron
  if [ -f "$STASH/usr-local-bin/bmtm-deploy" ]; then run mv -f "$STASH/usr-local-bin/bmtm-deploy" /usr/local/bin/bmtm-deploy; fi
  log "R5. [ROOT] start app root (API dulu), pm2 save root"
  pm2_root start bmtm-api
  if [ $DRY = 0 ]; then wait_200 "$API/api/v1/health" 90 || die "API root tidak sehat setelah rollback: cek SEGERA (pm2 logs bmtm-api)"; fi
  pm2_root start bmtm-lab-worker bmtm-web
  pm2_root save
  if [ $DRY = 0 ]; then
    log "  webhook passphrase salah: $(webhook_code) (harus 401); web /login: $(wait_200 "$WEB/login" 90 && echo 200 || echo GAGAL)"
  fi
  log "  Tidak disalin balik: perubahan .env di $BMTM_HOME dan log PM2 bmtm (bukti webhook sudah ada di lab.db)."
}

# ---- finalize ----------------------------------------------------------------------------------
do_finalize() {
  guard
  [ "$(state)" = cutover ] || fail "status migrasi '$(state)': finalize hanya beberapa hari setelah cutover"
  if [ $DRY = 0 ]; then
    [ "$(code_of "$API/api/v1/health")" = 200 ] && [ "$(webhook_code)" = 401 ] || die "instance bmtm tidak sehat; jangan finalize"
    [ -z "$(PM2_HOME=$OLD_PM2 pm2 jlist 2>/dev/null | "$PY" -c 'import json,sys
print(" ".join(p["name"] for p in json.load(sys.stdin) if p["name"].startswith("bmtm-") and p["pm2_env"]["status"] == "online"))')" ] \
      || die "masih ada app bmtm online di PM2 root"
  fi
  local items="" d archive
  for d in $CODE_DIRS deploy fe-build backups; do if [ -e "$OLD/$d" ] && [ ! -L "$OLD/$d" ]; then items="$items $d"; fi; done
  for d in "$OLD"/bmtm_webhook_evidence*.log; do if [ -f "$d" ]; then items="$items ${d##*/}"; fi; done
  archive=$STASH/root-bmtm-$(date -u +%Y%m%d).tar.gz
  log "Rencana finalize: app bmtm dihapus dari PM2 root; arsip$items -> $archive (tanpa venv/node_modules/.next);"
  log "folder lama dihapus setelah arsip lolos cek; penunjuk di $OLD/BMTM-SUDAH-PINDAH.txt;"
  log "PM2 root (pm2-logrotate + unit pm2-root) dimatikan kalau tidak memegang app lain"
  confirm FINALIZE
  log "F1. [ROOT] app bmtm keluar dari PM2 root"
  pm2_root delete bmtm-api bmtm-lab-worker bmtm-web
  pm2_root save
  log "F2. [ROOT] arsip folder lama"
  if [ -n "$items" ]; then
    # shellcheck disable=SC2086
    run tar -C "$OLD" -czf "$archive" --exclude=.venv --exclude=venv --exclude=node_modules --exclude=.next $items
    run sh -c "tar -tzf '$archive' >/dev/null"
    run chmod 600 "$archive"
    for d in $items; do in_old "$OLD/$d"; run rm -rf "${OLD:?}/$d"; done
  fi
  log "F3. [ROOT] log PM2 lama dan alat root lama disimpan"
  run install -d -m 700 "$STASH/pm2-logs-root" "$STASH/usr-local-bin"
  for d in "$OLD_PM2"/logs/bmtm-*; do if [ -f "$d" ]; then run mv -f "$d" "$STASH/pm2-logs-root/"; fi; done
  for d in /usr/local/bin/bmtm-*; do if [ -f "$d" ]; then run mv -f "$d" "$STASH/usr-local-bin/${d##*/}.old"; fi; done
  if [ $DRY = 1 ]; then echo "  [dry-run] tulis penunjuk $OLD/BMTM-SUDAH-PINDAH.txt"
  else
    printf '%s\n' "BMTM sekarang jalan sebagai user $BMTM_USER di $BMTM_HOME (cutover: $(awk '{print $2}' "$STATE_FILE"))." \
      "Folder lama diarsipkan di $archive (finalize $(ts))." "Panduan: crypto-screener/docs/ops/migrasi-user-bmtm.md" \
      > "$OLD/BMTM-SUDAH-PINDAH.txt"
  fi
  log "F4. [ROOT] PM2 root dimatikan kalau isinya tinggal pm2-logrotate (unit pm2-root dinonaktifkan)"
  local others=""
  [ $DRY = 1 ] || others=$(PM2_HOME=$OLD_PM2 pm2 jlist 2>/dev/null | "$PY" -c 'import json,sys
print(" ".join(p["name"] for p in json.load(sys.stdin) if p["name"] not in ("pm2-logrotate", "bmtm-api", "bmtm-lab-worker", "bmtm-web")))' || echo "?")
  if [ -n "$others" ]; then
    warn "PM2 root masih memegang: $others. PM2 root TIDAK dimatikan; cek dulu siapa pemiliknya."
  else
    pm2_root uninstall pm2-logrotate || warn "pm2-logrotate root gagal di-uninstall"
    pm2_root save
    if [ -e /etc/systemd/system/pm2-root.service ]; then
      run systemctl disable pm2-root
    fi
    pm2_root kill || warn "daemon PM2 root gagal dihentikan"
  fi
  set_state finalized
  log "finalize selesai. Root PM2 tidak lagi memegang app BMTM, pm2-logrotate root dilepas, unit pm2-root nonaktif."
}

# ---- status ------------------------------------------------------------------------------------
do_status() {
  echo "status migrasi : $(state)"
  echo "user $BMTM_USER     : $(getent passwd "$BMTM_USER" >/dev/null 2>&1 && echo "ada (home $(getent passwd "$BMTM_USER" | cut -d: -f6))" || echo "belum ada")"
  echo "cron root      : $(ls /etc/cron.d/bmtm-* 2>/dev/null | tr '\n' ' ')"
  echo "health         : API $(code_of "$API/api/v1/health"), web $(code_of "$WEB/login"), webhook salah $(webhook_code)"
  if [ $IS_ROOT = 1 ]; then
    echo "crontab $BMTM_USER  : $(crontab -u "$BMTM_USER" -l 2>/dev/null | grep -c bmtm || true) baris bmtm"
    echo "PM2 root       : $(PM2_HOME=$OLD_PM2 pm2 jlist 2>/dev/null | "$PY" -c 'import json,sys
print(" ".join(p["name"]+"="+p["pm2_env"]["status"] for p in json.load(sys.stdin) if p["name"].startswith("bmtm-")))' 2>/dev/null || echo '?')"
    echo "PM2 $BMTM_USER      : $(q_bmtm pm2 jlist 2>/dev/null | "$PY" -c 'import json,sys
print(" ".join(p["name"]+"="+p["pm2_env"]["status"] for p in json.load(sys.stdin) if p["name"].startswith("bmtm-")))' 2>/dev/null || echo '?')"
  fi
}

case $CMD in
  prepare) do_prepare ;;
  cutover) do_cutover ;;
  rollback) do_rollback ;;
  finalize) do_finalize ;;
  status) do_status ;;
  *) usage ;;
esac
