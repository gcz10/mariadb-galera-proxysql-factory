# Runbook: backup i restore Galera

**Status:** aktualny (zweryfikowany wobec kodu 2026-09-14)  
**Powiązane ISC:** ISC-32, ISC-33, ISC-34, ISC-35, ISC-36, ISC-38, ISC-39

## Kontrakt

`galera-backup` wykonuje pełny fizyczny backup przez `mariadb-backup`, a potem
szyfruje archiwum strumieniowo przez `python3-cryptography` w formacie 3:
`GB3G | salt | nonce | ciphertext | tag`. Nagłówek jest AAD; odszyfrowany plik
jest publikowany atomowo dopiero po poprawnej weryfikacji tagu GCM. Pamięć
pozostaje ograniczona rozmiarem fragmentu, niezależnie od rozmiaru backupu.
Czytniki formatu 2 (`GB2G`, wcześniejszy GCM one-shot) i formatu 1 (`openssl
aes-256-cbc` + PBKDF2) pozostają dostępne dla istniejących kopii. Klucz bez
zmian: `GALERA_BACKUP_ENCRYPTION_KEY`. Kontrakt `Cipher`/GCM:
https://github.com/pyca/cryptography/blob/main/docs/hazmat/primitives/symmetric-encryption.rst

Runner publikuje checksumę i metadata, a następnie usuwa lokalny staging.
Obsługiwane backendy:

- `s3` — bucket S3/MinIO;
- `smb` — udział montowany tylko na czas operacji; sukces jest zapisywany dopiero po poprawnym unmount;
- `filesystem` — zasób wcześniej zamontowany przez operatora; runner nigdy go nie montuje ani nie odmontowuje.

