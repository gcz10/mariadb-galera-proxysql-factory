# Runbook: major upgrade MariaDB/Galera (wykonane: 11.4.12 → 11.8.9 orionv10-r10 2026-08-29; 11.4.13 → 11.8.9 → 12.3.3 orionv16-r10 2026-09-10 i cassiopeiav18-r9, Rocky 9, 2026-10-20)

Procedura wypracowana i wykonana na żywych klastrach. Plan liczy
`make cluster-upgrade-plan` (read-only, ISC-53), a pojedynczy węzeł upgraduje
`make cluster-upgrade-node` z bramami zdrowia. Ten dokument opisuje kolejność
i kroki składowe.

**Ścieżka idzie po jednym LTS na raz.** Rolling upgrade Galery nie wspiera
pomijania wersji („You must upgrade one major/LTS version at a time" —
mariadb.com/docs, General Upgrade Information), więc 11.4 → 12.3 to dwa etapy:
11.4 → 11.8, potem 11.8 → 12.3. Kolejność LTS i seria bazowa (ADR-005) żyją w
`playbooks/vars/mariadb_upgrade_paths.yml`. Każdy etap to osobny rolling po
wszystkich węzłach z osobnym lockfile'em; następny etap zaczyna się dopiero,
gdy cały klaster jest na serii poprzedniego.

## 0. Decyzja i ostrzeżenia (przeczytaj przed startem)

- **Rollback NIE istnieje jako downgrade pakietów** (ISC-56): datadir po
  `mariadb-upgrade` jest forward-incompatible. Jedyny rollback = odtworzenie
  datadiru z backupu mariadb-backup. Dlatego backup przed jest kontraktem, nie
  sugestią.
- **Cel końcowy z krótszym EOL niż obecna seria wymaga świadomej decyzji**:
  strażnik „regresji wsparcia" w `f12_upgrade_plan.yml` odmówi (np. cel 11.8,
  EOL 2028-06-04 < 11.4, EOL 2029-05-29). Obejście: `-e f12_allow_eol_regression=true`
  **+ uzasadnienie w ADR**. Przystanek na ścieżce (11.8 w drodze do 12.3) tego
  nie wymaga — strażnik porównuje EOL celu końcowego.
- **Mieszanie wersji**: między klastrami — wspierane (per-cluster `lock_file`);
  w obrębie jednego klastra — tylko przejściowo podczas tego rolling upgrade.
  Wszystkie węzły klastra kończą na jednej wersji.
- **Brak DDL** w klastrze przez cały rolling. Rolling = klastr chwilami ma węzły
  w dwóch wersjach — to normalne i wspierane przy zgodnym wsrep API.
- **Writer restartuje się ostatni** — ProxySQL `mysql_galera_hostgroups`
  automatycznie promuje backup-writera przy drainless failover.

## 1. Weryfikacja wykonalności celu (zanim cokolwiek zmienisz)

```bash
# Najnowsza łatka serii docelowej:
curl -s "https://downloads.mariadb.org/rest-api/mariadb/11.8" | jq -r '.releases | keys[]' | sort -V | tail -3

# Czy repo serii istnieje dla EL10 i co dnf faktycznie rozwiąże (na jednym z węzłów):
ansible <db1> -i clusters/<klaster>/inventory.yml -b -m shell -a "printf '[probe]\nbaseurl=https://dlm.mariadb.com/repo/mariadb-server/11.8/yum/rhel/10/x86_64\ngpgcheck=0\n' > /etc/yum.repos.d/probe.repo && dnf -q --disablerepo='*' --enablerepo='probe' --showduplicates list available 'MariaDB-server' 'MariaDB-client' 'MariaDB-backup' 'galera-4'; rm -f /etc/yum.repos.d/probe.repo"
```

**Warunek twardy:** `galera-4` w repo docelowym = to samo wydanie co w klastrze
(wsrep API 26). Inaczej rolling między wersjami nie zadziała — najpierw wyrównaj
galera, potem mariadb.

