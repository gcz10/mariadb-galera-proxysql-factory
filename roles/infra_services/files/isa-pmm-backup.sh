#!/bin/bash
# Cykliczna kopia danych PMM (volume isa-pmm-data) do zarzadzanego MinIO.
#
# Wdraza playbooks/platform_pmm_backup.yml; uruchamia isa-pmm-backup.timer.
# Konfiguracja: /etc/isa-pmm-backup/backup.env (nazwy, bez sekretow) oraz
# /etc/isa-pmm-backup/s3.env (0600, MC_HOST_backup z kluczem BEZ prawa kasowania;
# retencje robi regula ILM bucketa).
#
# SPOJNOSC: Percona zaleca zatrzymanie pmm-server na czas kopii volume
# (docs PMM 3, "Back up PMM Server Docker container"). Kopia z pracujacego
# serwera lapalaby w polowie zapisu PostgreSQL/ClickHouse/VictoriaMetrics.
# Koszt: ~1-2 min bez metryk i alertow na kazdy przebieg — decyzja operatora
# 2026-09-26 (raz w tygodniu).
#
# BEZPIECZENSTWO SERWISU: przed zatrzymaniem zapisujemy trwaly znacznik.
# Trap EXIT probuje wznowic PMM po bledzie lub SIGTERM, a jednostka recovery
# podejmuje zalegla probe przy starcie Dockera. Upload nastepuje po wznowieniu.
#
# WYNIK: metryki w katalogu textfile collectora pmm-agent na tym hoscie
# (isa_pmm_backup_*), z ktorych regula isa-shared-pmm-backup-stale liczy wiek.
set -Eeuo pipefail

CONFIG_DIR=/etc/isa-pmm-backup
CONF="$CONFIG_DIR/backup.env"
S3_ENV="$CONFIG_DIR/s3.env"
RESTART_PENDING="$CONFIG_DIR/restart-pending"
STAGING=/var/lib/isa-pmm-backup
TEXTFILE_DIR=/usr/local/percona/pmm/collectors/textfile-collector/low-resolution
METRICS="$TEXTFILE_DIR/isa_pmm_backup.prom"
ARCHIVE_CONTAINER=isa-pmm-backup-archive

pmm_status() {
  docker inspect pmm-server --format '{{.State.Status}}'
}

# Kontener archiwum zyje dalej, gdy systemd zabije ten skrypt po przekroczeniu
# czasu. Przerywamy go przed wznowieniem PMM, zeby nie czytal wolumenu pracujacego serwera.
cancel_archive() {
  docker rm -f "$ARCHIVE_CONTAINER" >/dev/null 2>&1 || true
}

recover_pmm() {
  [ -e "$RESTART_PENDING" ] || return 0
  local status
  status=$(pmm_status) || return 1
  if [ "$status" != running ]; then
    docker start pmm-server >/dev/null || return 1
    status=$(pmm_status) || return 1
    [ "$status" = running ] || { echo "isa-pmm-backup: pmm-server nie dziala po starcie" >&2; return 1; }
  fi
  rm -f "$RESTART_PENDING" && sync -f "$CONFIG_DIR"
}

exec 9>/run/lock/isa-pmm-backup.lock
case "${1:-}" in
  --recover)
    flock 9
    cancel_archive
    recover_pmm
    exit 0
    ;;
  '') flock -n 9 || { echo "isa-pmm-backup: inny przebieg trwa" >&2; exit 1; } ;;
  *) echo "isa-pmm-backup: nieznana opcja: $1" >&2; exit 2 ;;
esac

# shellcheck source=/dev/null
. "$CONF"
: "${PMM_BACKUP_BUCKET:?}" "${PMM_BACKUP_PLATFORM:?}" "${PMM_BACKUP_MC_IMAGE:?}"
PMM_DATA_VOLUME=${PMM_DATA_VOLUME:-isa-pmm-data}

started=$(date +%s)
stamp=$(date -u +%Y%m%dT%H%M%SZ)
name="pmm-${PMM_BACKUP_PLATFORM}-${stamp}.tar.gz"
archive="$STAGING/$name"
stopped_at=0
downtime=0

write_metrics() {
  # Plik tymczasowy w TYM SAMYM katalogu: dziedziczy etykiete SELinux katalogu,
  # a rename jest atomowy — node_exporter nigdy nie czyta polowy pliku.
  local tmp
  tmp=$(mktemp "$TEXTFILE_DIR/.isa_pmm_backup.XXXXXX")
  cat >"$tmp"
  chmod 0644 "$tmp"
  mv -f "$tmp" "$METRICS"
}

previous_success() {
  awk '/^isa_pmm_backup_last_success_unixtime /{print $2}' "$METRICS" 2>/dev/null || true
}

