#!/bin/sh
# Penunjuk: ops/migrate-to-user.sh cutover menaruh file ini di /usr/local/bin/bmtm-deploy (root)
# supaya bmtm-deploy versi root tidak dipakai lagi (rollback mengembalikan yang asli).
echo "bmtm-deploy sudah pindah ke user bmtm: login sebagai bmtm (ssh bmtm@<server>), lalu jalankan bmtm-deploy." >&2
echo "Folder: /srv/bmtm. Panduan: crypto-screener/docs/ops/migrasi-user-bmtm.md" >&2
exit 1