## 2. Zmiany w repo (przed dotknięciem maszyn)

1. **Lockfile**: skopiuj platformowy (np. `versions-el10.lock.yml`) do
   `versions/<nazwa>-<seria>.lock.yml` i zmień **wyłącznie** blok `mariadb`
   (`version`, `series`, `eol`, `rpm_release`, `repo_setup_args`,
   `verified_baseurl`). Reszta pinów platformowych bez zmian.
2. **`clusters/<klaster>/cluster.yml`**: `versions.lock_file` → nowy lockfile;
   `mariadb_tuning.gcache_size` → **`2G`** (warunek #2 planu: okno IST zamiast
   SST; mimo 512M IST zwykle działa — 2G to zalecenie dokumentacji).
3. **ADR/record**: `docs/records/<data>-mariadb-<seria>-upgrade-<klaster>.md` —
   powód, świadome regresje, procedura, rollback.
4. Walidatory: `validate-cluster-schema.py` + `validate-lockfile.py`
   (ściślej: `python3 tests/validation/validate-cluster-schema.py clusters/<klaster>/cluster.yml clusters/schema/cluster.schema.json`).
5. Plan: `make cluster-upgrade-plan CLUSTER=<klaster> [ANSIBLE_OPTS="-e f12_target=<seria>"]`
   (domyślny cel: seria bazowa) → `docs/plans/major-upgrade-plan.md` z listą
   etapów i lockfile'em każdego etapu. Recap musi pokazać `changed=0` na
   węzłach (plan jest read-only — ISC-53). Kroki 1–2 powtarzasz przed każdym
   etapem.

## 3. Backup przed (kontrakt ISC-32)

Backup leci z pipeline'u na węźle (sekrety są na nodach, nie w env sesji):

```bash
ansible <db1> -i clusters/<klaster>/inventory.yml -b -m shell -a "/opt/galera-backup/galera-backup backup <klaster> 2>&1 | tail -2"
```

Oczekiwane: `… completed successfully (galera-<klaster>-<ts>, N bytes)`. **Zapisz
ID backupu** — to jedyna ścieżka rollback.

## 4. Kolejność węzłów

Writer odczytaj z runtime ProxySQL (tożsamość z `/etc/proxysql/admin-check.cnf`
wdrożona przez warstwę wspólną — nie używaj sekretów z env):

```bash
ansible x10p1 -i platform/<platforma>/inventory.yml -b -m shell -a "mariadb --defaults-extra-file=/etc/proxysql/admin-check.cnf -h127.0.0.1 -P6032 -uadmin -N -B -e \"SELECT hostname FROM runtime_mysql_servers WHERE hostgroup_id=<writer_hg> AND status='ONLINE'\""
```

Kolejność: canary = pierwszy non-writer, potem pozostali non-writers, **writer
ostatni**.

## 5. Procedura per węzeł (powtórz dla każdego)

> **Automatyzacja per węzeł:** Całą poniższą sekwencję (5a drain w ProxySQL, 5b flush/stop/repo/dnf/start/IST/mup, 5c undrain i weryfikację zdrowia klastra)
> wykonuje dedykowane polecenie fabryki:
> ```bash
> make cluster-upgrade-node CLUSTER=<klaster> target_node=<węzeł> old_mariadb_version=<wersja_na_węźle>
> ```
> Poniższy opis przedstawia kroki składowe i służy do weryfikacji manualnej lub diagnostyki.
>
> Przed drainem playbook odczytuje RPM serwera na każdym węźle i odmawia, gdy:
> wersja węzła różni się od `old_mariadb_version`, cel z lockfile'a nie jest
> nowszy, krok nie jest w obrębie serii ani o jeden LTS, w klastrze jest seria
> inna niż stara i docelowa (niedokończony poprzedni etap), albo repo węzła nie
> wskazuje `/repo/mariadb-server/<old_mariadb_version>/`. ProxySQL zostaje
> wtedy nietknięty.
>
> Playbook wymaga rejestracji węzła na każdej instancji grupy `proxysql`,
> potwierdzenia `OFFLINE_SOFT` w runtime i wyniku `SUM(ConnUsed)=0`.
> Brak rejestracji, błąd SQL, niepoprawny wynik albo wyczerpanie prób blokują
> upgrade. Brama przy wejściu w play upgrade wymaga potwierdzeń ze wszystkich
> proxy, także gdy `--limit` pominął ich zadania. Po przerwaniu część proxy może
> pozostać odłączona od węzła — sprawdź stan obu instancji przed ponowieniem.
> Zmiana `gcache.size` zachowuje pozostałe opcje providera, w tym ścieżki TLS.

