# Runbook: Total Outage — utrata quorum i pełna awaria klastra

**Status:** Aktualny (F4/F9/F13 complete)
**Powiązane ISC:** ISC-17, ISC-30, ISC-55

## Przeznaczenie

Klaster utracił quorum (większość węzłów niedostępna) lub cała baza jest niedostępna.

## Diagnoza

```bash
# Na każdym węźle sprawdź:
mariadb --socket=/var/lib/mysql/mysql.sock -N -B -e "SHOW STATUS LIKE 'wsrep_cluster_status'"
# non-Primary = utrata quorum
# wsrep_ready=OFF = zapisy zablokowane (ISC-17)
```

## Scenariusz A: Utrata większości (2/3 węzłów down / utrata quorum)

Gdy klaster traci większość (2 z 3 węzłów), ocalały węzeł przechodzi w stan `wsrep_cluster_status = non-Primary`
i blokuje operacje (`wsrep_ready = OFF`). To zamierzone zachowanie Galery (fail-closed fencing), chroniące
przed split-brain (ISC-17, ISC-30).

### Warunki bezpieczeństwa i rozróżnienie strażników

1. **Wymóg zewnętrznego sfencowania (fencing wykluczający aktywny Primary):**
   Samo odcięcie ocalałego węzła od replikacji nie odcina ruchu klientów ani ProxySQL od pozostałych maszyn.
   Gdyby odcięte 2 węzły nadal komunikowały się ze sobą, posiadałyby większość (2/3) i tworzyły działający
   Primary Component. Zanim podejmiesz próbę bootstrapu na ocalałym węźle, MUSISZ niezawodnie zatrzymać
   pozostałe hosty (np. wyłączenie VM w hypervisorze, fencing IPMI/PDU), aby wykluczyć istnienie aktywnego
   Primary Component przyjmującego zapisy.

2. **Weryfikacja najświeższego stanu (latest-state verification):**
   Ocalały węzeł NIE jest automatycznie węzłem o najświeższym stanie — pozostałe węzły mogły zatwierdzić
   nowsze transakcje tuż przed awarią lub ocalały węzeł mógł wypaść z synchronizacji wcześniej. Jeśli dyski
   pozostałych węzłów są dostępne, zweryfikuj pełne pozycje `UUID:seqno` (Scenariusz B, kroki 1–2).
   Porównuj `seqno` tylko w obrębie jednej, potwierdzonej historii.
   Jeśli nie można potwierdzić najświeższego stanu, zatrzymaj tę procedurę; odzyskiwanie z możliwą
   utratą transakcji wymaga osobnej, jawnej decyzji o akceptacji utraty danych.

3. **Rozróżnienie klasyfikacji sondy a potwierdzenia operatora:**
   - **Sonda wykrywa brak usługi (`galera_state_down_verified`):** Gdy hosty odpowiadają po SSH, a sonda
     `tasks/galera_state_probe.yml` zwraca `ERROR 2002` (błąd połączenia z lokalnym gniazdem MariaDB),
     węzły trafiają do `galera_state_down_verified`. Wówczas zbiór `galera_state_unreachable` jest pusty
     i strażnik `Audit#2` w `playbooks/bootstrap.yml` przechodzi bez flagi potwierdzenia.
   - **Węzły nieosiągalne po SSH (`galera_state_unreachable`):** Gdy hosty nie odpowiadają na SSH,
     strażnik `Audit#2` bezwzględnie wymaga jawnej flagi operatora: `-e bootstrap_confirm_all_down=true`.
     Flagę wolno przekazać WYŁĄCZNIE po uprzednim, wiarygodnym sfencowaniu maszyn wykluczającym aktywny Primary.
   - **Stan nieznany (`galera_state_unknown`):** Żadna flaga nie zdejmuje blokady przy niejednoznacznej
     odpowiedzi bazy (np. błąd uprawnień). Sytuację na takim węźle należy zbadać przed jakimkolwiek bootstrapem.

### Procedura

1. **Sfencuj wyłączone węzły i zatrzymaj bazę na węźle bootstrap:**
   - Potwierdź out-of-band (hypervisor/IPMI), że pozostałe węzły są definitywnie zatrzymane.
   - Jeśli MariaDB na ocalałym węźle nadal działa w non-Primary, zatrzymaj usługę przez systemd:
     ```bash
     ansible <node> -i clusters/<name>/inventory.yml -b -m systemd -a "name=mariadb state=stopped"
     ```