Źródłem backupu jest **donor wybierany w runtime**, nie przypięty host. Cron stoi na każdym kandydacie („Elekcja donora" niżej), a runner rozstrzyga, kto wykona kopię w tym przebiegu: czyta z ProxySQL (`stats_mysql_connection_pool`) węzły `ONLINE` w hostgroupie backupu i zawęża je do `galera_nodes` klastra. `backup.scheduler.host` jest **preferencją** — wygrywa, gdy jest w tym zbiorze — a gdy został aktywnym writerem albo jest niezdrowy, backup przechodzi na pierwszego zdrowego kandydata (najniższy adres) zamiast padać trwale. Węzeł spoza zbioru kończy przebieg `rc=0`; to nie błąd, jego zadaniem było sprawdzenie, czy jest potrzebny.

Niezależnie od elekcji runner odmawia pracy, gdy wybrany węzeł jest aktywnym writerem (`assert_scheduler_is_not_writer`, ISC-39) — elekcja i ta bramka to dwie osobne warstwy. Przed rozpoczęciem sprawdza też `Primary`, `Synced`, `wsrep_ready=ON`, `wsrep_connected=ON` i oczekiwany rozmiar klastra.

Konsekwencja operacyjna: nie ma „tego jednego” węzła, na którym trzeba szukać kopii. Log, zdarzenia i metryki mogą pochodzić z dowolnego zdrowego nie-writera, a po failoverze donor zmienia się bez interwencji. Nie wybieraj ręcznie węzła o wysokim wpływie I/O — o tym, gdzie trafi kopie, decyduje stan klastra w momencie przebiegu.

Backup pełny jest zaimplementowany. `incremental_backup_schedule` musi mieć wartość `disabled`.

## Konfiguracja klastra

Każdy klaster ma dokładnie jeden blok backendu. Wspólne pola:

```yaml
backup:
  enabled: true
  destination: s3
  full_backup_schedule: "0 2 * * *"
  incremental_backup_schedule: "disabled"
  freshness_sla_hours: 26
  retention_days: 14
  encryption_enabled: true
  immutable_or_offsite_copy: false
  restore_test_schedule: "0 4 * * 0"
  scheduler:
    mode: cron
    host: gnode1
    timezone: UTC
  s3:
    endpoint: "192.0.2.40:9000"
    bucket: "cluster-a-backups"
    secure: true
```

`scheduler.mode: cron` instaluje `/etc/cron.d/galera-backup-<cluster>` na **każdym węźle Galery** — nie tylko na `scheduler.host`. Donora wybiera runner przy starcie, więc każdy kandydat musi mieć własny wpis cron; węzeł, który nie został wybrany, kończy przebieg `rc=0`. `manual` nie instaluje crona. Plik jest usuwany z hosta, który nie jest kandydatem (host restore albo rola inna niż `scheduler`).

`scheduler.host` pozostaje znaczące w dwóch miejscach: jako **preferencja** elekcji oraz jako **wyłączny właściciel poświadczenia retencji** („Rozdział poświadczeń" niżej). Zmiana tego pola nie przenosi więc cronu — cron i tak jest wszędzie — tylko preferencję donora i miejsce, gdzie leży klucz z prawem kasowania.

`freshness_sla_hours` jest niezależnym od retencji progiem alarmowym ostatniego udanego backupu; dla harmonogramu dziennego wartość `26` daje dwie godziny tolerancji.

`restore_test_schedule` ma skutek: przy `scheduler.mode: cron` rola instaluje `/etc/cron.d/galera-restore-<cluster>` na hoście grupy `restore`, a drill uruchamia się sam. Wartości `disabled` i puste wyłączają ten cron. Harmonogram podlega tej samej walidacji składni co `full_backup_schedule` — błędne wyrażenie jest odrzucane już przez `validate-backup-config.py`, bo cron ignoruje taką linię po cichu i drill nie uruchomiłby się nigdy.

Wyłączony harmonogram usuwa również wymóg świeżej metryki restore w sondzie
PMM i zarządzaną regułę `restore-drill-stale`; świeżość backupu pozostaje
obowiązkowa. Produkcja wymaga `restore_test_schedule: disabled`, a ręczny
`cluster-restore-drill` odmawia tego środowiska. Próby odtwarzania produkcyjnych
kopii wykonuje się na osobnym, izolowanym środowisku nieprodukcyjnym.

`retention_days` musi być dodatnią liczbą całkowitą (np. `14`) lub jej zapisem
cyfrowym bez znaku i zer wiodących (`"14"`). Schema, walidator deklaracji
i runner odrzucają `0`, wartości ujemne i wartości logiczne. Backend ponownie
sprawdza retencję przed przeglądaniem i usuwaniem kopii; obejście loadera
konfiguracji nie wyłącza tej ochrony.

Read-back pełnego payloadu S3 zapisuje plik tymczasowy obok artefaktu
w stagingu, nie w domyślnym katalogu tymczasowym procesu. Plik jest sprzątany
zarówno po weryfikacji, jak i po błędzie; staging musi pomieścić także tę kopię.

SMB zastępuje blok `s3`:

```yaml
  destination: smb
  smb:
    source: "//backup.example.net/galera"
    mount_point: "/mnt/galera-backup"
    options:
      - "vers=3.1.1"
      - "seal"
      - "nosuid"
      - "nodev"
      - "noexec"
```

`source` musi wskazywać dokładnie jeden udział `//server/share`. Opcje są małymi literami; wymagane są SMB 3.x, `seal`, `nosuid`, `nodev` i `noexec`. Runner sprawdza moduł CIFS dla aktualnie uruchomionego kernela. Gdy moduł istnieje tylko dla nowszego zainstalowanego kernela, operacja kończy się diagnostyką wymagającą zaplanowanego rebootu — nie rebootuje hosta.

Wcześniej zamontowany filesystem zastępuje blok backendu:

```yaml
  destination: filesystem
  filesystem:
    mount_point: "/mnt/galera-backup"
    expected_fstype: "nfs4"
```

Mount musi istnieć przed uruchomieniem. Runner sprawdza target, source i typ filesystemu przed publikacją, po publikacji i przy cleanupie. Zmiana lub utrata mountu blokuje sukces.

Walidacja:

```bash
make cluster-validate CLUSTER=<name>
python3 tests/validation/validate-backup-config.py clusters
```

Walidator odrzuca mieszane backendy, niekanoniczny UNC, relatywny mount point, słabe opcje SMB, nieznany scheduler i niezabezpieczony S3 w profilu `production`.

Profil produkcyjny dodatkowo odrzuca wyłączony/słabo szyfrowany backup i lokalny
`filesystem`. S3 wymaga TLS, SMB wymaga `seal`; endpoint nie może być nazwą ani
adresem węzła Galery. Preflight rozwiązuje DNS na każdym źródle przed mutacją,
więc alias wskazujący lokalny interfejs lub brak rozstrzygnięcia też blokuje build.
To sprawdza odrębność hosta, nie niezależność fizycznej infrastruktury.

`tests/lab/probe-backup.py` mierzy owner marker, najnowszy kompletny zestaw,
checksumę, szyfrowany format, tożsamość klastra i `created_unixtime` względem
`freshness_sla_hours`. Nie zastępuje próby restore. S3 strumieniuje payload bez
zapisu na kontrolerze; produkcja używa tylko jawnych `GALERA_BACKUP_S3_*`
ze środowiska, bez `.env` i konta root MinIO. Gdy kontroler nie ma trasy TCP do
zadeklarowanego endpointu S3 (w labie ingress 9000 dopuszcza tylko
`database_cluster_cidrs`), laboratorium czyta ten sam endpoint tunelem SSH przez
`backup.scheduler.host` — host, który sam publikuje kopie — a podsumowanie
wypisuje drogę (`read through an SSH tunnel via <host>`). Klucze zostają na
kontrolerze; nieudany tunel to UNDETERMINED, nie PASS, a brak
`backup.scheduler.host` w inwentarzu nie wstrzymuje pomiaru — sonda próbuje
wtedy wprost i oddaje błąd backendu. Produkcja nie tuneluje,
bo przy `secure=true` zmieniłoby to nazwę weryfikowaną w certyfikacie. SMB czyta przez już poprawnie
zamontowany zasób albo `smbclient` z szyfrowaniem; rola instaluje klienta
z `lock.backup_tools.smb_client_package`. Sonda niczego nie montuje ani zapisuje.
Brak poświadczeń, niedostępny backend lub nieodczytany stan to UNDETERMINED,
nie PASS. Odczyt całego payloadu obciąża sieć i storage.
Pakiety klienta opisuje [Rocky Linux, Samba — klient zewnętrznego udziału](https://docs.rockylinux.org/10/labs/networking/lab8-samba/#exercise-6).

### Próba integracyjna S3 po TLS

Użyj odrębnego testowego endpointu, np. tymczasowego MinIO na loopbackie.
Przygotuj dwa jednorazowe buckety z `galera-backup-owner.json` wskazującym
`s3-probe`. Bucket zapisu ma zawierać tylko marker. Klucz konta testowego
powinien mieć politykę donora wyłącznie w tym buckecie i nie mieć dostępu do
drugiego. Podaj go w `GALERA_BACKUP_S3_ACCESS_KEY` i `GALERA_BACKUP_S3_SECRET_KEY`.
Przygotuj dwa pliki PEM: CA zaufane dla nazwy endpointu oraz osobne CA,
które nie ufa certyfikatowi tego serwera.

W środowisku Python z zależnościami z `requirements-dev.txt` uruchom:

```bash
python3 tests/live/probe-s3-backup-tls.py \
  --endpoint s3-test.example.net:9000 --cluster s3-probe \
  --bucket s3-probe-writable --denied-bucket s3-probe-denied \
  --ca test-ca.pem --untrusted-ca unrelated-ca.pem
```

`PASS` oznacza odmowę TLS dla niezaufanego CA, odmowę dostępu do drugiego
bucketa oraz publikację, pobranie i odszyfrowanie syntetycznego archiwum ze
zgodnymi SHA-256. Test zostawia zaszyfrowany artefakt: usuń zasoby testowe
kontem administratora storage, nie przyznawaj kontu donora prawa kasowania.
To nie jest próba `mariabackup` ani odtworzenia bazy.

### Pełna próba lokalna: TLS, replikacja i fizyczne odtworzenie

Z katalogu repozytorium, w środowisku Python z `requirements-dev.txt`, uruchom:

```bash
python3 tests/live/probe-physical-restore-s3-tls.py \
  --lockfile versions/versions-el10-123.lock.yml
```

Podaj lockfile używany przez testowane wdrożenie. Sonda bierze z niego wersję
MariaDB oraz SDK i obrazy MinIO. Wymaga lokalnego Dockera z linuksowymi
kontenerami (opcjonalnie `--docker-context <nazwa>`); budowa obrazu może pobrać
obrazy i pakiety. Próba nie czyta inwentarza ani sekretów labu. Tworzy osobną
sieć wewnętrzną bez publikacji portów, własne CA, konta testowe i cztery
buckety na jednej instancji MinIO. Nie trzeba przygotowywać środowiska
z poprzedniej sekcji. Po zakończeniu usuwa zasoby próby; cache obrazów może zostać.

O sukcesie całej próby świadczy dopiero `PASS physical restore over S3/TLS`
i kod wyjścia 0. Sonda kolejno:

1. Sprawdza odrzucenie niezaufanego CA, brak dostępu do bucketa kontrolnego
   oraz integralność syntetycznego archiwum po odszyfrowaniu.
2. Tworzy fizyczną kopię przez `mariadb-backup`, szyfruje ją i publikuje po TLS.
3. Kopiuje ją do drugiego bucketa bez klucza odszyfrowania, z kontem tylko do
   odczytu po stronie źródła. Wymaga `copied`, a po ponowieniu dla tej samej
   generacji `already_verified`.
4. Uruchamia `galera-backup restore` **z repliki** do pustego katalogu danych.
   Porównuje definicje tabel, wszystkie wiersze i sprawdza znacznik próby w S3.
5. Zmienia jeden bajt zaszyfrowanego obiektu w replice bez zmiany rozmiaru,
   metadanych ani pliku sumy. Wymaga `E_INTEGRITY` z powodu niezgodnego SHA-256,
   pustego katalogu danych i niezmienionego znacznika w S3.

To nie jest test niezależności dwóch magazynów, wdrożenia na Rocky Linux,
elekcji donora Galery ani dostępności docelowego magazynu operatora.

## Sekrety

Sekrety przekazuj przez środowisko kontrolera albo ignorowany plik `.env`, nigdy przez repozytorium lub dodatkowe argumenty procesu:

```bash
export GALERA_BACKUP_ENCRYPTION_KEY='<długi-losowy-klucz>'

# Zewnętrzny S3:
export GALERA_BACKUP_S3_ACCESS_KEY='<scoped-access-key>'
export GALERA_BACKUP_S3_SECRET_KEY='<scoped-secret-key>'

# SMB:
export GALERA_BACKUP_SMB_USERNAME='<konto-usługi>'
export GALERA_BACKUP_SMB_PASSWORD='<hasło>'
export GALERA_BACKUP_SMB_DOMAIN='<domena-opcjonalna>'
```

Rola zapisuje wyłącznie wymagane wartości w:

```text
/opt/galera-backup/clusters/<cluster>/secrets.env
```

Plik ma właściciela `root:root` i tryb `0600`. Para scoped credentials z prawem **zapisu** trafia na każdy węzeł Galery (donora wybiera runner przy starcie) oraz na host restore. Osobna para z prawem **kasowania** trafia wyłącznie na `backup.scheduler.host` — patrz „Rozdział poświadczeń" niżej. Hasło SMB jest przekazywane do `mount.cifs` przez tymczasowy plik credentials `0600`, nigdy jako `password=...` w argv. Plik jest usuwany także po błędzie mountu lub unmountu.

Dla zewnętrznego S3 administrator storage musi przed przekazaniem scoped credentials utworzyć w buckecie `galera-backup-owner.json` o treści `{"format_version":1,"cluster_name":"<cluster>"}`. Konto runnera dostaje tylko `GetObject` do markera oraz operacje na prefiksie `galera-<cluster>-*`; nie może zmienić ani usunąć markera.

### Rozdział poświadczeń: zapis kontra kasowanie

Runner stoi na wszystkich węzłach Galery, więc poświadczenie zapisu leży na każdym z nich. Gdyby miało `s3:DeleteObject`, kompromitacja dowolnego węzła bazy kasowałaby historię kopii off-cluster. Dlatego są dwa konta:

| Konto | Gdzie leży | Uprawnienia |
|---|---|---|
| `galera-backup-<cluster>` | każdy węzeł Galery + host restore | `GetObject`, `PutObject`, `AbortMultipartUpload`, `ListMultipartUploadParts` na `galera-<cluster>-*`; **bez `Delete*`** |
| `galera-backup-prune-<cluster>` (skracane do 32 znaków — patrz niżej) | tylko `backup.scheduler.host` | `ListBucket`, `GetObject`, `DeleteObject` na `galera-<cluster>-*`; **bez `PutObject`** |

Nazwy kont retencyjnych dłuższe niż 32 znaki (limit akceptowany przez MinIO)
są skracane deterministycznie: pierwsze 19 znaków pełnej nazwy (dla tego
prefiksu: `galera-backup-prune`, bez końcowego łącznika), potem `-` i
12-znakowy skrót sha256 pełnej nazwy. Dokładną nazwę dla swojego klastra
obliczy filtr `minio_service_account_name`
(`roles/galera_backup/filter_plugins/minio_access_keys.py`); ta sama funkcja
nadaje ją przy provision i odnajduje przy derejestracji.

Retencja (`run_retention`) biegnie na **koordynatorze**, którym jest węzeł trzymający poświadczenie kasowania — czyli `backup.scheduler.host`, niezależnie od tego, który węzeł wykonał kopię. Węzeł bez tego poświadczenia kończy bez zdarzenia retencji: to normalny stan, nie awaria. Zdarzenie `retention.success` w `events.jsonl` na koordynatorze niesie liczbę usuniętych kopii.

Rozdział ról jest więc taki: **donor** (dynamiczny) robi kopię, **koordynator** (`scheduler.host`) kasuje wygasłe. Gdy ten drugi jest niedostępny, kopie nadal powstają, a retencja czeka — patrz „Skutek operacyjny" niżej.

**Skutek operacyjny:** gdy koordynator jest długo niedostępny, kopie nadal powstają (inny węzeł zostaje donorem), ale wygasłe przestają być kasowane do jego powrotu. Bucket rośnie; świeżość kopii pozostaje nienaruszona.

**Ryzyko rezydualne:** w buckecie bez Object Lock klucz zapisu może nadpisać obiekt pod własnym prefiksem. Zarządzane MinIO zamyka to blokadą (niżej); dla bucketów z `backup.s3.object_lock: false` i zewnętrznego S3 bez blokady ryzyko zostaje.

### Elekcja donora

Kandydatami są węzły `ONLINE` w hostgroupie backupu ProxySQL
(`galera_backup_hg`, domyślnie writer+10) zawężone do `galera_nodes` klastra.
Hostgroup backupu trzyma zdrowe węzły `read_only=0` ponad `max_writers`, czyli
zdrowe nie-writery; niezdrowe trafiają do `offline_hostgroup`. Dzięki temu
runner nie musi liczyć zdrowia klastra ani mieć uprawnień `SUPER` — wystarcza
konto read-only (`GALERA_BACKUP_PROXYSQL_STATS_*`).

Kolejność: preferencja `scheduler_system_address` z `cluster.yml`, a gdy jej tam
nie ma — najniższy adres wśród kandydatów. Brak kandydatów to `E_PROXYSQL`, nie
cichy no-op.

**Cron stoi na każdym kandydacie i jest identyczny** — nie ma „węzła backupu”.
Ręczny `make cluster-backup` biegnie na wszystkich kandydatach; kopię wykonuje
ten, który wygra elekcję, a reszta kończy `rc=0` ze zdarzeniem
`skipped.not_elected` i kasuje własny plik metryki. Dlatego metryka
`galera_backup-<cluster>.prom` opisuje klaster, a nie węzeł, i ma dokładnie
jednego producenta w danym przebiegu.

Kto był donorem, sprawdzisz na koordynatorze (jest tam `jq` i wszystkie
zdarzenia tego klastra):

```bash
# Zdarzenia pominiętych węzłów wskazują wybranego donora.
sudo jq -c 'select(.event=="skipped.not_elected")' \
  /opt/galera-backup/clusters/<cluster>/events.jsonl | tail -5

# Donor ostatniego przebiegu: węzeł, na którym metryka mówi sukces.
grep -h 'galera_backup_last_run_success' \
  /var/lib/node_exporter/textfile_collector/galera_backup-<cluster>.prom
```

Oba pliki leżą lokalnie na koordynatorze — nie ma potrzeby chodzić po węzłach
`ssh` w pętli, bo donor i tak jest nazwany w zdarzeniach powyżej.

### Zarządzany MinIO

Jeżeli host z `backup.s3.endpoint` jest pierwszym hostem grupy `infra`, `cluster-backup-configure`:

1. używa `MINIO_ROOT_USER` i `MINIO_ROOT_PASSWORD` tylko w tymczasowym pliku `0600` na hoście infra;
2. tworzy bucket i marker właściciela przy użyciu root credentials; nowy bucket powstaje z Object Lock, chyba że `backup.s3.object_lock: false`;
3. po weryfikacji markera ustawia domyślną retencję GOVERNANCE na `retention_days` i jedną regułę ILM (niżej);
4. tworzy konto usługowe `galera-backup-<cluster>` (zapis, bez delete) oraz konto retencji `galera-backup-prune-<cluster>` (ewentualnie skrócone do 32 znaków, patrz wyżej) — obydwa z polityką ograniczoną do jednego bucketu i prefiksu klastra;
5. zapisuje parę zapisu na wszystkich węzłach Galery i hoście restore, a parę retencji wyłącznie na `backup.scheduler.host`;
6. usuwa tymczasowe dane root.

Ponowne configure zachowuje działającą parę kluczy i zbiega politykę — nie rotuje klucza przy każdym uruchomieniu.

Rotacja zarządzanego MinIO:

1. w oknie serwisowym usuń konto usługowe `galera-backup-<cluster>` (i/lub konto retencji — pełna lub skrócona nazwa `galera-backup-prune-…`) w konsoli administracyjnej MinIO;
2. załaduj root credentials poza repozytorium;
3. uruchom `make cluster-backup-configure CLUSTER=<name>`;
4. uruchom ręczny backup i potwierdzany restore.

Usunięty klucz przestaje działać natychmiast. Configure tworzy nową parę i rozprowadza ją na oba hosty. Dla zewnętrznego S3 albo SMB ustaw nowe scoped credentials w środowisku i wykonaj te same kroki 3–4.

### Ochrona kopii przed nadpisaniem (Object Lock)

`backup.s3.object_lock` (domyślnie `true`) dotyczy zarządzanego MinIO. Każda wersja obiektu w buckecie jest objęta blokadą GOVERNANCE przez `retention_days` od zapisu:

- nadpisanie kopii kluczem zapisu tworzy nową wersję, a poprzednia zostaje odczytywalna jako niebieżąca;
- skasowanie którejkolwiek wersji przed końcem blokady serwer odrzuca (`WORM protected`) każdemu poza rootem MinIO z `--bypass`;
- `prune` po `retention_days` tworzy delete markery dla wygasłych generacji zakwalifikowanych do usunięcia (z zachowaniem co najmniej jednej zweryfikowanej kopii). Z listy znikają natychmiast, ale miejsce zwalnia dopiero ILM: wersje niebieżące po 1 dniu od utraty statusu bieżącej, ale nie wcześniej niż koniec blokady, oraz delete markery bez wersji.

Blokada chroni historię, nie wybór kopii do odtworzenia. Klucz zapisu może opublikować nowszą spójną kopię, a `fetch_latest` wybiera bieżące wersje.

Blokady nie da się włączyć na istniejącym buckecie. Configure zatrzymuje się na buckecie bez blokady, jeśli `object_lock` nie jest jawnie `false`. Migracja istniejącego klastra:

1. ustaw w `cluster.yml` nowy `backup.s3.bucket` i usuń `object_lock: false`;
2. uruchom `make cluster-backup-configure CLUSTER=<name>`, `make cluster-backup CLUSTER=<name>` i `make cluster-restore-drill CLUSTER=<name> CONFIRM=yes` — od tej chwili kopie i drill korzystają tylko z nowego bucketa;
3. stary bucket zostaw do czasu, aż jego najmłodsza kopia przekroczy `retention_days`, a potem usuń go ręcznie rootem MinIO. Configure nigdy nie kasuje bucketów.

Zewnętrzne S3: fabryka nie konfiguruje blokady. Włącza ją operator magazynu przy tworzeniu bucketa.

## Operacje

```bash
# Zainstaluj/zbiegnij runner, sekrety i cron.
make cluster-backup-configure CLUSTER=<name>

# Wykonaj backup teraz, niezależnie od scheduler.mode.
make cluster-backup CLUSTER=<name>

# Odtwórz najnowszy kompletny backup na izolowanym hoście grupy restore.
make cluster-restore-drill CLUSTER=<name> CONFIRM=yes
```

Jeśli najnowsza generacja jest nieczytelna lub odtwarzasz wcześniejszy stan,
podaj dokładną nazwę zachowanej kopii:

```bash
make cluster-restore-drill CLUSTER=<name> CONFIRM=yes \
  ANSIBLE_OPTS='-e restore_backup_name=galera-<name>-YYYYmmdd-HHMMSS'
```

Runner przyjmuje ten sam identyfikator przez `restore <name> --confirm --backup-name <generation>`.
Wskazana generacja podlega tej samej weryfikacji integralności; brak lub błąd
kończy operację bez wyboru innej kopii. Wynik trafia do `events.jsonl`, ale nie
odświeża dowodu odtwarzalności **najnowszej** kopii dla planowego drillu.

Restore jest odrzucany bez `CONFIRM=yes`, na schedulerze lub na hoście należącym do grup `galera`/`proxysql`. Odtwarzany MariaDB działa standalone bez wsrep; runner wykonuje checksum, `mariadb-check --all-databases`, bezpieczną ekstrakcję tar i co najmniej jedno zapytanie do każdej tabeli użytkownika. Puste tabele są prawidłowe; brak baz lub tabel użytkownika nie jest.

Wymóg "co najmniej jedna baza użytkownika" jest celowy — backup pustego serwera nie dowodzi odtwarzalności danych. Na klastrze z ruchem dane po prostu są. Świeżo postawiony klaster laboratoryjny jest jednak pusty i drill kończy się `E_INTEGRITY: Restored database contains zero user databases`, dopóki nie zapisano czegokolwiek. Do tego służy `make lab-seed-smoke CLUSTER=<name>` (`playbooks/lab_seed_smoke.yml`): zakłada `isa_test.restore_probe` z jednym wierszem, jest idempotentny (drugi przebieg raportuje `changed=0`) i odmawia pracy poza `cluster.profile: laboratory`. Nie jest wpięty w `f10_backup` ani `f10_restore` — automatyka wdrożeniowa nie zakłada schematów na klastrze z danymi.

### Ręczna replika S3 → S3

Przygotuj niezależny bucket S3 po HTTPS z markerem właściciela tego samego
klastra. Konto źródłowe ma tylko listować i czytać obiekty; docelowe ma
listować, czytać i publikować obiekty w buckecie repliki. Podaj pary kluczy
przez środowisko: `GALERA_REPLICA_SOURCE_ACCESS_KEY` i
`GALERA_REPLICA_SOURCE_SECRET_KEY` oraz `GALERA_REPLICA_DESTINATION_ACCESS_KEY`
i `GALERA_REPLICA_DESTINATION_SECRET_KEY`. Klucz odszyfrowania nie jest potrzebny.

W środowisku Python z zależnościami z `requirements-dev.txt`:

```bash
python3 tools/replicate-s3-backup.py \
  --cluster example-cluster \
  --source-endpoint https://source-s3.example.net --source-bucket example-backups \
  --destination-endpoint https://offsite-s3.example.net --destination-bucket example-replica
```

Domyślnie wybierana jest najnowsza kompletna generacja; `--backup-name`
wskazuje konkretną. Oba adresy wymagają `https://` i poprawnego certyfikatu.
Nie umieszczaj w nich poświadczeń, ścieżek ani parametrów. Przy prywatnym CA
ustaw `SSL_CERT_FILE` na plik PEM z zaufanymi CA obu endpointów.
Zostaw miejsce w katalogu tymczasowym
na artefakt i jego odczyt zwrotny. Uruchamiaj tylko jednego publikującego do
tego bucketa naraz — sprawdzenie prefiksu i zapis nie są blokadą rozproszoną.

`copied` oznacza publikację zaszyfrowanych plików z kontrolą SHA-256 po
odczycie z celu. Metadane zachowują czas utworzenia kopii. `already_verified`
oznacza identyczne metadane, checksumę i zaszyfrowaną zawartość w celu bez
ponownego zapisu. Częściowa lub różna generacja w celu jest błędem i nie jest
nadpisywana. Jeśli sprzątanie po nieudanej publikacji jest niedozwolone,
operator musi sprawdzić niedokończony prefiks przed ponowieniem. Polecenie
nie włącza harmonogramu, retencji ani alarmu dla repliki.

## Artefakty i retencja

Kompletny artefakt `galera-<cluster>-YYYYmmdd-HHMMSS` zawiera:

```text
backup.tar.enc
backup.sha256
metadata.json
```

Backend filesystem publikuje przez katalog `.partial-*` i atomowy rename. S3 publikuje metadane jako ostatni obiekt, po zwrotnym odczycie i weryfikacji sumy payloadu.

Retencja usuwa przeterminowane generacje własnego klastra, ale przed usunięciem
kompletnej kopii musi potwierdzić, że pozostaje inna kompletna generacja zgodna
z metadanymi i sumą SHA-256. Jeśli wszystkie kopie są stare, zachowuje co
najmniej jedną zweryfikowaną kopię niezależnie od wieku. Nie dowodzi to
odtwarzalności bazy: do tego służy drill. Osierocone, wygasłe fragmenty nadal
są sprzątane. W S3 błąd metadanych lub usuwania jednej generacji nie blokuje
sprzątania niezależnych generacji; przebieg retencji zgłasza błąd.

Każdy backend ma marker `galera-backup-owner.json`. Obcy `cluster_name`, uszkodzony albo brakujący marker blokuje operację (`E_OWNER_CONFLICT`); runner nie przejmuje cudzego katalogu lub bucketu. Dla zarządzanego MinIO marker tworzy configure z root credentials, a scoped konto może go wyłącznie czytać.

`immutable_or_offsite_copy` opisuje własność infrastruktury, nie włącza jej automatycznie. Repozytoryjny MinIO na hoście `infra` jest poza węzłami Galery, ale nie jest przez to off-site. Object Lock chroni kopie przed kluczami klastra, nie przed rootem MinIO ani utratą hosta. Przetrwanie utraty całej lokalizacji wymaga replikacji lub drugiej kopii.

## Ścieżki operacyjne

| Element | Ścieżka |
|---|---|
| Runner | `/opt/galera-backup/galera-backup` |
| Konfiguracja | `/opt/galera-backup/clusters/<cluster>/config.json` |
| Sekrety | `/opt/galera-backup/clusters/<cluster>/secrets.env` |
| Stan | `/opt/galera-backup/clusters/<cluster>/state.json` |
| Zdarzenia JSONL | `/opt/galera-backup/clusters/<cluster>/events.jsonl` |
| Cron | `/etc/cron.d/galera-backup-<cluster>` |
| Lock | `/run/lock/galera-backup-<cluster>.lock` |
| Staging | `/var/tmp/galera-backup/<cluster>/` |
| Metryki node_exporter | `/var/lib/node_exporter/textfile_collector/galera_backup-<cluster>.prom` |
| Metryki retencji S3 (tylko koordynator) | `/var/lib/node_exporter/textfile_collector/galera_backup_retention-<cluster>.prom` |

## Diagnostyka

```bash
sudo systemctl status crond
sudo journalctl -t galera-backup-<cluster> --since today
sudo jq . /opt/galera-backup/clusters/<cluster>/state.json
sudo tail -n 20 /opt/galera-backup/clusters/<cluster>/events.jsonl
sudo cat /var/lib/node_exporter/textfile_collector/galera_backup-<cluster>.prom
sudo findmnt --mountpoint <mount-point>
```

Najczęstsze kody:

| Kod | Znaczenie / działanie |
|---|---|
| `E_LOCKED` | Inna operacja tego klastra trzyma lock; nie uruchamiaj drugiego backupu. |
| `E_GALERA` | Klaster lub `mariadb-backup` nie spełnia warunków; sprawdź wsrep i log. |
| `E_STORAGE_AUTH` | S3 odrzucił credentials; napraw scoped key i ponownie configure. |
| `E_STORAGE` | Backend/mount/publikacja/cleanup nie powiodły się; sprawdź mount, kernel i pojemność. |
| `E_OWNER_CONFLICT` | Bucket lub katalog należy do innego klastra; nie usuwaj markera w celu obejścia. |
| `E_INTEGRITY` | Checksum, metadata, tar lub restore nie spełnia kontraktu; artefaktu nie używaj. |
| `E_RESTORE_CONFIRM` | Restore nie ma potwierdzenia albo działa na niedozwolonym hoście. |

Po usunięciu przyczyny wykonaj ręczny backup, `lab-backup-verify` dla S3 oraz potwierdzany restore. Dwa alerty F15 obserwują osobno ostatnią porażkę (`galera_backup_last_run_success`) i wiek ostatniego sukcesu (`galera_backup_last_success_unixtime`); brak metryk krytycznych alarmuje.

Alert **Galera S3 retention failed** sygnalizuje błąd, brak albo przeterminowanie
wyniku retencji koordynatora. Udaną publikację kopii raportujemy niezależnie.
Sprawdź `retention.*` w `events.jsonl` koordynatora: błąd wskazuje generację
lub operację, której nie udało się wykonać.