### Wznowienie przerwanego `cluster-upgrade-node`

Ponów **to samo polecenie**, z pierwotnym `old_mariadb_version`, węzłem,
lockfile'em i rozmiarem gcache. Nie podawaj wersji częściowo zainstalowanego
pakietu. Nie rozpoczynaj kolejnego węzła.

Przed zatrzymaniem serwera playbook zapisuje na węźle `/root/isa-upgrade.json`
i przygotowaną konfigurację `/root/server.cnf.preupgrade`. Tylko przy zgodnym
dzienniku i sumie kopii dopuszcza repo docelowe, brak serwera podczas wymiany
rodziny lub już zainstalowany docelowy RPM. Gdy serwer nie działa, wszystkie
pozostałe węzły muszą potwierdzić zdrowy Primary o rozmiarze N−1. Drain obu
proxy jest sprawdzany ponownie. Po przygotowaniu do startu playbook nie
powtarza wymiany pakietów; sprawdza konfigurację, wersję, stan klastra oraz
migrację tabel przed przywróceniem ruchu. Dziennik znika po udanym undrain
na wszystkich proxy i końcowej kontroli zdrowia.

Brak lub uszkodzenie dziennika przy częściowej wymianie, obcy węzeł albo
niezgodna kopia wymagają ręcznej diagnostyki. Nie odtwarzaj dziennika z samej
wersji RPM i nie usuwaj go, żeby ominąć blokadę. Kopia zawiera sekrety SST.

### 5a. Drain w ProxySQL

```bash
ansible x10p1 -i platform/<platforma>/inventory.yml -b -m shell -a "mariadb --defaults-extra-file=/etc/proxysql/admin-check.cnf -h127.0.0.1 -P6032 -uadmin -N -B -e \"UPDATE mysql_servers SET status='OFFLINE_SOFT' WHERE hostname='<ip_węzła>'; LOAD MYSQL SERVERS TO RUNTIME; SELECT hostgroup_id,hostname,status FROM runtime_mysql_servers WHERE hostname='<ip_węzła>'\""
```

Powyższe polecenie jest tylko krokiem zmiany statusu na **jednej** instancji,
nie dowodem zakończenia drain. Nie przechodź do 5b po samym `UPDATE`/`LOAD`:
wymagane są kontrole rejestracji, runtime i aktywnych połączeń na wszystkich
proxy. Preferuj `cluster-upgrade-node`, który wykonuje te kontrole i blokuje
stop przy niespełnionych warunkach.

### 5b. Upgrade na węźle (ręczna sekwencja diagnostyczna, bez dziennika wznowienia)