2. **Sprawdź `grastate.dat` i odblokuj bootstrap:**
   ```bash
   ansible <node> -i clusters/<name>/inventory.yml -b -m command -a "cat /var/lib/mysql/grastate.dat"
   ```
   Jeśli `safe_to_bootstrap: 0`, a węzeł został zweryfikowany jako posiadający najświeższy stan:
   ```bash
   ansible <node> -i clusters/<name>/inventory.yml -b -m shell \
     -a "sed -i 's/^safe_to_bootstrap: 0/safe_to_bootstrap: 1/' /var/lib/mysql/grastate.dat"
   ```

3. **Bootstrap ocalałego węzła:**
   ```bash
   # Wymagane SST_PASSWORD w środowisku (strażnik bootstrap.yml):
   export SST_PASSWORD="<haslo_sst>"

   # Bezpośrednie wywołanie playbooka (z flagą potwierdzenia wymaganą przy nieosiągalnych SSH węzłach):
   ansible-playbook playbooks/bootstrap.yml -i clusters/<name>/inventory.yml \
     -e @clusters/<name>/cluster.yml \
     -e bootstrap_node=<node> \
     -e confirm=yes \
     -e bootstrap_confirm_all_down=true

   # LUB równoważne wywołanie przez cel Makefile:
   make cluster-bootstrap CLUSTER=<name> CONFIRM=yes \
     ANSIBLE_OPTS="-e bootstrap_node=<node> -e bootstrap_confirm_all_down=true"
   ```

4. **Weryfikacja jednoelementowego Primary Component:**
   ```bash
   ansible <node> -i clusters/<name>/inventory.yml -b -m shell \
     -a "mariadb --socket=/var/lib/mysql/mysql.sock -N -B -e \"SHOW STATUS WHERE Variable_name IN ('wsrep_cluster_status','wsrep_cluster_size','wsrep_ready')\""
   # Oczekiwane: wsrep_cluster_status=Primary, wsrep_cluster_size=1, wsrep_ready=ON
   ```

5. **Dołącz pozostałe węzły po naprawie i zachowaj topologię:**
   - Po usunięciu awarii pozostałych węzłów przywróć je do klastra:
     ```bash
     make cluster-join CLUSTER=<name>
     make cluster-proxysql CLUSTER=<name>
     make cluster-monitoring CLUSTER=<name>
     make lab-galera-verify CLUSTER=<name>
     ```
   - **Ograniczenie topologii:** Stan 1- lub 2-węzłowy jest STANEM AWARII PRZEJŚCIOWEJ. Klaster 2-węzłowy
     bez arbitra (`garbd`) nie zapewnia HA. Sam ADR nie legalizuje pracy w zredukowanej topologii bez arbitra
     — repozytorium wymaga 3 węzłów (`galera.nodes_expected: 3`), a bramy zdrowia będą słusznie alertować
     brak węzła do momentu pełnego dołączenia lub wymiany zgodnie z `docs/runbooks/node-replacement.md`.

## Scenariusz B: Wszystkie węzły down

**Zweryfikowane w praktyce na Rocky 10 (2026-07-28)** po restarcie całego labu.
Objaw: `mariadb.service` jest `enabled`, próbuje wstać i pada po ~35 s;
`grastate.dat` na KAŻDYM węźle ma `seqno: -1` i `safe_to_bootstrap: 0`.
To poprawne zachowanie — Galera odmawia zgadywania, który węzeł ma najświeższy stan.