on_exit() {
  local rc=$?
  trap '' TERM INT
  if ! recover_pmm; then
    echo "isa-pmm-backup: nie udalo sie dokonczyc wznowienia PMM" >&2
    [ "$rc" -ne 0 ] || rc=1
  fi
  rm -f "$archive" "$archive.sha256"
  if [ "$rc" -ne 0 ]; then
    local last
    last=$(previous_success)
    write_metrics <<EOF || true
# HELP isa_pmm_backup_last_success_unixtime Czas ostatniej udanej kopii PMM w MinIO.
# TYPE isa_pmm_backup_last_success_unixtime gauge
isa_pmm_backup_last_success_unixtime ${last:-0}
# HELP isa_pmm_backup_last_run_success 1 gdy ostatni przebieg sie powiodl.
# TYPE isa_pmm_backup_last_run_success gauge
isa_pmm_backup_last_run_success 0
# HELP isa_pmm_backup_last_failure_unixtime Czas ostatniej nieudanej kopii PMM.
# TYPE isa_pmm_backup_last_failure_unixtime gauge
isa_pmm_backup_last_failure_unixtime $(date +%s)
EOF
    echo "isa-pmm-backup: porazka rc=$rc" >&2
  fi
  exit "$rc"
}
trap on_exit EXIT
# KillMode=mixed pozostawia klienta `docker stop` przy zyciu do jego powrotu,
# zanim bash wykona trap. Nie mozemy potwierdzic wznowienia w trakcie stopu.
trap 'exit 143' TERM
trap 'exit 130' INT

recover_pmm

pmm_image=$(docker inspect pmm-server --format '{{.Config.Image}}')
pmm_state=$(pmm_status)
case "$pmm_state" in
  running)
    # Pusty plik jest kompletny w chwili atomowego utworzenia (noclobber).
    # Synchronizujemy tez wpis katalogu, zanim Docker dostanie polecenie stop.
    (umask 077; set -C; : >"$RESTART_PENDING")
    sync -f "$CONFIG_DIR"
    stopped_at=$(date +%s)
    docker stop pmm-server >/dev/null
    ;;
  created|exited) ;; # PMM juz zatrzymany — nie zaciagamy zobowiazania do startu.
  *) echo "isa-pmm-backup: stan pmm-server $pmm_state nie pozwala na kopie" >&2; exit 1 ;;
esac

install -d -m 0700 "$STAGING"
# Zatrzymany PMM nie przechodzi bramki zdrowia, wiec jedynym dowodem uzytecznej
# kopii jest zawartosc wolumenu (te same katalogi sprawdza aktualizacja PMM).
docker run --rm --name "$ARCHIVE_CONTAINER" --user 0 --network none \
  -v "$PMM_DATA_VOLUME:/from:ro" -v "$STAGING:/to:z" \
  --entrypoint /bin/sh "$pmm_image" -ceu \
  "test -d /from/grafana && test -d /from/victoriametrics || { echo 'isa-pmm-backup: wolumen PMM bez grafana/victoriametrics' >&2; exit 1; }; tar -C /from -czf /to/$name . && cd /to && sha256sum $name > $name.sha256 && chmod 0600 /to/$name /to/$name.sha256"

if [ "$stopped_at" -ne 0 ]; then
  recover_pmm
  downtime=$(( $(date +%s) - stopped_at ))
  # Czekamy na healthy przed wysylka, zeby zglosic blad wznowienia PMM.
  for _ in $(seq 1 60); do
    [ "$(docker inspect pmm-server --format '{{.State.Health.Status}}')" = "healthy" ] && break
    sleep 5
  done
  [ "$(docker inspect pmm-server --format '{{.State.Health.Status}}')" = "healthy" ] \
    || { echo "isa-pmm-backup: pmm-server nie wrocil do healthy" >&2; exit 1; }
fi

size=$(stat -c %s "$archive")
mc() {
  docker run --rm --network container:minio --env-file "$S3_ENV" \
    -v "$STAGING:/staging:ro,z" "$PMM_BACKUP_MC_IMAGE" "$@"
}
mc cp --quiet "/staging/$name" "/staging/$name.sha256" "backup/$PMM_BACKUP_BUCKET/"
# `mc stat`/`mc ls` traktuja cel jako PREFIKS — zwracaja tez `$name.sha256`.
# Rozmiar bierzemy wylacznie z wiersza o DOKLADNIE tym kluczu.
remote_size=$(mc ls --json "backup/$PMM_BACKUP_BUCKET/$name" \
  | grep -F "\"key\":\"$name\"" | sed -n 's/.*"size":\([0-9]*\).*/\1/p')
[ "$remote_size" = "$size" ] \
  || { echo "isa-pmm-backup: rozmiar w MinIO ($remote_size) != lokalny ($size)" >&2; exit 1; }

finished=$(date +%s)
write_metrics <<EOF
# HELP isa_pmm_backup_last_success_unixtime Czas ostatniej udanej kopii PMM w MinIO.
# TYPE isa_pmm_backup_last_success_unixtime gauge
isa_pmm_backup_last_success_unixtime $finished
# HELP isa_pmm_backup_last_run_success 1 gdy ostatni przebieg sie powiodl.
# TYPE isa_pmm_backup_last_run_success gauge
isa_pmm_backup_last_run_success 1
# HELP isa_pmm_backup_size_bytes Rozmiar ostatniej kopii PMM (skompresowanej).
# TYPE isa_pmm_backup_size_bytes gauge
isa_pmm_backup_size_bytes $size
# HELP isa_pmm_backup_pmm_downtime_seconds Jak dlugo pmm-server byl zatrzymany.
# TYPE isa_pmm_backup_pmm_downtime_seconds gauge
isa_pmm_backup_pmm_downtime_seconds $downtime
# HELP isa_pmm_backup_duration_seconds Czas calego przebiegu.
# TYPE isa_pmm_backup_duration_seconds gauge
isa_pmm_backup_duration_seconds $(( finished - started ))
EOF
echo "isa-pmm-backup: OK $name size=$size downtime=${downtime}s total=$(( finished - started ))s"