```bash
ansible <węzeł> -i clusters/<klaster>/inventory.yml -b -m shell -a "set -e; \
mysql -e 'SET GLOBAL innodb_fast_shutdown=0'; systemctl stop mariadb; \
sed -i 's#/repo/mariadb-server/<stara>/#/repo/mariadb-server/<nowa>/#' /etc/yum.repos.d/mariadb.repo; \
sed -i 's/gcache.size=512M/gcache.size=2G/' /etc/my.cnf.d/server.cnf; \
dnf -q makecache --disablerepo='*' --enablerepo='mariadb-main' >/dev/null; \
dnf -q install -y MariaDB-server-<wer>-1.el10 MariaDB-client-<wer>-1.el10 MariaDB-backup-<wer>-1.el10 galera-4-<wer_galery>-1.el10 >/dev/null; \
rpm -q MariaDB-server galera-4; \
systemctl start mariadb; \
s=''; for i in \$(seq 1 60); do s=\$(mysql -N -B -e \"SHOW GLOBAL STATUS LIKE 'wsrep_local_state'\" 2>/dev/null | awk '{print \$2}'); [ \"\$s\" = \"4\" ] && break; sleep 5; done; \
[ \"\$s\" = \"4\" ] || { echo \"IST/SST FAILED state=\$s\"; exit 1; }; echo 'wsrep: Synced'; \
mariadb-upgrade --skip-write-binlog >/tmp/mup.log 2>&1 || { echo UPGRADE-FAILED; tail -5 /tmp/mup.log; exit 1; }; tail -2 /tmp/mup.log; \
mysql -N -B -e \"SELECT @@version; SHOW GLOBAL STATUS LIKE 'wsrep_cluster_status'; SHOW GLOBAL STATUS LIKE 'wsrep_cluster_size'\""
```

Szczegóły, które miał znaczenie (doświadczone):

- `innodb_fast_shutdown=0` **przed** stop — czysty flush na wypadek rollbacku.
- `sed` repo: repo_setup pisze **wersjonowany katalog** (`/11.4.12/`), więc swap
  to jedna podmiana ścieżki — odporna na dryf aliasu serii.
- `mariadb-upgrade --skip-write-binlog` po starcie: lokalna aktualizacja tabel
  systemowych BEZ replikowania DDL do węzłów w starszej wersji. W 11.8 server
  robi auto-upgrade przy starcie — jawnie odpalony jest idempotentny i daje
  czytelny log (`/tmp/mup.log`).
- Powrót przez **IST** (sekundy). Jeśli `gcache` donora przepada → SST (też OK,
  wolniej). Pętla ma 5 min na powrót; po tym STOP — nie kontynuuj rollingu (ISC-55).
- Oczekiwany czas na węzeł: **~40 s** (lab, mały datadir).

### 5c. Undrain

```bash
ansible x10p1 -i platform/<platforma>/inventory.yml -b -m shell -a "mariadb --defaults-extra-file=/etc/proxysql/admin-check.cnf -h127.0.0.1 -P6032 -uadmin -N -B -e \"UPDATE mysql_servers SET status='ONLINE' WHERE hostname='<ip_węzła>'; LOAD MYSQL SERVERS TO RUNTIME\""
```

Monitor galera sam wyrówna placement (writer/backup) w kilka sekund — **nie
wymuszaj niczego ręcznie**. Weryfikacja po ustaniu ruchu (sleep 8):

```sql
SELECT hostgroup_id,hostname,status FROM runtime_mysql_servers WHERE hostgroup_id IN (<writer_hg>,<backup_hg>) ORDER BY hostgroup_id,hostname;
SELECT writer_hostgroup,active,max_writers FROM runtime_mysql_galera_hostgroups WHERE writer_hostgroup=<writer_hg>;
```

Uwaga na kolumny: `runtime_mysql_galera_hostgroups` ma `active`/`max_writers`,
NIE ma `active_writer` (writer = wiersz ONLINE w writer_hg przy
`max_writers=1`). **Wydzielaj kwerendy** — błąd w drugiej kwerendzie zawali
cały wywołanie ansible (rc≠0), mimo że pierwsza (UPDATE) zrobiła już swoje.

### 5d. Po ostatnim węźle etapu: węzeł restore

`make cluster-restore-drill CLUSTER=<klaster> CONFIRM=yes` — `f10_restore.yml`
wymienia `MariaDB-backup`/serwer na hoście restore na wersję z lockfile'a
(starszy `mariabackup` nie odtworzy nowszej kopii) i od razu dowodzi
odtworzenia. Metadane kopii niosą wersję z raportu `mariadb-backup`
(`mariadb_backup_info`), więc po etapie nie trzeba rekonfigurować runnera.

## 6. Weryfikacja po upgrade