**Ścieżka zautomatyzowana:** `make cluster-recover CLUSTER=<name> CONFIRM=yes`
(odmawia przy żywym Primary, zatrzymuje klaster serialnie, wybiera węzeł bootstrap
z `grastate.dat`, reuse'uje kanoniczny `playbooks/bootstrap.yml`, potem join).
Przed porównaniem `seqno`, uwzględnieniem `BOOTSTRAP_NODE` lub zmianą
`safe_to_bootstrap` automat wymaga poprawnych plików i jednego wspólnego,
niezerowego UUID historii na wszystkich węzłach.

- **Różne znane UUID:** automat wypisuje węzły i ich UUID, a następnie odmawia,
  również z `BOOTSTRAP_NODE`. Nie wybieraj większości ani najwyższego `seqno`
  między historiami. Zostaw usługi zatrzymane, zabezpiecz dane i ustal
  autorytatywną historię poza tą procedurą.
- **Brak odczytu lub uszkodzone pole:** napraw źródło problemu na podstawie
  zweryfikowanych danych; jawne wskazanie węzła nie omija odmowy. Nie nadpisuj
  UUID, żeby wymusić zgodność.
- **UUID zerowy (nil) `00000000-0000-0000-0000-000000000000`:** oznacza brak
  informacji o historii, nie odrębną historię. Automat odmawia także z
  `BOOTSTRAP_NODE`. Wykonaj kroki 1–2 przed decyzją o ręcznym bootstrapie.
- **Wspólny znany UUID, ale `seqno: -1`:** `-1` to nieznana pozycja. Wykonaj
  kroki 1–2, a następnie powtórz z `BOOTSTRAP_NODE=<węzeł>`. Przy remisie
  znanych pozycji lub znaczników `safe_to_bootstrap` automat również wymaga
  wskazania zweryfikowanego węzła.

**Świeży dowód automatu (2026-09-30):** po kontrolowanym, łagodnym zatrzymaniu
3/3 usług Cassiopei automat wybrał najświeższy `c18db3`, przywrócił 3/3
Primary/Synced/Ready i ruch przez VIP bez utraty zmierzonych ACK oraz bez
błędów ruchu sąsiedniego Oriona. [Zapis próby, czasy i granice dowodu](../records/2026-09-30-cassiopeia-cold-recovery.md).
Ta próba nie sprawdza power-loss ani odzyskiwania nieznanego `seqno: -1`.

1. **Odzyskaj pełne pozycje na wszystkich węzłach.** Zostaw MariaDB zatrzymaną.
   Zachowaj kopię `grastate.dat` z każdego węzła do porównania w kroku 2.
   Na każdym węźle uruchom pomocnik `galera_recovery`; używa
   `mariadbd --wsrep-recover` do odzyskania pozycji bez normalnego startu
   usługi ([procedura MariaDB](https://mariadb.com/docs/galera-cluster/high-availability/resetting-the-quorum-cluster-bootstrap#full-cluster-crash),
   [pomocnik dla systemd](https://mariadb.com/docs/server/server-management/starting-and-stopping-mariadb/systemd/starting#recovering-a-nodes-cluster-position)).
   Zapisz nazwę węzła i pozycję `UUID:seqno` z **bieżącego** przebiegu
   (np. w wyjściu `--wsrep_start_position=`); nie używaj starego wpisu z journala.
   ```bash
   sudo galera_recovery
   ```
2. **Potwierdź historię, potem wybierz najwyższy `seqno`.**
   Wszystkie odzyskane pozycje muszą mieć ten sam niezerowy UUID i nieujemny `seqno`.
   UUID odzyskanej pozycji nie może przeczyć żadnemu znanemu UUID z `grastate.dat`.
   Jeśli z któregokolwiek węzła nie ma kompletnej odzyskanej pozycji lub
   znaleziono sprzeczność, **przerwij**. Dopiero w jednej potwierdzonej historii
   wybierz najwyższy odzyskany `seqno`; jeśli kilka węzłów
   ma tę samą najwyższą pozycję, wskaż jeden z nich.
3. **Potwierdź plan**: zanotuj pozycje wszystkich węzłów i nazwę wybranego.
   Jeśli `grastate.dat` na wszystkich węzłach ma poprawne pola i wspólny znany
   UUID, powtórz `make cluster-recover CLUSTER=<name> CONFIRM=yes BOOTSTRAP_NODE=<węzeł>`.
   Ten przebieg ustawi flagę na wybranym węźle, wykona bootstrap i dołączy
   pozostałe. Po sukcesie przejdź do weryfikacji.
4. **Ręczna ścieżka dla utrzymującego się UUID nil.** `cluster-recover` odmawia,
   gdy którykolwiek węzeł ma UUID nil, także z `BOOTSTRAP_NODE`. Jeśli węzeł z
   najwyższą odzyskaną pozycją ma w `grastate.dat` zapisany znany UUID tej samej
   historii, wskaż go jako `<node>` poniżej: historia zostaje zachowana.
   Galera 26.4.27 przyjmuje odzyskaną pozycję tylko wtedy, gdy jej UUID zgadza
   się z UUID zapisanym w `grastate.dat`
   ([`replicator_smm.cpp`](https://github.com/codership/galera/blob/release_26.4.27/galera/src/replicator_smm.cpp#L199-L210)).
   Przy zapisanym UUID nil bootstrap nie ma pozycji i generuje nowy UUID klastra
   ([`gcs_group.cpp`](https://github.com/codership/galera/blob/release_26.4.27/gcs/src/gcs_group.cpp#L664-L669),
   w logu `Starting new group from scratch`). Dane wybranego węzła zostają, ale
   każdy pozostały węzeł dołączy pełnym SST. Bootstrap z takiego węzła zakłada
   więc NOWĄ historię: wykonaj go tylko po świadomej decyzji, gdy wszystkie
   pliki `grastate.dat` są czytelne i poprawne poza nieznanym UUID, a krok 2
   potwierdził pozycje wszystkich węzłów.
   Jeśli `safe_to_bootstrap` wybranego węzła wynosi `0`, ustaw `1`; nie zmieniaj
   UUID ani `seqno` (ISC-65). Ustaw `SST_PASSWORD` w środowisku przed bootstrapem.
   Po bootstrapie zapisz nowy `wsrep_cluster_state_uuid` w notatce z incydentu.
   ```bash
   ansible <node> -i clusters/<name>/inventory.yml -b -m shell \
     -a "sed -i 's/^safe_to_bootstrap: 0/safe_to_bootstrap: 1/' /var/lib/mysql/grastate.dat"
   ansible-playbook playbooks/bootstrap.yml -i clusters/<name>/inventory.yml \
     -e @clusters/<name>/cluster.yml -e bootstrap_node=<node> -e confirm=yes \
     -e bootstrap_confirm_all_down=true
   # (Flaga bootstrap_confirm_all_down=true jest wymagana przez Audit#2, gdy pozostałe węzły
   # są nieosiągalne po SSH; automat make cluster-recover przekazuje ją zawsze).
5. **Dołącz pozostałe po ręcznym bootstrapie**, przekazując nazwę wybranego
   węzła. Bez tego `cluster-join` założy, że dawcą jest pierwszy host w grupie.
   ```bash
   make cluster-join CLUSTER=<name> ANSIBLE_OPTS='-e join_bootstrap_node=<węzeł>'
   ```
6. **Sprawdź warstwy zależne.** `cluster-join` nie provisionuje ProxySQL ani PMM.
   Po samym zatrzymaniu usług ich istniejące rejestracje mogą pozostać poprawne:
   w próbie z 2026-09-30 backendy, metryki i QAN wróciły bez rekonfiguracji.
   Jeśli bramki poniżej wykażą brak backendów lub rejestracji, odtwórz konfigurację
   przez `make cluster-proxysql CLUSTER=<name>` i
   `make cluster-monitoring CLUSTER=<name>`; jawne `CLUSTER=` jest wymagane.
   Nie rekonfiguruj zdrowej warstwy wspólnej tylko z powodu cold recovery.

## Anti-criteria

- ISC-30: Split-brain nie powstaje — nigdy nie bootstrapuj dwóch węzłów jako niezależne Primary
- ISC-65: Drugi bootstrap przy istniejącym Primary jest blokowany
- `bootstrap.yml` odpytuje wszystkie osiągalne węzły i odmawia startu, jeśli którykolwiek już raportuje `Primary`.
- Audit#2: Nieosiągalne węzły (`galera_state_unreachable`) wymagają jawnego `-e bootstrap_confirm_all_down=true` po uprzednim fencingu out-of-band.
- Fail-closed: Węzły w stanie nieznanym (`galera_state_unknown`) bezwzględnie blokują bootstrap i cold recovery — żadna flaga nie znosi tej blokady.
- Fail-closed: `cluster-recover` nie porównuje `seqno` ani nie wybiera węzła bez wspólnego, znanego UUID historii; `BOOTSTRAP_NODE` nie znosi tej blokady.
- Brak redukcji topologii bez arbitra: Sam ADR nie pozwala na stałą pracę w topologii 2-węzłowej bez `garbd`; wymagane jest odtworzenie 3 węzłów.

## Weryfikacja po recovery

```bash
# Sprawdź cluster size, UUID, synced
make lab-galera-verify CLUSTER=<name>
make lab-proxysql-verify CLUSTER=<name>
make lab-endpoint-verify CLUSTER=<name>
make lab-monitoring-verify CLUSTER=<name>
```

## Wymagany dostęp

- SSH do wszystkich węzłów Galera
- `grastate.dat` odczyt
- `galera_recovery` (`mariadbd --wsrep-recover`) na każdym węźle