```bash
# Wersja + wsrep na WSZYSTKICH węzłach:
ansible galera -i clusters/<klaster>/inventory.yml -b -m shell -a "mysql -N -B -e \"SELECT @@version; SHOW GLOBAL STATUS LIKE 'wsrep_local_state'\""

# Integralność tabel użytkownika (lista oddzielona PRZECINKAMI — nowa linia daje syntax error):
T=$(mysql -N -B -e "SELECT CONCAT(table_schema,'.',table_name) FROM information_schema.tables WHERE table_schema IN (<twoje_schematy>)" | tr '\n' ',' | sed 's/,$//'); mysql -e "CHECK TABLE $T"

# Backup po upgrade (dowód, że pipeline działa na nowej wersji):
make cluster-backup CLUSTER=<klaster>

# Restore drill (ISC-36 — backup odtwarzany na czysty węzeł restore):
make cluster-restore-drill CLUSTER=<klaster> CONFIRM=yes

# Converge musi dać changed=0 (upgrade nie zostawia dryfu):
make lab-post-build-gate CLUSTER=<klaster>

# Topologia ProxySQL po wyrównaniu — identyczna ze sprzed upgrade
# (writer ONLINE w writer_hg, pozostali w backup_hg; active=1, max_writers=1).
```

Sonda aplikacyjna (TLS + read-your-writes przez VIP) jest env-gated:
`make lab-app-verify CLUSTER=<klaster>` z powłoki operatora (`APP_DB_PASSWORD`).
Do czasu jej przejścia upgrade uznawaj za „technicznie zielony, aplikacyjnie
niepotwierdzony".

## 7. Rollback (gdy coś pójdzie nie tak)

1. **STOP rolling** przy pierwszej utracie zdrowia (ISC-55). Klastr z quorum na
   starej wersji + 1–2 węzły 11.8 wróci do pracy na 11.4 po przywróceniu
   pakietów **tylko jeśli `mariadb-upgrade` jeszcze nie ruszył datadiru** —
   dlatego `innodb_fast_shutdown=0` i natychmiastowa ocena.
2. Po `mariadb-upgrade` (zapisanym datadirze): **tylko restore z backupu**
   (ID z kroku 3) na czysty datadir — `make cluster-restore-drill` pokazuje
   procedurę; docelowo na węźle restore, przy pełnej awarii — bootstrap z
   `cluster-recover`.
3. Nigdy `dnf downgrade` MariaDB z niepustym datadir.

## 8. Czego NIE robić (zebrane pułapki)

- Nie mieszaj wersji w jednym klastrze na stałe (tylko przejściowo w rolling).
- Nie dotykaj statusów w ProxySQL ręcznie poza drain/undrain — monitor galera
  sam zarządza placement (max_writers=1).
- Nie odpalaj `cluster-patch` do major upgrade — to narzędzie patchowania w
  ramach skonfigurowanego repo (canary + bramy), bez swapu repo.
- Nie rób DDL podczas rolling; nie restartuj dwóch węzłów naraz.
- Nie kopiuj sekretów z node'ów do env/transkryptu — tożsamość
  `admin-check.cnf` i pipeline backupu są już na maszynach.

## 9. Checklist skrócony

```
[ ] repo serii docelowej istnieje (repodata albo dnf probe), galera-4 zgodna
[ ] plan wygenerowany (changed=0 na hostach) — lista etapów po jednym LTS
[ ] backup przed — ID zapisany
[ ] na każdy etap: cluster.yml → lockfile etapu, walidatory PASS
[ ] rolling: canary → non-writers → writer; brama Synced po każdym
[ ] po etapie: host restore podbity drillem
[ ] VERSION() = cel na 3/3; CHECK TABLE OK; topologia ProxySQL jak przed
[ ] proxysql.server_version = najstarszy najemca (make platform-proxysql)
[ ] backup po + restore drill PASS; idempotencja converge changed=0
[ ] lab-app-verify (APP_DB_PASSWORD) — zalecane
[ ] commit: cluster.yml + platform.yml + zapis w ISA.md
```
