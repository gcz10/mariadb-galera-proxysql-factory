# Makefile — stabilny interfejs operatora.
# Komendy dodawane INKREMENTALNIE wraz z działającym feature.

# Samo `make` pokazuje help — zaden cel (w szczegolnosci destrukcyjny
# galera-rebuild) nie moze startowac domyslnie.
.DEFAULT_GOAL := help

.PHONY: galera-rebuild cluster-build cluster-recover help cluster-discover cluster-validate cluster-deploy cluster-config-identity \
        cluster-bootstrap cluster-health cluster-join cluster-proxysql \
        cluster-firewall cluster-firewall-verify cluster-harden cluster-monitoring cluster-monitoring-refresh cluster-backup cluster-backup-configure \
        cluster-restore-drill cluster-rolling-restart cluster-patch cluster-upgrade-plan cluster-upgrade-node \
        cluster-drift cluster-remove-node-plan cluster-remove-node cluster-node-reset cluster-node-rejoin cluster-alerts \
        lab-galera-verify lab-proxysql-verify lab-endpoint-verify lab-failover-test lab-failover-hard-test cluster-tls-rotate \
        cluster-app-host cluster-app-sql-probe lab-app-verify lab-app-bench lab-app-degradation-test \
        lab-split-brain-test lab-backup-verify lab-restore-verify lab-backup-impact \
        lab-hardening-verify lab-selinux-verify lab-tls-expired-verify lab-monitoring-verify lab-rolling-restart-verify \
        lab-upgrade-plan-verify lab-patch-verify lab-drift-verify lab-gcache-verify lab-seed-smoke lab-seed-dataset lab-proxysql-failover-test lab-admin-isolation-verify lab-post-build-gate \
        lint verify-no-mass-restart verify-no-double-bootstrap verify-zero-hardcode verify-role-contract verify-no-conditional-env verify-no-secrets-leak verify-proxysql-tenancy verify-no-state-latest verify-docs-fetch-hook verify-address-collision verify-dead-code verify-inventory-tf verify-lockfiles \
        infra-teardown infra-provision cluster-trust-hosts cluster-deregister cluster-deregister-verify fleet-state infra-diagram \
        platform-validate platform-trust-hosts platform-deploy platform-firewall platform-firewall-verify platform-infra platform-proxysql platform-monitor-rotate platform-endpoint platform-monitoring platform-pmm-backup platform-alerts platform-adopt platform-build platform-verify

CLUSTER ?= example-cluster
ANSIBLE_OPTS ?=
TARGET_ENV = CLUSTER=$(CLUSTER) CLUSTER_CONFIG=clusters/$(CLUSTER)/cluster.yml CLUSTER_INVENTORY=clusters/$(CLUSTER)/inventory.yml

# Wspolny ogon uruchomienia playbooka klastrowego: 30 recept powtarzalo te dwie
# sciezki recznie (audyt T3-R1), kazda zmiana konwencji = 30 edycji. Bez
# ANSIBLE_OPTS w srodku — dodatkowe `-e` recepty wstawiaja sie naturalnie
# miedzy to a $(ANSIBLE_OPTS).
CLUSTER_RUN = -i clusters/$(CLUSTER)/inventory.yml -e @clusters/$(CLUSTER)/cluster.yml

# Warstwa wspolna (para ProxySQL + VIP + host monitoringu + host aplikacyjny) jest
# jednostka NIEZALEZNA od klastrow. Wczesniej jej wlascicielem byl klaster Galera
# przez `proxysql.role: owner`, wiec skasowanie tego klastra osierocalo cala warstwe.
#
# Domyslny cel to SZABLON, nie instancja. Wczesniej stalo tu `shared` — konkretna
# warstwa, ktora z czasem przestala istniec, wiec `make platform-*` bez argumentu
# celowalo w martwe maszyny zamiast odmowic. Warstw jest w repo wiecej niz jedna,
# a szablon ma adresy `10.0.x`, wiec brak jawnego PLATFORM= konczy sie bledem,
# nie cicha operacja na cudzej infrastrukturze.
PLATFORM ?= example
PLATFORM_DIR = platform/$(PLATFORM)
PLATFORM_OPTS = -i $(PLATFORM_DIR)/inventory.yml -e @$(PLATFORM_DIR)/platform.yml $(ANSIBLE_OPTS)

# Pojedynczy playbook blokuje się sam (isa_maintenance). Operacja wieloetapowa
# zachowuje tego samego właściciela również pomiędzy procesami Ansible.
# make -n ma pokazać pełny graf podcelów bez połączenia z koordynatorem.
override maintenance_outer := $(if $(ISA_MAINTENANCE_ID)$(findstring n,$(firstword -$(MAKEFLAGS))),,yes)
override cluster_op = python3 tools/maintenance.py run clusters/$(CLUSTER)/inventory.yml $@
override platform_op = python3 tools/maintenance.py run $(PLATFORM_DIR)/inventory.yml $@
override submake = $(MAKE) $@

# Root terraform warstwy wspolnej — jak TF_DIR dla najemcy, nadpisywalny.
PLATFORM_TF_DIR ?= terraform/$(PLATFORM)
override platform_environment = $(shell python3 -c "import yaml; c=yaml.safe_load(open('$(PLATFORM_DIR)/platform.yml')) or {}; print((c.get('platform') or {}).get('environment', ''))" 2>/dev/null)

# Cel zwiazany z konkretnym klastrem wymaga jawnego CLUSTER= (command line/env),
# nie domyslnego example-cluster. Dotyczy tak samo celow mutujacych, jak sond:
# sonda uruchomiona na example-cluster mierzy fikcyjne 10.0.0.0/24 i mowi o tym
# dopiero po timeoucie SSH, a `lab-failover-hard-test` bez CLUSTER= to zaproszenie
# do wykonania operacji niszczacej na cudzym klastrze.
cluster_guard = @case "$(origin CLUSTER)" in file|default|undefined) echo "ERROR: ten cel dziala na konkretnym klastrze — podaj CLUSTER=... (domyślny example-cluster niedozwolony)" >&2; exit 1;; esac

# Warstwa wspolna wymaga jawnego PLATFORM= z tych samych powodow co CLUSTER=
# wyzej: szablon example ma adresy 10.0.x, wiec cel bez argumentu konczy sie
# bledem albo czasem SSH, zamiast po cichu operowac na fikcyjnej infrastrukturze.
platform_guard = @case "$(origin PLATFORM)" in file|default|undefined) echo "ERROR: ten cel dziala na konkretnej warstwie wspolnej — podaj PLATFORM=... (domyslny szablon example niedozwolony)" >&2; exit 1;; esac

# Monitoring jest DEKLARACJA klastra, tak samo jak backup. Klaster moze go nie
# miec: bywa deweloperski albo obserwowany cudzym systemem. Bez tego przelacznika
# `cluster-build` zawsze zadal PMM i rejestrowal wezly w serwerze, ktorego moglo
# nie byc, a brama po budowie oblewala taki klaster za brak rejestracji.
# Zmienna liczona per-cel: nie chcemy czytac YAML-a przy kazdym wywolaniu make.
#
# UWAGA na semantyke recept: kazda linia to OSOBNA powloka, wiec `exit 0` w
# pierwszej linii NIE pomija kolejnych. Cele ponizej maja wiec caly korpus w
# jednym bloku `if`, a nie straznik w osobnej linii — pierwsza wersja tej zmiany
# wygladala na dzialajaca (test zwracal `false`), a mimo to uruchamiala wszystkie
# playbooki.
monitoring_enabled = $(shell python3 -c "import yaml,sys; c=yaml.safe_load(open('clusters/$(CLUSTER)/cluster.yml')) or {}; print(str((c.get('monitoring') or {}).get('enabled', True)).lower())" 2>/dev/null || echo true)
monitoring_skip_note = echo "SKIP: monitoring.enabled=false w clusters/$(CLUSTER)/cluster.yml — pomijam rejestracje w PMM"
# Sonda SQL jest opt-in. Nieczytelna deklaracja nie moze zostac uznana za
# "brak sondy": regula alertowa i tak powstanie i alarmowalaby bez probek.
override app_sql_probe_declared = $(shell python3 -c "import yaml; c=yaml.safe_load(open('clusters/$(CLUSTER)/cluster.yml')) or {}; print(str('app_sql_probe' in (c.get('monitoring') or {})).lower())" 2>/dev/null || echo unknown)
override production_app_sql_probe_guard = test "$(app_sql_probe_declared)" = "true" || { echo "ERROR: production wymaga monitoring.app_sql_probe w clusters/$(CLUSTER)/cluster.yml" >&2; exit 1; }

# Backup jest DEKLARACJA klastra — dokladnie tak samo jak monitoring wyzej.
# Honorowaly go SONDY (`SKIP: backup wylaczony w cluster.yml`), a RECEPTY nie:
# `cluster-build` wolal konfiguracje kopii bezwarunkowo, wiec najemca z
# `backup.enabled: false` przechodzil deploy, bootstrap, join, ProxySQL,
# monitoring i hardening, po czym padal na braku poswiadczen S3 magazynu,
# ktorego swiadomie nie ma. Jedynym obejsciem bylo `BUILD_SKIP=backup`, czyli
# powtorzenie w wywolaniu tego, co juz stalo w konfiguracji.
backup_enabled = $(shell python3 -c "import yaml,sys; c=yaml.safe_load(open('clusters/$(CLUSTER)/cluster.yml')) or {}; print(str((c.get('backup') or {}).get('enabled', True)).lower())" 2>/dev/null || echo true)
backup_skip_note = echo "SKIP: backup.enabled=false w clusters/$(CLUSTER)/cluster.yml — pomijam konfiguracje kopii"
override cluster_environment = $(shell python3 -c "import yaml; c=yaml.safe_load(open('clusters/$(CLUSTER)/cluster.yml')) or {}; print((c.get('cluster') or {}).get('environment', ''))" 2>/dev/null)

# TF_DIR domyślnie wyprowadzany z nazwy klastra; nadpisywalny dla nietypowych układów.
TF_DIR ?= terraform/$(CLUSTER)

# Wezly przebudowywane przy iteracji na samej Galerze. Hosty warstwy wspolnej
# (PMM/MinIO/Maildev, ProxySQL) zostaja NIETKNIETE — stawianie ich od nowa przy
# kazdej zmianie w Galerze to 11+ min zmarnowane (Docker CE + pull PMM + zimny
# start PMM + reinstalacja ProxySQL).
#
# Lista WYNIKA z inwentarza wskazanego klastra (grupy galera + restore):
# na kazdym innym klastrze cel destrukcyjny celowalby w nieistniejace maszyny.
# Nazwy hostow w inwentarzu sa tozsame z kluczami zasobow w terraform/<cluster>.
# Rekurencyjne `=` (nie `:=`): liczy sie dopiero przy uzyciu, wiec `make help`
# nie czyta zadnego inwentarza. `?=`, nie `=`: zwykle przypisanie w Makefile
# WYGRYWA ze zmienna srodowiskowa, wiec `GALERA_VMS=... make galera-rebuild`
# zostalby po cichu zignorowany — a to cel, ktory kasuje maszyny.
GALERA_VMS ?= $(shell python3 -c "import yaml,sys; c=yaml.safe_load(open('clusters/$(CLUSTER)/inventory.yml'))['all']['children']; print(' '.join(h for g in ('galera','restore') for h in (c.get(g) or {}).get('hosts', {})))" 2>/dev/null)
# Root terraform musi ISTNIEĆ, zanim ktokolwiek zobaczy prompt CONFIRM:
# najemca BYO-hosts nie ma roota i cele infra-* padaly na surowym `cd`
# dopiero po wpisaniu potwierdzenia (cassiopeiav8-r9, audyt 2026-08-28).
tf_dir_guard = @test -d "$(TF_DIR)" || { echo "ERROR: brak $(TF_DIR) — ten klaster nie ma roota terraform (maszyny z innego źródła: pomin cele infra-*)" >&2; exit 1; }
# Provider bpg/proxmox uwierzytelnia sie ALBO tokenem API (PROXMOX_VE_API_TOKEN),
# ALBO haslem (PROXMOX_VE_PASSWORD). Bramka zadajaca wylacznie hasla odbijala
# operatora uzywajacego tokena — wystarczy dowolne z dwoch.
pve_auth_guard = @test -n "$$PROXMOX_VE_API_TOKEN" -o -n "$$PROXMOX_VE_PASSWORD" || { echo "ERROR: ustaw PROXMOX_VE_API_TOKEN albo PROXMOX_VE_PASSWORD" >&2; exit 1; }

galera-rebuild:  ## Przebuduj TYLKO wezly Galera+restore (zachowuje PMM i ProxySQL); CONFIRM=yes
	$(cluster_guard)
	@: "$${PROXMOX_VE_ENDPOINT:?Ustaw PROXMOX_VE_ENDPOINT}"
	$(pve_auth_guard)
	@# Pusta lista to nieczytelny inwentarz albo klaster bez grup galera/restore.
	@# Bez tej bramki `pve-teardown.sh` dostaje zero argumentow i cel „udaje sukces".
	@test -n "$(GALERA_VMS)" || { echo "ERROR: nie wyznaczono wezlow z clusters/$(CLUSTER)/inventory.yml (grupy galera/restore)" >&2; exit 1; }
	$(tf_dir_guard)
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (kasuje $(GALERA_VMS) w $(CLUSTER))"; exit 1)
	$(cluster_op) sh -ec '(cd "$$1"; terraform init -input=false >/dev/null); \
	  CONFIRM_DESTROY="$$1" terraform/pve-teardown.sh "$$@"; \
	  cd "$$1"; terraform apply -auto-approve -parallelism=1' sh "$(TF_DIR)" $(GALERA_VMS)

# `infra-teardown` sprzata WYLACZNIE maszyny widziane przez `terraform output`
# danego roota. Pula potrafi trzymac maszyny spoza stanu (postawione recznie,
# resztki generacji bez roota) i to one blokuja pozniej VMID/IP przy odbudowie.
fleet-orphans:  ## Raport: maszyny puli PVE spoza stanu terraform (nic nie kasuje)
	tools/pve-pool-teardown.sh

fleet-orphans-teardown:  ## Skasuj maszyny puli PVE spoza stanu terraform (wymaga CONFIRM_POOL=<pula>)
	@pula="$${FLEET_POOL:?Ustaw FLEET_POOL na pulę tej infrastruktury}"; \
	if [ "$${CONFIRM_POOL:-}" != "$$pula" ]; then \
		echo "ERROR: wymaga CONFIRM_POOL=$$pula (powtorzenie nazwy puli — CONFIRM=yes przenosi sie przez export i kasowalo zla flote)" >&2; exit 1; \
	fi; \
	tools/pve-pool-teardown.sh

infra-teardown:  ## Zniszcz VM klastra + posprzątaj sieroty ZFS (wymaga CONFIRM=yes)
	$(cluster_guard)
	$(tf_dir_guard)
	@: "$${PROXMOX_VE_ENDPOINT:?Ustaw PROXMOX_VE_ENDPOINT}"
	$(pve_auth_guard)
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (kasuje WSZYSTKIE VM klastra $(CLUSTER))"; exit 1)
	$(cluster_op) sh -ec '(cd "$$1"; terraform init -input=false >/dev/null); \
	  CONFIRM_DESTROY="$$1" terraform/pve-teardown.sh "$$1"' sh "$(TF_DIR)"


cluster-deregister:  ## Usuń obiekty PMM/Grafana/ProxySQL i konto MinIO klastra; zachowaj bucket (CONFIRM=yes)
	$(cluster_guard)
	@: "$${PMM_ADMIN_PASSWORD:?Ustaw PMM_ADMIN_PASSWORD poza repozytorium}"
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (usuwa obiekty klastra $(CLUSTER) i konto MinIO; bucket zostaje)"; exit 1)
	ansible-playbook playbooks/cluster_deregister.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

cluster-deregister-verify:  ## Zweryfikuj brak sierot w PMM, Grafanie, ProxySQL i kontach MinIO
	$(cluster_guard)
	$(TARGET_ENV) python3 tests/lab/probe-orphans.py
infra-provision:  ## Utwórz VM klastra (parallelism=1 — równoległość wywala locki ZFS na PVE)
	$(cluster_guard)
	$(tf_dir_guard)
	@: "$${PROXMOX_VE_ENDPOINT:?Ustaw PROXMOX_VE_ENDPOINT}"
	$(pve_auth_guard)
	cd $(TF_DIR) && terraform init -input=false >/dev/null && terraform apply -auto-approve -parallelism=1

# known_hosts jest git-ignorowany, a inventory wymusza StrictHostKeyChecking=yes.
# Po kazdym re-provision klucze hosta sie zmieniaja — bez tego kroku KAZDY
# ansible/ssh pada z "Host key verification failed". Wymagane po infra-provision.
#
# Petla per-host, bo ssh-keyscan potrafi zlapac host ZANIM cloud-init wystartuje
# sshd z ostatecznymi kluczami (wyscig — zlapalem to raz na .33). Wtedy scan zapisuje
# klucz tymczasowy i polaczenie pada. Dlatego: scan -> probka polaczenia -> retry.
#
# DWA ROZNE NIEPOWODZENIA, DWA BUDZETY CZASU. Do 2026-08-25 host, ktorego w ogole
# nie ma, przechodzil te sama sciezke co host z niestabilnym kluczem: 12 prob po
# ~15 s = 3 minuty CISZY na kazdy adres. Pierwszy przebieg wg README na swiezo
# skopiowanym szablonie (z adresami 10.0.1.x) wygladal wiec na zawieszenie.
# Teraz najpierw pytamy, czy sshd w ogole odpowiada (banner z keyscan), i jesli
# nie — konczymy ten host po ~30 s, wypisujac go od razu.
TRUST_HOST_PROBES ?= 6
TRUST_KEYSCAN_TIMEOUT ?= 5
TRUST_KEY_RETRIES ?= 12
# ansible-inventory rozwiazuje dziedziczenie all/group/host vars, wiec uzywamy
# TEJ SAMEJ tozsamosci i portu co pozniejszy Ansible — nie hardcodujemy root ani
# secrets/ssh_key, bo szablon dokumentuje wlasnie uzytkownika nie-root z sudo.
cluster_trust_targets = $(shell ansible-inventory -i clusters/$(CLUSTER)/inventory.yml --list | python3 -c 'import json,os,shlex,sys; h=json.load(sys.stdin).get("_meta",{}).get("hostvars",{}); print(" ".join(shlex.quote("{}|{}|{}|{}".format(v.get("ansible_host",n),v.get("ansible_port",22),v.get("ansible_user","root"),os.path.expanduser(v.get("ansible_ssh_private_key_file","secrets/ssh_key")))) for n,v in sorted(h.items())))')
cluster-trust-hosts:  ## Re-skanuj klucze hostow do known_hosts (po re-provision)
	$(cluster_guard)
	@mkdir -p clusters/$(CLUSTER)
	@ok=0; total=0; dead=""; \
	for target in $(cluster_trust_targets); do \
		ip=$${target%%|*}; rest=$${target#*|}; port=$${rest%%|*}; \
		rest=$${rest#*|}; user=$${rest%%|*}; key=$${rest#*|}; \
		lookup="$$ip"; [ "$$port" = "22" ] || lookup="[$$ip]:$$port"; \
		total=$$((total+1)); good=0; alive=0; auth_failed=0; probe=0; \
		while [ "$$probe" -lt "$(TRUST_HOST_PROBES)" ]; do \
			probe=$$((probe+1)); \
			if ssh-keyscan -T "$(TRUST_KEYSCAN_TIMEOUT)" -p "$$port" "$$ip" 2>/dev/null | grep -q .; then alive=1; break; fi; \
			sleep 1; \
		done; \
		if [ "$$alive" = "0" ]; then \
			echo "  $$lookup: sshd nie odpowiada — host nie istnieje albo jeszcze nie wstal"; \
			dead="$$dead $$lookup"; continue; \
		fi; \
		errfile=$$(mktemp); try=0; \
		while [ "$$try" -lt "$(TRUST_KEY_RETRIES)" ]; do \
			try=$$((try+1)); \
			ssh-keygen -R "$$lookup" -f clusters/$(CLUSTER)/known_hosts >/dev/null 2>&1 || true; \
			ssh-keyscan -T "$(TRUST_KEYSCAN_TIMEOUT)" -p "$$port" -H "$$ip" >> clusters/$(CLUSTER)/known_hosts 2>/dev/null || true; \
			sort -u clusters/$(CLUSTER)/known_hosts -o clusters/$(CLUSTER)/known_hosts 2>/dev/null || true; \
			if ssh -i "$$key" -p "$$port" -o StrictHostKeyChecking=yes -o UserKnownHostsFile=clusters/$(CLUSTER)/known_hosts -o ConnectTimeout=5 -o ConnectionAttempts=1 -o BatchMode=yes -o PasswordAuthentication=no "$$user@$$ip" true 2>"$$errfile"; then \
				good=1; break; \
			fi; \
			if grep -qi "Permission denied" "$$errfile"; then auth_failed=1; break; fi; \
			sleep 5; \
		done; \
		rm -f "$$errfile"; \
		if [ "$$good" = "1" ]; then ok=$$((ok+1)); \
		elif [ "$$auth_failed" = "1" ]; then \
			echo "  $$lookup: sshd odpowiada, ale odrzuca $$user z kluczem $$key"; dead="$$dead $$lookup"; \
		else \
			echo "  $$lookup: sshd odpowiada, ale klucz hosta nie ustabilizowal sie po $(TRUST_KEY_RETRIES) probach"; dead="$$dead $$lookup"; \
		fi; \
	done; \
	if [ "$$total" -eq 0 ]; then \
		echo "brak hostow: ansible-inventory nie zwrocilo zadnego ansible_host dla clusters/$(CLUSTER)/inventory.yml" >&2; \
		exit 1; \
	fi; \
	echo "known_hosts: $$ok/$$total hostow zwerifikowanych (ssh OK)"; \
	if [ "$$ok" != "$$total" ]; then \
		echo "NIEOSIAGALNE:$$dead" >&2; \
		echo "Sprawdz ansible_host/ansible_port/ansible_user/ansible_ssh_private_key_file w inventory.yml." >&2; \
		exit 1; \
	fi

help:  ## Pokaż dostępne komendy
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  %-28s %s\n", $$1, $$2}'


# Jedna, jawna orkiestracja pelnego budowania klastra: kazdy krok to ISTNIEJACY
# cel, w kolejnosci zaleznosci. cluster-deploy juz robi firewall (f2_install +
# site + firewall.yml) — tutaj ZADNEGO dodatkowego kroku firewall. CLUSTER i
# CONFIRM propaguja sie na pod-make przez MAKEFLAGS; make domyslnie zatrzymuje
# sie na pierwszej porazce linii recepty, wiec build stal na pierwszym bledzie.
#
# Kroki warunkowe (seed/backup/alerts/app-host) da sie pominac bez edycji
# Makefile: BUILD_SKIP="alerts app-host" make cluster-build CLUSTER=... CONFIRM=yes
# Zaleznosc seed->backup egzekwuje tests/validation/gate-build.sh (preflight),
# na pustym klastrze pominiecie seed bez pominiecia backupu daje restore drill,
# ktory nie ma czego przywrocic, wiec bramka konczy sie zielono na pustych danych.
# Legalne warianty: BUILD_SKIP="seed backup", albo BUILD_SKIP=seed z jawnym
# EXISTING_DATA=yes (klaster ma juz dane uzytkownika, np. odtwarzasz istniejace bazy).
# Backup materializuje dowody bramki po budowie: configure -> backup -> restore
# drill (CONFIRM=yes) -> odswiezenie metryk swiezosci; kazdy krok fail-fast.
# Produkcja: seed i restore drill nie startuja; backup/app-host/alerts sa
# obowiazkowe. BUILD_SKIP dopuszcza tylko inertny token seed.
BUILD_SKIP ?=
EXISTING_DATA ?=

# ---------------------------------------------------------------------------
# WARSTWA WSPOLNA — cele niezalezne od jakiegokolwiek klastra Galera.
#
# Kolejnosc w platform-build nie jest dowolna: pakiety musza istniec zanim
# skonfigurujemy pare, para musi odpowiadac zanim Keepalived uzna ja za zdrowa,
# a rejestracja w PMM ma sens dopiero gdy eksportery maja co zbierac.
# ---------------------------------------------------------------------------

# Maszyny warstwy wspolnej powstawaly dotad POZA `make`: byl `infra-provision`
# dla najemcy (TF_DIR z nazwy KLASTRA), ale zadnego celu dla platformy. Odbudowa
# floty od zera wymagala wiec recznego `terraform apply` w terraform/<platforma>,
# czyli kroku, ktorego repozytorium nie opisuje. Kontrakt jest teraz symetryczny.
platform-provision:  ## Utwórz VM warstwy wspolnej (parallelism=1 — równoległość wywala locki ZFS na PVE)
	$(platform_guard)
	@test -d "$(PLATFORM_TF_DIR)" || { echo "ERROR: brak $(PLATFORM_TF_DIR) — ta warstwa nie ma roota terraform (maszyny z innego zrodla: pomin ten cel)" >&2; exit 1; }
	@: "$${PROXMOX_VE_ENDPOINT:?Ustaw PROXMOX_VE_ENDPOINT}"
	$(pve_auth_guard)
	cd $(PLATFORM_TF_DIR) && terraform init -input=false >/dev/null && terraform apply -auto-approve -parallelism=1

platform-validate:  ## Waliduj definicje warstwy wspolnej (schema + invarianty inwentarza + preflight)
	$(platform_guard)
	python3 tests/validation/validate-platform.py $(PLATFORM_DIR)/platform.yml platform/schema/platform.schema.json $(PLATFORM_DIR)/inventory.yml
	python3 tests/validation/validate-lockfile.py --declaration $(PLATFORM_DIR)/platform.yml
	ansible-playbook playbooks/platform_preflight.yml $(PLATFORM_OPTS)

# Adresy bierzemy z `ansible-inventory` (jak cluster-trust-hosts), a nie z grepa
# po `ansible_host:` — host dziedziczacy adres z group_vars nie ma tej linii
# w pliku i cichaczem wypadal ze skanu. Pusta lista to blad: `0/0` bylo
# raportowane jako sukces i przepuszczalo `platform-build` bez znanych kluczy.
platform_trust_targets = $(shell ansible-inventory -i $(PLATFORM_DIR)/inventory.yml --list | python3 -c 'import json,sys; d=json.load(sys.stdin); h=d.get("_meta",{}).get("hostvars",{}); names={n for g,v in d.items() if g != "_meta" for n in (v.get("hosts") or [])}; print(" ".join(sorted({"{}:{}".format(h.get(n,{}).get("ansible_host",n), h.get(n,{}).get("ansible_port",22)) for n in names | set(h)})))')
platform-trust-hosts:  ## Re-skanuj klucze hostow warstwy wspolnej do known_hosts
	$(platform_guard)
	@ok=0; total=0; \
	for target in $(platform_trust_targets); do \
		ip=$${target%%:*}; port=$${target##*:}; \
		lookup="$$ip"; if [ "$$port" != "22" ]; then lookup="[$$ip]:$$port"; fi; \
		total=$$((total+1)); good=0; try=0; \
		while [ "$$try" -lt "$(TRUST_KEY_RETRIES)" ]; do \
			try=$$((try+1)); \
			ssh-keygen -R "$$lookup" -f $(PLATFORM_DIR)/known_hosts >/dev/null 2>&1 || true; \
			if ssh-keyscan -T "$(TRUST_KEYSCAN_TIMEOUT)" -p "$$port" -H "$$ip" 2>/dev/null | grep -q .; then \
				ssh-keyscan -T "$(TRUST_KEYSCAN_TIMEOUT)" -p "$$port" -H "$$ip" 2>/dev/null >> $(PLATFORM_DIR)/known_hosts; good=1; break; \
			fi; \
			sleep 5; \
		done; \
		if [ "$$good" -eq 1 ]; then ok=$$((ok+1)); else echo "UWAGA: $$lookup nie odpowiada po $(TRUST_KEY_RETRIES) probach"; fi; \
	done; \
	if [ "$$total" -eq 0 ]; then \
		echo "brak hostow: ansible-inventory nie zwrocilo zadnego hosta dla $(PLATFORM_DIR)/inventory.yml" >&2; \
		exit 1; \
	fi; \
	echo "known_hosts: $$ok/$$total hostow zweryfikowanych (keyscan OK — weryfikacji SSH dokonuje pierwszy Ansible)"; \
	test $$ok -eq $$total

platform-deploy:  ## Instaluj pakiety warstwy wspolnej (ProxySQL wg lockfile EL10)
	$(platform_guard)
	ansible-playbook playbooks/platform_install.yml $(PLATFORM_OPTS)

# Patch pary ProxySQL jako zasobu PLATFORMY. `cluster-patch` tego nie zastapi:
# f12_patch.yml przerywa na play'u 0, gdy zaden writer najemcy nie jest ONLINE,
# wiec warstwa z zatrzymanymi najemcami nie miala ZADNEJ sciezki patcha.
# Nie wymaga PROXYSQL_ADMIN_PASSWORD — tozsamosc admina bierze z
# /etc/proxysql/admin-check.cnf wdrozonego przez platform-proxysql.
platform-patch:  ## F12 — rolling patch pary ProxySQL warstwy wspolnej (serial:1, ISC-57)
	$(platform_guard)
	ansible-playbook playbooks/platform_patch.yml $(PLATFORM_OPTS)

# Polityka hosta fcp1/fcp2/fcinfra/fcapp nalezy do warstwy wspolnej. Najemca
# deklaruje te hosty w swoim inventory, ale ich firewalla nie dotyka — patrz
# bramka wlasciciela w playbooks/firewall.yml.
platform-firewall:  ## Polityka firewalld hostow warstwy wspolnej (proxysql, infra, app)
	$(platform_guard)
	ansible-playbook playbooks/firewall.yml $(PLATFORM_OPTS) -e firewall_target_hosts=proxysql:infra:app

platform-infra:  ## Uslugi warstwy wspolnej zadeklarowane w platform.infra.services
	@# Sekrety asertuje playbook, bo tylko on wie, KTORE uslugi platforma
	@# deklaruje. Twardy wymog MINIO_* w recepcie blokowal warstwe bez MinIO —
	@# konfiguracje calkowicie legalna, bo magazyn kopii moze stac gdziekolwiek.
	$(platform_guard)
	ansible-playbook playbooks/infra_services.yml $(PLATFORM_OPTS)

platform-proxysql:  ## Konfiguruj sama pare ProxySQL (frontend TLS, ustawienia globalne)
	$(platform_guard)
	@: "$${PROXYSQL_ADMIN_PASSWORD:?Ustaw PROXYSQL_ADMIN_PASSWORD poza repozytorium}"
	@# Konto read-only dla straznika writera w backupie najemcy: rejestruje je
	@# platforma, wiec sekret jest wymagany tutaj, a nie na celach klastra.
	@: "$${PROXYSQL_STATS_PASSWORD:?Ustaw PROXYSQL_STATS_PASSWORD poza repozytorium}"
	ansible-playbook playbooks/platform_proxysql.yml $(PLATFORM_OPTS)

platform-endpoint:  ## Redundantny endpoint ProxySQL (Keepalived VIP) — WYLACZNIE tutaj
	@: "$${KEEPALIVED_AUTH_PASS:?Ustaw KEEPALIVED_AUTH_PASS poza repozytorium}"
	$(platform_guard)
	ansible-playbook playbooks/f8_keepalived.yml $(PLATFORM_OPTS)

# `monitoring.agent_groups` w platform.yml bylo POLEM-WIDMEM: deklarowalo
# ["proxysql"], ale zaden krok go nie konsumowal, bo cel uruchamial wylacznie
# rejestracje external (restapi 6070). Natywny pmm-agent na fcp1/fcp2 istnial
# wczesniej tylko ubocznie — bo owner `finalclaude-r10` mial to pole u siebie.
# Gdy PR #60 slusznie zabral je najemcy, zniknelo jedyne zrodlo metryk
# `proxysql_connection_pool_*`, od ktorych zalezy regula ISC-47 "no ONLINE
# writer". Z `noDataState: Alerting` palila sie odtad na stale, czyli przestala
# odrozniac sprawny klaster od zepsutego. Wykryte przy odbudowie pary od zera.
platform-monitoring:  ## Zarejestruj wezly i eksportery warstwy wspolnej w PMM
	@# Sekrety asertuja playbooki (f11_pmm_agent, f11_proxysql_metrics): tylko
	@# one widza, czy platforma deklaruje `pmm` w infra.services. Twardy wymog
	@# w recepcie blokowal warstwe z monitoringiem prowadzonym osobno.
	@: "$${PROXYSQL_ADMIN_PASSWORD:?Ustaw PROXYSQL_ADMIN_PASSWORD poza repozytorium}"
	$(platform_guard)
ifeq ($(maintenance_outer),yes)
	@$(platform_op) $(submake)
else
	ansible-playbook playbooks/f11_pmm_agent.yml $(PLATFORM_OPTS)
	ansible-playbook playbooks/f11_proxysql_metrics.yml $(PLATFORM_OPTS)
endif

# Po platform-monitoring: metryki swiezosci kopii trafiaja do textfile
# collectora pmm-agenta na hoscie infra, ktorego wczesniej nie ma. Root MinIO
# jest potrzebny do bucketa, reguly ILM i klucza bez prawa kasowania.
platform-pmm-backup:  ## Harmonogram kopii danych PMM do MinIO (monitoring.pmm.scheduled_backup)
	$(platform_guard)
	@test "$(platform_environment)" != "production" || { echo "REFUSED: external PMM backup belongs to its operator, not the laboratory volume backup" >&2; exit 1; }
	ansible-playbook playbooks/platform_pmm_backup.yml $(PLATFORM_OPTS)

platform-alerts:  ## Reguly alertowe warstwy wspolnej (namespace isa-shared-*)
	@# f15_alerts.yml sam wymaga PMM_ADMIN_PASSWORD i adresu alertow.
	$(platform_guard)
	ansible-playbook playbooks/f15_alerts.yml $(PLATFORM_OPTS)

# Migracja istniejacej floty: usuwa z PMM wezly zarejestrowane pod adresami
# warstwy przez bylego ownera. Swiezy deployment tego nie potrzebuje.
platform-adopt:  ## Przejmij rejestracje PMM zrobione przez bylego ownera (CONFIRM=yes)
	$(platform_guard)
	@: "$${PMM_ADMIN_PASSWORD:?Ustaw PMM_ADMIN_PASSWORD poza repozytorium}"
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (usuwa wezly z PMM Inventory)"; exit 1)
	ansible-playbook playbooks/platform_adopt.yml $(PLATFORM_OPTS) -e confirm=yes

# Rotacja globalnego poswiadczenia monitora ProxySQL (P1-5). Wejsciem sa NAJEMCY
# ROTOWANEJ PARY, nie kazdy katalog w `clusters/`: para
# `mysql-monitor_username`/`password` jest globalna dla INSTANCJI ProxySQL, a
# repo obsluguje wiele warstw wspolnych naraz. Faza `switch` przelacza wylacznie
# pare wskazana przez PLATFORM=, wiec `contract` puszczony na najemcach INNEJ
# platformy skasowalby konto, ktorego ich (nieprzelaczony) ProxySQL nadal uzywa
# — monitoring tamtej floty padlby po cichu.
# Przynaleznosc czytamy z deklaracji: `cluster.proxysql.endpoint.address`
# rowny `proxysql.vip.address` rotowanej platformy.
# Kolejnosc faz JEST kontraktem — zamiana ich miejscami otwiera okno, w ktorym
# ProxySQL shunuje zdrowe backendy calej floty:
#   expand   -> na kazdym najemcy powstaje bezczynne konto i loguje sie na kazdym backendzie
#   switch   -> pojedyncza zmiana pary w ProxySQL + bramka na logu monitora
#   contract -> dopiero teraz znika konto, ktorego ProxySQL juz nie uzywa
TENANTS ?= $(shell python3 -c 'import glob, os, yaml; \
	platform_file = os.path.join("$(PLATFORM_DIR)", "platform.yml"); \
	endpoint = ((yaml.safe_load(open(platform_file, encoding="utf-8")) or {}).get("proxysql") or {}).get("endpoint", {}).get("address") if os.path.isfile(platform_file) else None; \
	names = [os.path.basename(os.path.dirname(p)) for p in sorted(glob.glob("clusters/*/cluster.yml")) if (((yaml.safe_load(open(p, encoding="utf-8")) or {}).get("proxysql") or {}).get("endpoint") or {}).get("address") == endpoint]; \
	print(" ".join(n for n in names if n != "example-cluster") if endpoint else "")')

# Najemcy uzasadnieni endpointem rotowanej pary. Rozny od TENANTS wtedy i tylko
# wtedy, gdy operator nadpisal liste recznie — bramka ponizej porownuje oba
# zbiory, bo reczny override omijalby cale zawezenie i `contract` skasowalby
# konto monitora najemcy INNEJ, nieprzelaczonej pary.
TENANTS_FOR_PLATFORM = $(shell python3 -c 'import glob, os, yaml; \
	platform_file = os.path.join("$(PLATFORM_DIR)", "platform.yml"); \
	endpoint = ((yaml.safe_load(open(platform_file, encoding="utf-8")) or {}).get("proxysql") or {}).get("endpoint", {}).get("address") if os.path.isfile(platform_file) else None; \
	names = [os.path.basename(os.path.dirname(p)) for p in sorted(glob.glob("clusters/*/cluster.yml")) if (((yaml.safe_load(open(p, encoding="utf-8")) or {}).get("proxysql") or {}).get("endpoint") or {}).get("address") == endpoint]; \
	print(" ".join(n for n in names if n != "example-cluster") if endpoint else "")')

platform-monitor-rotate:  ## Rotuj globalne haslo monitora ProxySQL rotowanej pary (expand->switch->contract; CONFIRM=yes)
	$(platform_guard)
	@: "$${PROXYSQL_MONITOR_PASSWORD_NEXT:?Ustaw PROXYSQL_MONITOR_PASSWORD_NEXT poza repozytorium}"
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (zmienia poswiadczenie monitora calej floty)"; exit 1)
	@test -n "$(TENANTS_FOR_PLATFORM)" || (echo "ERROR: zaden klaster nie wskazuje endpointu $(PLATFORM_DIR) — sprawdz proxysql.endpoint.address w platform.yml i clusters/*/cluster.yml"; exit 1)
	@test -n "$(TENANTS)" || (echo "ERROR: pusta lista najemcow"; exit 1)
	@for c in $(TENANTS); do \
		case " $(TENANTS_FOR_PLATFORM) " in \
			*" $$c "*) ;; \
			*) echo "ERROR: najemca '$$c' nie nalezy do rotowanej pary ($(PLATFORM_DIR)). Faza contract skasowalaby konto monitora, ktorego jego ProxySQL nadal uzywa. Najemcy tej pary: $(TENANTS_FOR_PLATFORM)" >&2; exit 1 ;; \
		esac; \
	done
ifeq ($(maintenance_outer),yes)
	@$(platform_op) $(submake)
else
	@echo "== faza 1/3 expand: $(TENANTS) =="
	@for c in $(TENANTS); do \
		echo "-- expand $$c"; \
		ansible-playbook playbooks/monitor_rotate.yml -i clusters/$$c/inventory.yml \
			-e @clusters/$$c/cluster.yml -e rotation_phase=expand $(ANSIBLE_OPTS) || exit 1; \
	done
	@echo "== faza 2/3 switch (warstwa wspolna) =="
	ansible-playbook playbooks/platform_monitor_switch.yml $(PLATFORM_OPTS)
	@echo "== faza 3/3 contract: $(TENANTS) =="
	@for c in $(TENANTS); do \
		echo "-- contract $$c"; \
		ansible-playbook playbooks/monitor_rotate.yml -i clusters/$$c/inventory.yml \
			-e @clusters/$$c/cluster.yml -e rotation_phase=contract $(ANSIBLE_OPTS) || exit 1; \
	done
	@echo "PASS: rotacja monitora zakonczona dla: $(TENANTS)"
	@echo "UWAGA: od tej chwili obowiazuje nowa para pokazana w raporcie switch."
	@echo "       Ustaw PROXYSQL_MONITOR_USER na nowa nazwe i przenies"
	@echo "       PROXYSQL_MONITOR_PASSWORD_NEXT do PROXYSQL_MONITOR_PASSWORD,"
	@echo "       inaczej kolejny 'make platform-proxysql' cofnie pare do poprzedniej."
endif

platform-verify:  ## Sondy warstwy wspolnej: para ProxySQL, VIP, TLS endpointu, rejestracja w PMM
	$(platform_guard)
	@if [ "$(platform_environment)" = "production" ]; then \
	  test -n "$${PMM_ADMIN_PASSWORD}" || { echo "ERROR: production requires PMM_ADMIN_PASSWORD in the environment" >&2; exit 1; }; \
	else \
	  test -n "$${PMM_ADMIN_PASSWORD}" || grep -q '^PMM_ADMIN_PASSWORD=' tests/lab/.env 2>/dev/null \
	    || { echo "ERROR: ustaw PMM_ADMIN_PASSWORD w srodowisku albo w tests/lab/.env" >&2; exit 1; }; \
	fi
	CLUSTER=$(PLATFORM) CLUSTER_CONFIG=$(PLATFORM_DIR)/platform.yml CLUSTER_INVENTORY=$(PLATFORM_DIR)/inventory.yml \
	  PMM_ADMIN_PASSWORD="$${PMM_ADMIN_PASSWORD}" tests/lab/probe-platform.py

# Polityke firewalla hosta mierzy jego WLASCICIEL. Filtr ingress Dockera
# (ISA-INFRA) stoi na hoscie infra warstwy wspolnej, wiec sonda najemcy go nie
# dotyka — bez tego celu ISC-5 nie mialaby zadnego wykonawcy.
# INTERPRETER MA ZNACZENIE: `python3` w tych celach to systemowy /usr/bin/python3,
# ktory na macOS ma uprawnienie do sieci lokalnej. Ta sama sonda odpalona recznie
# interpreterem z venv/Homebrew dostaje EHOSTUNREACH na kazdy adres LAN i konczy
# sie UNDETERMINED (exit 2) — celowo, zeby nie ogłaszać porazki polityki floty,
# ktorej nikt nie zmierzyl.
platform-firewall-verify:  ## Zweryfikuj politykę firewalld i filtr ingress Dockera warstwy wspólnej (ISC-5)
	$(platform_guard)
	CLUSTER=$(PLATFORM) CLUSTER_CONFIG=$(PLATFORM_DIR)/platform.yml CLUSTER_INVENTORY=$(PLATFORM_DIR)/inventory.yml \
	  python3 tests/lab/probe-firewall.py

# Stan floty NIE jest dokumentem. Recznie wpisywany snapshot ogloszil kiedys
# jako aktywny stack, ktorego maszyn nie bylo od dwoch dni. Zamiar mieszka
# w `clusters/<nazwa>/` i `platform/<nazwa>/`, rzeczywistosc na hypervisorze,
# a historia w `docs/records/`. Ten cel zestawia pierwsze z drugim na zywo.
fleet-state:  ## Co naprawde zyje: maszyny w puli, definicje w repo, wspolne endpointy
	@: "$${PROXMOX_VE_API_TOKEN:?Ustaw PROXMOX_VE_API_TOKEN poza repozytorium}"
	python3 tests/lab/fleet-state.py

ARCHIFY ?= $(HOME)/.agents/skills/archify/bin/archify.mjs
INFRA_DIAGRAM_DIR ?= .archify/fleet

infra-diagram:  ## Generuj statyczną topologię floty i klastrów (Archify, bez połączeń do labu)
	python3 tools/infra-diagram.py --archify "$(ARCHIFY)" --output-dir "$(INFRA_DIAGRAM_DIR)"

platform-build:  ## Cala warstwa wspolna jednym poleceniem: validate→deploy→firewall→infra→proxysql→endpoint→monitoring→alerts→sonda
	$(platform_guard)
ifeq ($(maintenance_outer),yes)
	@$(platform_op) $(submake)
else
	$(MAKE) platform-validate PLATFORM=$(PLATFORM)
	$(MAKE) platform-deploy PLATFORM=$(PLATFORM)
	$(MAKE) platform-firewall PLATFORM=$(PLATFORM)
	@if [ "$(platform_environment)" = "production" ]; then \
	  echo "SKIP: production uses external PMM/SMTP/storage; no laboratory platform-infra"; \
	else $(MAKE) platform-infra PLATFORM=$(PLATFORM); fi
	$(MAKE) platform-proxysql PLATFORM=$(PLATFORM)
	$(MAKE) platform-endpoint PLATFORM=$(PLATFORM)
	$(MAKE) platform-monitoring PLATFORM=$(PLATFORM)
	@if [ "$(platform_environment)" = "production" ]; then \
	  echo "SKIP: external PMM backup belongs to its operator"; \
	else $(MAKE) platform-pmm-backup PLATFORM=$(PLATFORM); fi
	$(MAKE) platform-alerts PLATFORM=$(PLATFORM)
	$(MAKE) platform-firewall-verify PLATFORM=$(PLATFORM)
	$(MAKE) platform-verify PLATFORM=$(PLATFORM)
endif

cluster-build:  ## Caly klaster jednym poleceniem: validate→deploy→bootstrap→join→proxysql→monitoring→harden→warunkowe→bramka (CLUSTER+CONFIRM=yes)
	$(cluster_guard)
	@if [ "$(cluster_environment)" = "production" ]; then $(production_app_sql_probe_guard); fi
	@# Sprzezenie seed->backup i mapa krokow warunkowych zyja w
	@# tests/validation/gate-build.sh — Makefile zostaje orkiestracja.
	@tests/validation/gate-build.sh preflight "$(cluster_environment)" "$(backup_enabled)" "$(BUILD_SKIP)" "$(EXISTING_DATA)"
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (bootstrap tworzy nowy Primary Component)"; exit 1)
ifeq ($(maintenance_outer),yes)
	@$(cluster_op) $(submake)
else
	$(MAKE) cluster-validate
	$(MAKE) cluster-deploy
	$(MAKE) cluster-bootstrap ANSIBLE_OPTS="$(ANSIBLE_OPTS) -e bootstrap_skip_existing_primary=true"
	$(MAKE) cluster-join
	$(MAKE) cluster-proxysql
	$(MAKE) cluster-monitoring
	$(MAKE) cluster-harden
	@tests/validation/gate-build.sh steps "$(cluster_environment)" "$(BUILD_SKIP)"
	@if [ "$(cluster_environment)" = "production" ]; then \
	  $(MAKE) cluster-production-verify; \
	else $(MAKE) lab-post-build-gate; fi
endif

cluster-discover:  ## F0 Discovery — zbierz fakty z hostów (read-only)
	$(cluster_guard)
	ansible-playbook playbooks/f0_discovery.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

cluster-validate:  ## Waliduj konfigurację klastra (schema + invariants inventory + preflight)
	$(cluster_guard)
	python3 tests/validation/validate-cluster-schema.py clusters/$(CLUSTER)/cluster.yml clusters/schema/cluster.schema.json
	python3 tests/validation/validate-inventory.py clusters/$(CLUSTER)/inventory.yml clusters/$(CLUSTER)/cluster.yml --require-known-hosts
	@# Inwentarz i terraform nie moga sie rozejsc: galera-rebuild bierze liste
	@# wezlow z inwentarza, a infra-teardown sprzata wylacznie to, co widzi
	@# `terraform output`. Rozjezd = blad po CONFIRM albo wieczna sierota ZFS.
	python3 tests/validation/probe-inventory-tf-consistency.py
	python3 tests/validation/validate-lockfile.py --declaration clusters/$(CLUSTER)/cluster.yml
	ansible-playbook playbooks/f2_preflight.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

# Wyjscie z zakleszczenia opisanego w ISA 2026-09-08: host ma pakiety i datadir,
# ale nie ma `server.cnf`, wiec `f2_preflight` odmawia (nie da sie dowiesc
# tozsamosci bez ryzyka wipe), a `cluster-node-reset` nie wchodzi, bo wymaga
# zywego dawcy. Ten cel wypycha SAM plik tozsamosci — jeden otagowany task z
# site.yml, ta sama konfiguracja co pelny converge, zero bootstrapu i zero
# kasowania danych. Restart NIE nastepuje, ale NIE dlatego, ze tag pomija
# handlery — handlery MAJA tag `identity` i zostaja wywolane. Pomija je wlasny
# `when`: fakt `mariadb_active` rejestruje NIEotagowany task (site.yml:161),
# wiec przy `--tags identity` register zostaje niezdefiniowany, `default({}).rc`
# nie istnieje, `default(1)` daje 1 i warunek jest falszywy. Zmierzone:
# `RUNNING HANDLER ... skipping`. Po tym celu normalne `cluster-build` przechodzi.
cluster-config-identity:  ## Wypchnij sam server.cnf (odblokowuje preflight po utracie pliku tozsamosci)
	$(cluster_guard)
	@: "$${SST_PASSWORD:?Ustaw SST_PASSWORD poza repozytorium}"
	ansible-playbook playbooks/site.yml $(CLUSTER_RUN) --tags identity $(ANSIBLE_OPTS)

cluster-deploy:  ## F2+F3 — instaluj pakiety + konfiguruj (idempotentny converge)
	$(cluster_guard)
	@: "$${SST_PASSWORD:?Ustaw SST_PASSWORD poza repozytorium}"
ifeq ($(maintenance_outer),yes)
	@$(cluster_op) $(submake)
else
	ansible-playbook playbooks/f2_install.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)
	ansible-playbook playbooks/site.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)
	ansible-playbook playbooks/firewall.yml $(CLUSTER_RUN) -e firewall_target_hosts=galera:restore $(ANSIBLE_OPTS)
endif

cluster-firewall:  ## Wymuś minimalną politykę firewalld według roli hosta
	$(cluster_guard)
	ansible-playbook playbooks/firewall.yml $(CLUSTER_RUN) -e firewall_target_hosts=galera:restore $(ANSIBLE_OPTS)
# Jak wyzej: uruchamiaj przez ten cel (systemowy python3), nie recznie
# interpreterem z venv — inaczej sonda nie ma jak dosiegnac sieci laboratorium.
cluster-firewall-verify:  ## Zweryfikuj dokładną politykę firewalld najemcy (galera:restore)
	$(cluster_guard)
	CLUSTER_CONFIG=clusters/$(CLUSTER)/cluster.yml CLUSTER_INVENTORY=clusters/$(CLUSTER)/inventory.yml \
		python3 tests/lab/probe-firewall.py



cluster-bootstrap:  ## F4 — initial bootstrap (JEDEN węzeł, wymaga CONFIRM=yes)
	$(cluster_guard)
	@: "$${SST_PASSWORD:?Ustaw SST_PASSWORD poza repozytorium}"
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (bootstrap tworzy nowy Primary Component)"; exit 1)
	ansible-playbook playbooks/bootstrap.yml $(CLUSTER_RUN) -e confirm=yes $(ANSIBLE_OPTS)

cluster-health:  ## Weryfikuj cluster status (wsrep)
	$(cluster_guard)
	@echo "Galera status per node:"
	@ansible galera -i clusters/$(CLUSTER)/inventory.yml -m shell -a "mariadb --socket=/var/lib/mysql/mysql.sock -N -B -e \"SHOW STATUS WHERE Variable_name IN ('wsrep_cluster_status','wsrep_cluster_size','wsrep_connected','wsrep_ready','wsrep_local_state')\"" $(ANSIBLE_OPTS)

cluster-join:  ## F5 — dołącz węzły Galera do Primary Component (SST mariabackup)
	$(cluster_guard)
	@: "$${SST_PASSWORD:?Ustaw SST_PASSWORD poza repozytorium}"
	ansible-playbook playbooks/f5_join.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

lab-galera-verify:  ## Zweryfikuj zdrowie klastra Galera (ISC-7/8/9/10/14/16)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-galera-cluster.py

cluster-proxysql:  ## F7 — skonfiguruj ProxySQL (mysql_galera_hostgroups)
	$(cluster_guard)
	@: "$${PROXYSQL_ADMIN_PASSWORD:?Ustaw PROXYSQL_ADMIN_PASSWORD poza repozytorium}"
	@: "$${PROXYSQL_MONITOR_PASSWORD:?Ustaw PROXYSQL_MONITOR_PASSWORD poza repozytorium}"
	@: "$${APP_DB_PASSWORD:?Ustaw APP_DB_PASSWORD poza repozytorium}"
	ansible-playbook playbooks/f7_proxysql.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

lab-proxysql-verify:  ## Zweryfikuj routing ProxySQL (ISC-18/19/20/21/22/23)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-proxysql.py

# `cluster-endpoint` USUNIETY 2026-08-21. VIP warstwy wspolnej (.122 xenonv8,
# .149 xenonv9 — platform/<nazwa>/platform.yml) nalezy do warstwy wspolnej,
# a ten cel pozwalal dowolnemu najemcy odpalic Keepalived na cudzej parze —
# na zywej parze wyjdzie to jako `changed=0`, ale bramki nie bylo zadnej.
# Zastapiony przez `make platform-endpoint`; f8_keepalived.yml odrzuca teraz
# definicje klastra asercja fail-closed.

lab-endpoint-verify:  ## Zweryfikuj endpoint VIP ProxySQL (ISC-24/26)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-endpoint.py

lab-failover-test:  ## F9 — test failover writera (ISC-27/28, lab-only, destrukcyjny)
	$(cluster_guard)
	@: "$${APP_DB_PASSWORD:?Ustaw APP_DB_PASSWORD poza repozytorium}"
	$(TARGET_ENV) $(cluster_op) tests/lab/chaos-failover.py

# Utrata CALEJ maszyny (sysrq b), nie tylko procesu bazy. Inna sciezka awarii:
# maszyna znika bez zamkniecia gniazd, a po restarcie wraca i dolacza przez IST.
# Zmierzone na newclaude8-r9, workload z tests/lab/workload-numbered.sh:
#   soft (SIGKILL mariadbd) : przerwa 6.0-6.2 s
#   hard (sysrq, maszyna)   : przerwa 0.0-0.1 s   (3 przebiegi, powtarzalne)
# Wbrew intuicji twarda utrata maszyny jest tu MNIEJ odczuwalna dla klienta niz
# zabicie samego procesu; mechanizmu nie zweryfikowano, wiec zadnej teorii tutaj.
# Wartosc tego celu nie lezy w dlugosci przerwy, tylko w pokryciu sciezki, ktorej
# soft nie dotyka: zero utraconych transakcji przy zniknieciu maszyny i powrot
# wezla po crashu (rejoin). Oddzielny pomiar recznym generatorem po TLS przez VIP
# dal 15.8 s — inna konfiguracja klienta daje inny wynik, nie porownuj wprost.

lab-failover-hard-test:  ## F9 — failover przy TWARDEJ utracie maszyny (sysrq, lab-only, destrukcyjny)
	$(cluster_guard)
	@: "$${APP_DB_PASSWORD:?Ustaw APP_DB_PASSWORD poza repozytorium}"
	$(TARGET_ENV) FAILOVER_MODE=hard $(cluster_op) tests/lab/chaos-failover.py

# Rotacja materialu TLS bez przestoju, wg galera-security/reloading-tls-
# certificates-without-downtime.md: atomowa podmiana plikow + FLUSH SSL per wezel
# (przeladowuje kontekst serwera ORAZ providera wsrep) + dowod, ze wezel serwuje
# juz nowy certyfikat. Zadnego restartu i zadnego okna serwisowego.
# Zmiana SCIEZEK do certow to inna operacja — idzie przez server.cnf i cluster-deploy.
cluster-tls-rotate:  ## Rotuj certyfikaty TLS Galery bez przestoju (FLUSH SSL, serial:1)
	$(cluster_guard)
	ansible-playbook playbooks/tls_rotate.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

# Host aplikacyjny: nalezy do warstwy wspolnej, wiec przezywa
# przebudowy klastrow. `cluster-app-host` instaluje na nim klienta w wersji z
# lockfile'a JEGO platformy i rozprowadza CA testowanego klastra.
cluster-app-host:  ## Przygotuj host aplikacyjny (klient + CA klastra) dla grupy `app`
	$(cluster_guard)
	ansible-playbook playbooks/app_host.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

cluster-app-sql-probe:  ## Wdróż lub usuń sondę SQL per klaster (monitoring.app_sql_probe)
	$(cluster_guard)
	@case "$(app_sql_probe_declared)" in \
	  false) echo "SKIP: brak monitoring.app_sql_probe w clusters/$(CLUSTER)/cluster.yml"; exit 0 ;; \
	  true) ;; \
	  *) echo "ERROR: nie moge odczytac monitoring.app_sql_probe z clusters/$(CLUSTER)/cluster.yml" >&2; exit 1 ;; \
	esac; \
	: "$${PMM_ADMIN_PASSWORD:?Ustaw PMM_ADMIN_PASSWORD poza repozytorium}"; \
	ansible-playbook playbooks/f11_app_sql_probe.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

# Pełny kontrakt aplikacyjny z hosta app: zapis i odczyt po ścieżce TLS.
# Do ciągłego, niedestrukcyjnego pomiaru służy cluster-app-sql-probe.
lab-app-verify:  ## Zweryfikuj kontrakt aplikacyjny z hosta `app` (TLS, read-your-writes, transakcje, jeden writer)
	$(cluster_guard)
	@: "$${APP_DB_PASSWORD:?Ustaw APP_DB_PASSWORD poza repozytorium}"
	$(TARGET_ENV) APP_DB_PASSWORD="$${APP_DB_PASSWORD}" tests/lab/probe-app-conformance.py

# Pomiar Z HOSTA APLIKACYJNEGO, nie z wezla klastra: wczesniejsze benchmarki
# szly z hosta `restore`, ktory dzieli CPU i siec z warstwa bazodanowa.
lab-app-bench:  ## Zmierz direct vs VIP z hosta `app` (plaintext tylko bez require_secure_transport)
	$(cluster_guard)
	@: "$${APP_DB_PASSWORD:?Ustaw APP_DB_PASSWORD poza repozytorium}"
	$(TARGET_ENV) APP_DB_PASSWORD="$${APP_DB_PASSWORD}" tests/lab/bench-app.py

# Sondy stanu ustalonego mowia, ze wszystko dziala, dopoki wszystko dziala.
# Ta sprawdza, co aplikacja widzi przy utracie kworum: czy zapis zostaje
# odrzucony (bezpieczenstwo) i czy blad da sie odroznic od awarii sieci.
lab-app-degradation-test:  ## P2 quorum loss (destrukcyjny, wymaga CLUSTER i CONFIRM=yes)
	$(cluster_guard)
	@: "$${APP_DB_PASSWORD:?Ustaw APP_DB_PASSWORD poza repozytorium}"
	@: "$${QUORUM_RUN_ID:?Ustaw unikalny QUORUM_RUN_ID (32 hex)}"
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (SIGKILL na wezlach $(CLUSTER))"; exit 1)
	$(TARGET_ENV) APP_DB_PASSWORD="$${APP_DB_PASSWORD}" \
	  QUORUM_RUN_ID="$${QUORUM_RUN_ID}" \
	  CONFIRM="$${CONFIRM}" \
	  APP_QUORUM_ERROR_CONTRACT="$${APP_QUORUM_ERROR_CONTRACT:-degraded}" \
	  $(cluster_op) tests/lab/chaos-app-degradation.py

# Caly pozostaly chaos celuje w Galere. Ta sprawdza WARSTWE POSREDNIA — ta, przez
# ktora aplikacja faktycznie chodzi. Tryb `service` (domyslny) zabija sam proces
# ProxySQL i zostawia keepalived przy zyciu: VRRP nie widzi wtedy nic, wiec VIP
# moze zabrac WYLACZNIE vrrp_script chk_proxysql. Tryb `node` gasi cala maszyne
# przez API Proxmoksa i sprawdza klasyczny VRRP.
lab-proxysql-failover-test:  ## Awaria wezla ProxySQL — przelaczenie VIP, ciaglosc, brak utraty (lab-only)
	$(cluster_guard)
	@: "$${APP_DB_PASSWORD:?Ustaw APP_DB_PASSWORD poza repozytorium}"
	$(TARGET_ENV) APP_DB_PASSWORD="$${APP_DB_PASSWORD}" \
	  PROXYSQL_FAILOVER_MODE="$${PROXYSQL_FAILOVER_MODE:-service}" \
	  PROXYSQL_VMIDS="$${PROXYSQL_VMIDS:-}" \
	  PROXMOX_VE_API_TOKEN="$${PROXMOX_VE_API_TOKEN:-}" \
	  $(cluster_op) tests/lab/chaos-proxysql-failover.py

lab-split-brain-test:  ## F9 — test split-brain / partycji sieci (ISC-30, lab-only, destrukcyjny)
	$(cluster_guard)
	$(TARGET_ENV) $(cluster_op) tests/lab/chaos-split-brain.py

verify-no-mass-restart:  ## F9 — statyczny guard: brak masowego restartu Galery (ISC-31)
	python3 tests/validation/probe-no-mass-restart.py

verify-no-double-bootstrap:  ## F13 — statyczny guard: brak dwóch niezależnych Primary (ISC-65)
	python3 tests/validation/probe-no-double-bootstrap.py
verify-zero-hardcode:  ## F14 — statyczny guard: brak hardkodowanych danych klastra (ISC-58/59)
	python3 tests/validation/probe-zero-hardcode.py

verify-no-conditional-env:  ## Statyczny guard: play-level environment bez warunkowej konfiguracji backupu
	python3 tests/validation/probe-no-conditional-env.py --selftest
	python3 tests/validation/probe-no-conditional-env.py

verify-proxysql-tenancy:  ## Statyczny guard: klastry na wspólnym ProxySQL mają rozłączne hostgroupy i app_user
	python3 tests/validation/probe-proxysql-tenancy.py --self-test
	python3 tests/validation/probe-proxysql-tenancy.py

verify-inventory-tf:  ## Statyczny guard: hosty z grup TF istnieja w mapie `vms` wlasciwego roota
	python3 tests/validation/probe-inventory-tf-consistency.py --self-test
	python3 tests/validation/probe-inventory-tf-consistency.py

# Katalog w roles/ bez tasks/main.yml jest dla Ansible poprawna, PUSTA rola:
# `roles: mariadb_install` konczy sie rc=0 i zerem zadan. Ta sonda nie pozwala
# zamienic literowki w nazwie roli w cicha zgode.
verify-role-contract:  ## Statyczny guard: katalog w roles/ to rola albo assety, nigdy cicha atrapa
	python3 tests/validation/probe-role-contract.py

# Adres hypervisora bierze sie z PROXMOX_VE_ENDPOINT, wiec ta czesc dziala tylko
# lokalnie; kolizje miedzy klastrami i z VIP-em sa sprawdzane zawsze, takze w CI.
verify-address-collision:  ## Statyczny guard: adresy wezlow nie kolidują z hypervisorem, innym klastrem ani VIP-em
	python3 tests/validation/probe-address-collision.py

verify-lockfiles:  ## Statyczny guard: zgodność lockfile'i (ISC-63, dual-platform, rocky_linux_major)
	python3 tests/validation/validate-lockfile.py

verify-no-secrets-leak:  ## Statyczny guard: brak sekretów w repo i argv procesów
	bash tests/validation/probe-no-secrets-leak.sh

# CI ma ten krok od dawna, lokalnie go nie bylo - martwy import w tescie
# przechodzil przez pelny `unittest discover` i padal dopiero po pushu.
# Wersja przypieta identycznie jak w .github/workflows/ci.yml.
verify-dead-code:  ## Statyczny guard: martwe importy, nieuzywane zmienne, puste f-stringi (pyflakes)
	python3 -m pyflakes tests roles/galera_backup/filter_plugins roles/galera_backup/files/galera_backup

# CI odpala ten krok z jawnym ANSIBLE_INVENTORY, bo `ansible.cfg` jest celowo
# fail-closed (domyslne inventory usuniete). Bez tej zmiennej `ansible-lint`
# konczy sie seria `internal-error: No inventory was parsed` — wyglada jak
# awaria srodowiska, a jest brakiem jednej zmiennej; wlasnie tak zostalo to
# dwa razy zdiagnozowane blednie. Wersja identyczna jak w
# .github/workflows/ci.yml (job `lint`, profil `production`).
lint:  ## Statyczna bramka jak w CI: ansible-lint na profilu produkcyjnym
	ANSIBLE_INVENTORY=clusters/example-cluster/inventory.yml ansible-lint playbooks roles

verify-no-state-latest:  ## Guard ISC-63/P1-A: brak latest, mutowalnych RPM URL i disable_gpg_check
	bash tests/validation/probe-no-state-latest.sh

# `node`, nie `deno`: CI ma node w obrazie, deno wymagaloby dodatkowego kroku.
# Node >= 22.18 zdejmuje typy sam, wiec plik .ts idzie bez transpilacji.
verify-docs-fetch-hook:  ## Statyczny guard: hook blokujacy scraping dokumentacji przez curl
	node tests/validation/probe-docs-fetch-hook.ts

cluster-backup-configure:  ## F10 — skonfiguruj runner, minio identity i cron dla klastra (gdy backup.enabled)
	$(cluster_guard)
	@if [ "$(backup_enabled)" != "true" ]; then $(backup_skip_note); exit 0; fi; \
	set -e; \
	ansible-playbook playbooks/f10_backup.yml $(CLUSTER_RUN) -e galera_backup_action=configure $(ANSIBLE_OPTS)

cluster-backup:  ## F10 — backup → destination storage via galera-backup runner (gdy backup.enabled)
	$(cluster_guard)
	@if [ "$(backup_enabled)" != "true" ]; then $(backup_skip_note); exit 0; fi; \
	set -e; \
	ansible-playbook playbooks/f10_backup.yml $(CLUSTER_RUN) -e galera_backup_action=run $(ANSIBLE_OPTS)

lab-seed-smoke:  ## LAB — zasiej minimalne dane user-space, bez których drill restore pada
	$(cluster_guard)
	ansible-playbook playbooks/lab_seed_smoke.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

# Osobny cel, NIE rozszerzenie smoke: smoke ma byc minimalny i taki zostaje.
# Ten zasiewa ZNANA liczbe wierszy (SEED_ROWS, domyslnie 1000), zeby raport
# drilla „N rows verified" porownywal sie z liczba ZADANA, a nie z resztkami po
# sondach. Powod w ISA 2026-09-08: drill chwalil sie „5 rows verified" na danych,
# ktorych nikt nie deklarowal. Idempotentny: dosiewa tylko brakujace wiersze.
lab-seed-dataset:  ## LAB — zasiej ZNANA liczbe wierszy dla weryfikacji odtworzenia (SEED_ROWS=1000)
	$(cluster_guard)
	SEED_ROWS="$${SEED_ROWS:-1000}" ansible-playbook playbooks/lab_seed_dataset.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

cluster-restore-drill:  ## F10 — restore drill na czysty host + integralność (CONFIRM=yes, gdy backup.enabled)
	$(cluster_guard)
	@if [ "$(backup_enabled)" != "true" ]; then $(backup_skip_note); exit 0; fi; \
	test "$(CONFIRM)" = "yes" || { echo "Wymaga CONFIRM=yes (drill kasuje datadir hosta grupy restore)" >&2; exit 1; }; \
	set -e; \
	ansible-playbook playbooks/f10_restore.yml $(CLUSTER_RUN) -e restore_confirm=yes $(ANSIBLE_OPTS)

lab-backup-verify:  ## F10 — zweryfikuj backup w S3 (ISC-32/33/34/35)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-backup.py

lab-restore-verify:  ## F10 — zweryfikuj stan restore drill (ISC-36/37)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-restore.py

lab-backup-impact:  ## F10 — backup pod obciążeniem nie degraduje writera (ISC-39, lab-only)
	$(cluster_guard)
	@: "$${APP_DB_PASSWORD:?Ustaw APP_DB_PASSWORD poza repozytorium}"
	$(TARGET_ENV) $(cluster_op) tests/lab/backup-impact.py

cluster-harden:  ## F6 — hardening MariaDB: usuń anon/test, root localhost-only, least privilege
	$(cluster_guard)
	ansible-playbook playbooks/f6_hardening.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

lab-hardening-verify:  ## Zweryfikuj hardening MariaDB (ISC-40/41/42)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-hardening.py

lab-selinux-verify:  ## Zweryfikuj SELinux Enforcing na hostach klastra (ISC-4)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-selinux.py

# ISC-44 wariant "wygasly": stawia JEDNORAZOWY serwer na hoscie grupy `restore`
# i sprzata po sobie. Nie dotyka certyfikatow klastra — dlatego celowo NIE jest
# w `lab-post-build-gate`: bramka po budowie ma byc szybka i bezstanowa, a ten
# pomiar tworzy i kasuje instancje bazy.
lab-tls-expired-verify:  ## Zweryfikuj odrzucenie WYGASLEGO certyfikatu serwera (ISC-44)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-tls-expired-cert.py

# ISC-22 jest kryterium DEKLARACJI, nie kodu: mierzy sie tylko tam, gdzie
# `administration_cidrs` faktycznie odroznia stacje administracyjne od sieci
# aplikacyjnej. Na plaskiej podsieci sonda konczy sie UNDETERMINED (exit 2)
# i nazywa przyczyne. Dlatego celowo NIE wchodzi do `lab-post-build-gate`:
# bramka po budowie ma padac na awariach, nie na wyborze adresacji, ktorego
# repozytorium nie kontroluje.
lab-admin-isolation-verify:  ## Zweryfikuj izolacje portu admina ProxySQL od sieci aplikacyjnej (ISC-22)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-admin-isolation.py

# Najemca rejestruje WYLACZNIE wlasne wezly. Eksportery ProxySQL (fcp1/fcp2)
# rejestruje `make platform-monitoring` — nalezą do warstwy wspolnej, a gdy
# robil to najemca, deregistracja tego klastra zabierala monitoring calej pary.
# Z tego samego powodu znika stad straznik PROXYSQL_ADMIN_PASSWORD: zadny
# z pozostalych krokow nie laczy sie juz z portem admina ProxySQL.
cluster-monitoring:  ## F11 — zarejestruj hosty i usługi w natywnym PMM Inventory (gdy monitoring.enabled)
	$(cluster_guard)
	@if [ "$(monitoring_enabled)" != "true" ]; then $(monitoring_skip_note); exit 0; fi; \
	set -e; \
	: "$${PMM_ADMIN_PASSWORD:?Ustaw PMM_ADMIN_PASSWORD poza repozytorium}"; \
	: "$${PMM_MONITOR_PASSWORD:?Ustaw PMM_MONITOR_PASSWORD poza repozytorium}"; \
	if [ "$(maintenance_outer)" = yes ]; then exec $(cluster_op) $(submake); fi; \
	ansible-playbook playbooks/f11_node_exporter.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS); \
	ansible-playbook playbooks/f11_pmm_agent.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS); \
	ansible-playbook playbooks/f11_pmm_client.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS); \
	ansible-playbook playbooks/f11_freshness.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS); \
	ansible-playbook playbooks/f11_log_lifecycle.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

cluster-monitoring-refresh:  ## F11 — odśwież metryki świeżości (po backup/restore)
	$(cluster_guard)
	@if [ "$(monitoring_enabled)" != "true" ]; then $(monitoring_skip_note); exit 0; fi; \
	ansible-playbook playbooks/f11_freshness.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

lab-monitoring-verify:  ## Zweryfikuj natywne PMM Inventory i metryki laboratorium
	$(cluster_guard)
	@: "$${PMM_ADMIN_PASSWORD:?Ustaw PMM_ADMIN_PASSWORD poza repozytorium}"
	$(TARGET_ENV) PMM_ADMIN_PASSWORD="$${PMM_ADMIN_PASSWORD}" tests/lab/probe-pmm-native.py


cluster-rolling-restart:  ## F12 — rolling restart Galera serial:1 + brama zdrowia (ISC-50/51)
	$(cluster_guard)
	@: "$${PROXYSQL_ADMIN_PASSWORD:?Ustaw PROXYSQL_ADMIN_PASSWORD poza repozytorium}"
	ansible-playbook playbooks/f12_rolling_restart.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

lab-rolling-restart-verify:  ## F12 — zweryfikuj rolling restart (ISC-50/51)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-rolling-restart.py


# Cold recovery CALEGO klastra Galera (planowane okno / pelna awaria), w odroznieniu
# od cluster-rolling-restart (zywy klaster, wezel po wezle). Kontrakt bezpieczenstwa:
#   1. CLUSTER+CONFIRM=yes (cold recovery zatrzymuje caly klaster).
#   2. playbooks/cluster_recover.yml: odczytuje stan WSZYSTKICH wezlow — przy zywym
#      Primary Component konczy procedure (to scenariusz rolling-restart, ISC-65),
#      zatrzymuje Galere SERIALNIE (czyste zamkniecie zapisuje ostateczny seqno
#      do grastate.dat) i wybiera wezel bootstrap JAWNIE: jawny BOOTSTRAP_NODE,
#      wezel z safe_to_bootstrap=1, albo unikalny najwyzszy seqno. Przy remisie
#      STAJE zamiast zgadywac — wtedy: make cluster-recover ... BOOTSTRAP_NODE=<wezel>.
#   3. Bootstrapu NIE dublujemy: wybrany wezel idzie do kanonicznego
#      playbooks/bootstrap.yml przez istniejacy cel cluster-bootstrap z parametrami
#      bootstrap_node + bootstrap_confirm_all_down=true, potem join z brama zdrowia.
#
# Wezel wybrany przez playbooks/cluster_recover.yml. Plik stanu jest artefaktem
# JEDNEGO przebiegu, nie pamiecia ostatniego sukcesu: cel usuwa poprzedni plik,
# generuje run_id, playbook zapisuje JSON {run_id, generated_at, node}, a
# verifier porownuje run_id i czlonkostwo node w grupie galera. Samo `test -s`
# przepuszczalo stary wybor, gdy Ansible zwrocil rc=0 bez wykonania play.
RECOVER_STATE_FILE = $(CURDIR)/clusters/$(CLUSTER)/recover-bootstrap-node
RECOVER_NODE_FILE = $(RECOVER_STATE_FILE).validated
cluster-recover: RECOVER_RUN_ID := $(shell python3 -c 'import uuid; print(uuid.uuid4())')
cluster-recover:  ## Cold recovery Galera: serialny stop + bezpieczny bootstrap + join (CLUSTER+CONFIRM=yes; BOOTSTRAP_NODE przy remisie)
	$(cluster_guard)
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (cold recovery zatrzymuje caly klaster)"; exit 1)
	@: "$${SST_PASSWORD:?Ustaw SST_PASSWORD poza repozytorium}"
ifeq ($(maintenance_outer),yes)
	@$(cluster_op) $(submake)
else
	@rm -f "$(RECOVER_STATE_FILE)" "$(RECOVER_NODE_FILE)" "$(RECOVER_NODE_FILE).tmp"
	ansible-playbook playbooks/cluster_recover.yml $(CLUSTER_RUN) -e confirm=yes -e recover_state_file="$(RECOVER_STATE_FILE)" -e recover_run_id="$(RECOVER_RUN_ID)" $(if $(BOOTSTRAP_NODE),-e recover_bootstrap_node=$(BOOTSTRAP_NODE)) $(ANSIBLE_OPTS)
	@python3 tests/validation/verify-recovery-state.py "$(RECOVER_STATE_FILE)" "$(RECOVER_RUN_ID)" "clusters/$(CLUSTER)/inventory.yml" > "$(RECOVER_NODE_FILE).tmp"
	@mv "$(RECOVER_NODE_FILE).tmp" "$(RECOVER_NODE_FILE)"
	@echo "Bootstrap po recovery: $$(cat "$(RECOVER_NODE_FILE)") (kanoniczny playbooks/bootstrap.yml)"
	$(MAKE) cluster-bootstrap ANSIBLE_OPTS="$(ANSIBLE_OPTS) -e bootstrap_node=$$(cat "$(RECOVER_NODE_FILE)") -e bootstrap_confirm_all_down=true"
	$(MAKE) cluster-join ANSIBLE_OPTS="$(ANSIBLE_OPTS) -e join_bootstrap_node=$$(cat "$(RECOVER_NODE_FILE)")"
	$(MAKE) cluster-health
endif

cluster-upgrade-plan:  ## F12 — wygeneruj read-only plan major upgrade (ISC-53/54/56)
	$(cluster_guard)
	ansible-playbook playbooks/f12_upgrade_plan.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

cluster-upgrade-node:  ## F12 — rolling upgrade pojedynczego węzła (CLUSTER=<klaster> target_node=<wezel> old_mariadb_version=<wersja>)
	$(cluster_guard)
	@test -n "$(target_node)" || { echo "ERROR: Ustaw target_node=<wezel> (np. make cluster-upgrade-node CLUSTER=<klaster> target_node=<wezel> old_mariadb_version=<wersja>)" >&2; exit 1; }
	@test "$(target_node)" != "galera[0]" || { echo "ERROR: target_node nie moze byc wzorcem grupowym" >&2; exit 1; }
	@python3 -c "import yaml,sys; inv=yaml.safe_load(open('clusters/$(CLUSTER)/inventory.yml')) or {}; nodes=list(((inv.get('all',{}).get('children',{}).get('galera',{}).get('hosts')) or {}).keys()); sys.exit(0 if sys.argv[1] in nodes else 1)" "$(target_node)" || { echo "ERROR: target_node '$(target_node)' nie jest węzłem grupy galera w clusters/$(CLUSTER)/inventory.yml" >&2; exit 1; }
	@test -n "$(old_mariadb_version)" || { echo "ERROR: Ustaw old_mariadb_version=<wersja zainstalowana na węźle> (rpm -q MariaDB-server; playbook sprawdza ja przed drainem)" >&2; exit 1; }
	ansible-playbook playbooks/cluster_upgrade_node.yml $(CLUSTER_RUN) -e target_node=$(target_node) -e old_mariadb_version=$(old_mariadb_version) $(ANSIBLE_OPTS)

lab-upgrade-plan-verify:  ## F12 — zweryfikuj plan major upgrade (ISC-53/54/56)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-upgrade-plan.py

cluster-patch:  ## F12 — rolling patch z canary + brama zdrowia (ISC-52/55/57)
	$(cluster_guard)
	@: "$${PROXYSQL_ADMIN_PASSWORD:?Ustaw PROXYSQL_ADMIN_PASSWORD poza repozytorium}"
	ansible-playbook playbooks/f12_patch.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

lab-patch-verify:  ## F12 — zweryfikuj wzorzec canary patch (ISC-52/55/57)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-patch.py

cluster-drift:  ## F13 — read-only raport dryfu konfiguracji (ISC-21)
	$(cluster_guard)
	@: "$${PROXYSQL_ADMIN_PASSWORD:?Ustaw PROXYSQL_ADMIN_PASSWORD poza repozytorium}"
	ansible-playbook playbooks/f13_drift.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

lab-drift-verify:  ## F13 — zweryfikuj drift detection (ISC-21)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-drift.py

cluster-remove-node-plan:  ## F13 — read-only plan usunięcia węzła Galera (wymaga NODE=<nazwa_wezla>)
	$(cluster_guard)
	@: "$${PROXYSQL_ADMIN_PASSWORD:?Ustaw PROXYSQL_ADMIN_PASSWORD poza repozytorium}"
	@test -n "$(NODE)" || (echo "Ustaw NODE=<nazwa_wezla> (np. make cluster-remove-node-plan NODE=grg2)"; exit 1)
	ansible-playbook playbooks/f13_remove_node_plan.yml $(CLUSTER_RUN) -e node=$(NODE) $(ANSIBLE_OPTS)

cluster-remove-node:  ## F13 — usuń węzeł Galera (confirm-gated, wymaga NODE=<nazwa_wezla> CONFIRM=yes)
	$(cluster_guard)
	@: "$${PMM_ADMIN_PASSWORD:?Ustaw PMM_ADMIN_PASSWORD poza repozytorium}"
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (destrukcyjne)"; exit 1)
	@test -n "$(NODE)" || (echo "Ustaw NODE=<nazwa_wezla>"; exit 1)
	ansible-playbook playbooks/f13_remove_node.yml $(CLUSTER_RUN) -e node=$(NODE) -e confirm=yes $(ANSIBLE_OPTS)

# Powrot po nieudanym buildzie BEZ kasowania maszyny: `cluster-build` odmawia
# hostowi z datadirem bez tozsamosci (slusznie — nie zgaduje, czyj jest), a do
# 2026-09-08 jedynym wyjsciem byl `infra-teardown`. Ten cel kasuje DANE jednego
# wezla i tylko wtedy, gdy inny wezel klastra jest zsynchronizowanym Primary.
cluster-node-reset:  ## Skasuj datadir jednego wezla po nieudanym buildzie i pozwol mu wrocic przez SST (NODE= CONFIRM=yes)
	$(cluster_guard)
	@test "$(CONFIRM)" = "yes" || (echo "Wymaga CONFIRM=yes (kasuje datadir wezla $(NODE))"; exit 1)
	@test -n "$(NODE)" || (echo "Ustaw NODE=<nazwa_wezla>"; exit 1)
	ansible-playbook playbooks/node_reset.yml $(CLUSTER_RUN) -e node=$(NODE) -e confirm=yes $(ANSIBLE_OPTS)

# Druga polowa powrotu, zmierzona 2026-09-08: `cluster-deploy` NIE przejdzie,
# dopoki resetowany wezel nie wroci (brama zdrowia zada `size` rownego liczbie
# wezlow na SASIADACH), a `f5_join` pomija `groups['galera'][0]` jako wezel
# zasiewajacy — czyli dokladnie ten host, gdy to on padl. Ten cel konwerguje
# tylko resetowany wezel i wskazuje SST zywego dawce.
galera_rejoin_donor = $(shell python3 -c "import yaml; h=list((yaml.safe_load(open('clusters/$(CLUSTER)/inventory.yml'))['all']['children'].get('galera') or {}).get('hosts', {})); print(next((n for n in h if n != '$(NODE)'), ''))" 2>/dev/null)
cluster-node-rejoin:  ## Skonfiguruj i dolacz JEDEN wezel po resecie (SST od zywego dawcy; NODE=)
	$(cluster_guard)
	@: "$${SST_PASSWORD:?Ustaw SST_PASSWORD poza repozytorium}"
	@test -n "$(NODE)" || (echo "Ustaw NODE=<nazwa_wezla>"; exit 1)
	@test -n "$(galera_rejoin_donor)" || (echo "ERROR: brak innego wezla galera w clusters/$(CLUSTER)/inventory.yml — nie ma dawcy SST" >&2; exit 1)
ifeq ($(maintenance_outer),yes)
	@$(cluster_op) $(submake)
else
	ansible-playbook playbooks/site.yml $(CLUSTER_RUN) --limit $(NODE) $(ANSIBLE_OPTS)
	ansible-playbook playbooks/f5_join.yml $(CLUSTER_RUN) --limit $(NODE) -e join_bootstrap_node=$(galera_rejoin_donor) $(ANSIBLE_OPTS)
endif

cluster-alerts:  ## F15 — reguly alertowe ISC-47 (gdy monitoring.enabled)
	$(cluster_guard)
	@if [ "$(monitoring_enabled)" != "true" ]; then $(monitoring_skip_note); exit 0; fi; \
	: "$${PMM_ADMIN_PASSWORD:?Ustaw PMM_ADMIN_PASSWORD poza repozytorium}"; \
	ansible-playbook playbooks/f15_alerts.yml $(CLUSTER_RUN) $(ANSIBLE_OPTS)

lab-gcache-verify:  ## F0/ISC-68 — zmierz write rate + weryfikuj gcache.size (IST window)
	$(cluster_guard)
	$(TARGET_ENV) tests/lab/probe-gcache.py

# Production readiness is read-only: no second converge, app DDL, drill or load.
.PHONY: cluster-production-verify
cluster-production-verify:  ## Produkcyjna bramka stanu: SQL przez VIP, TLS, Galera, backup, PMM; bez mutacji pomiarowych
	$(cluster_guard)
	@test "$(cluster_environment)" = "production" || { echo "ERROR: ten cel wymaga environment: production" >&2; exit 1; }
	@$(production_app_sql_probe_guard)
	@: "$${PMM_ADMIN_PASSWORD:?Ustaw PMM_ADMIN_PASSWORD poza repozytorium}"
	python3 tests/validation/validate-cluster-schema.py clusters/$(CLUSTER)/cluster.yml clusters/schema/cluster.schema.json
	$(TARGET_ENV) tests/lab/probe-galera-cluster.py
	$(TARGET_ENV) tests/lab/probe-proxysql.py
	$(TARGET_ENV) tests/lab/probe-endpoint.py
	$(TARGET_ENV) tests/lab/probe-hardening.py
	$(TARGET_ENV) tests/lab/probe-selinux.py
	$(TARGET_ENV) tests/lab/probe-firewall.py
	$(TARGET_ENV) tests/lab/probe-backup.py
	CLUSTER=$(CLUSTER) CLUSTER_CONFIG=clusters/$(CLUSTER)/cluster.yml CLUSTER_INVENTORY=clusters/$(CLUSTER)/inventory.yml \
	  PMM_ADMIN_PASSWORD="$${PMM_ADMIN_PASSWORD}" tests/lab/probe-pmm-native.py
	@echo "PASS: production readiness measured, including application SQL via VIP; restore drills, failure tests and capacity are separate evidence"

# Jedno polecenie po zbudowaniu klastra: wszystkie sondy STANU USTALONEGO.
# Kazda sonda jest fail-closed (tests/lab/_probe_common.py): brak odpowiedzi
# hosta to UNDETERMINED (exit 2), nie zielone "wszystko OK". Pierwszy niezerowy
# kod konczy bramke — nie ma sensu mierzyc dalej na klastrze, ktory nie
# przeszedl kontraktu.
lab-post-build-gate:  ## Bramka po budowie: wszystkie sondy stanu ustalonego, fail-closed
	$(cluster_guard)
	@test "$(cluster_environment)" != "production" || { echo "REFUSED: laboratory gate mutates data and generates load; use cluster-production-verify" >&2; exit 1; }
	@# Straznicy sekretow PRZED sondami: brak zmiennej wychodzil dopiero w 13. sondzie,
	@# po kilkunastu minutach pracy calej bramki. Kazdy sekret uzywany nizej jest
	@# sprawdzany tutaj, nawet jesli jego sonda stoi na koncu listy.
	@: "$${APP_DB_PASSWORD:?Ustaw APP_DB_PASSWORD poza repozytorium}"
	@: "$${PMM_ADMIN_PASSWORD:?Ustaw PMM_ADMIN_PASSWORD poza repozytorium}"
	@# PIERWSZA, nie ostatnia: uruchamia converge po raz drugi, wiec wszystkie
	@# sondy ponizej mierza stan JUZ PO nim. Odwrotna kolejnosc dawalaby zielone
	@# swiatlo stanowi, ktorego nikt potem nie sprawdzil. CoP stawia ten warunek
	@# bezwarunkowo, a repo mialo tu dziure mimo 501 testow jednostkowych.
ifeq ($(maintenance_outer),yes)
	@$(cluster_op) $(submake)
else
	$(TARGET_ENV) tests/lab/probe-idempotence.py
	$(TARGET_ENV) tests/lab/probe-galera-cluster.py
	$(TARGET_ENV) tests/lab/probe-proxysql.py
	$(TARGET_ENV) tests/lab/probe-endpoint.py
	$(TARGET_ENV) tests/lab/probe-hardening.py
	$(TARGET_ENV) tests/lab/probe-selinux.py
	$(TARGET_ENV) APP_DB_PASSWORD="$${APP_DB_PASSWORD}" tests/lab/probe-app-conformance.py
	$(TARGET_ENV) tests/lab/probe-backup.py
	$(TARGET_ENV) tests/lab/probe-restore.py
	$(TARGET_ENV) tests/lab/probe-rolling-restart.py
	$(TARGET_ENV) tests/lab/probe-upgrade-plan.py
	$(TARGET_ENV) tests/lab/probe-patch.py
	$(TARGET_ENV) tests/lab/probe-drift.py
	$(TARGET_ENV) PMM_ADMIN_PASSWORD="$${PMM_ADMIN_PASSWORD}" tests/lab/probe-pmm-native.py
# UWAGA 2026-09-15: komentarz z 2026-09-08 („512M < ~3,7G wymagane, cała brama
# kończy się RC=2") jest HISTORYCZNY — opisuje stan sprzed podniesienia gcache.
# [ROZSTRZYGNIĘTE 2026-09-20 — decyzja operatora ponizej; brzmienie „NIEROZSTRZYGNIETE"
# zachowane w historii commita, bo opisuje stan, w ktorym zapadala decyzja]
# STAN POMIARU NA v17 (oba najemcy mają gcache_size=4G = 4096M na 3/3):
# TA SAMA sonda na TYCH SAMYCH węzłach dała wymagania od 2211M do 6023M —
# cassiopeiav17-r9: 3346M / 4182M / 4122M / 6023M, czyli TRZY z czterech
# przebiegów czerwone (4182M, 4122M i 6023M przekraczają 4096M);
# orionv17-r10: 3406M / 3406M / 3167M / 2211M, wszystkie poniżej progu.
# Rozrzut 1,5–1,75× bije szum dokumentowany w repo
# (8% ścieżka aplikacyjna, ~20% lab wg bench-app.py:178).
# POD REGUŁĄ TEJ SONDY (docstring: odpowiada na NAJGORSZY przypadek) obowiązuje
# NAJWYŻSZY zmierzony rate: cassiopeia 3508143 B/s → 6023M wobec 4096M =
# braku pokrycia, orion 1983661 B/s → 3406M wobec 4096M = pokryte. Ale wynik
# pojedynczego przebiegu przełącza się między barwami, więc nie jest dowodem
# w żadną stronę.
# PRZYCZYNA (zmierzona 2026-09-15): pojedyncza 20-sekundowa próbka nie była
# wystarczająco powtarzalna, żeby rozstrzygnąć werdykt — wynik to
# `DELTA wsrep_replicated_bytes / ELAPSED`, gdzie ELAPSED było całkowitoliczbowe
# (±1 s = ±5% okna), a delta licznika brała się z okna przesuniętego względem
# zegara. Poza tym próg wypada blisko samego wyniku: 4096M pokrywa
# 4096 × 1048576 / 1800 = ~2,39 MB/s, a zmierzone nasycenie cassiopei to
# 2,10–2,41 MB/s — czyli próg leży WEWNĄTRZ pasma, które ten sprzęt realnie
# osiąga, i dlatego werdykt się przełączał.
# NAPRAWIONE (2026-09-15): sonda liczy w nanosekundach, bierze B0/T0 przed
# pierwszą partią i B1/T1 po ostatniej (to samo okno dla licznika i zegara),
# wykonuje `ISC68_ROUNDS` rund (domyślnie 5) i orzeka na MAKSIMUM — zgodnie ze
# swoim kontraktem najgorszego przypadku. Rozkład próbek jest drukowany
# (min/mediana/max), żeby czytelnik widział rozrzut, nie jedną liczbę.
# CZYTAJĄC CZERWONĄ TUTAJ: to wynik NAJGORSZEGO z N pomiarów, więc nie jest
# dowodem regresji z tego jednego przebiegu — ale ZIELONA też nie jest dowodem
# pokrycia poza tymi rundami.
# DECYZJA OPERATORA 2026-09-20 (ISC-68 ZAMKNIETE, opcja 2): zapas gcache na
# cassiopeiav17-r9 NIE jest podnoszony — najemca zostaje z 4096M, a zmierzony
# niedobor (maksimum 4145M wobec 4096M, o 1,2%) jest PRZYJETY SWIADOMIE. Bez
# rolling restartu i bez zmiany okna IST; wariant podniesienia rozmiaru ODRZUCONY.
# FAIL NA CASSIOPEI PRZY POMIARZE POWYZEJ 4096M JEST WIEC ZAMIERZONY, NIE REGRESJA:
# opisuje zaakceptowany niedobor, a nie awarie. Obu pomiarow nie uniewazniamy —
# 4145M (maksimum z 5 rund) i historyczne 6023M (3508143 B/s, pojedyncza probka)
# zostaja jako zmierzone fakty i nadal sluza interpretacji bramki. Orion do
# 2026-10-23 decyzji nie dotyczyl (3175M = zapas 29%); od 2026-10-25 patrz nizej.
# NIEZMIENNE: nie wypisuj sondy z bramki i nie zmieniaj progu po cichu.
# Powód i historia: ISA.md, ISC-68.
# 2026-09-22: osobna zgoda operatora dla nowej cassiopeiav18-r9: pozostaje
# 4096M mimo DWOCH pomiarow tej generacji — 4273M podczas budowy (2489129 B/s)
# i 4546M w pelnej bramie (2647889 B/s, maksimum z 5 rund). Obowiazuje wyzszy.
# Sonda nadal fail-closed; zaakceptowane ryzyko NIE zmienia FAIL w PASS. Werdykt
# zalezy od rate zmierzonego W TYM przebiegu (obciazenie wspoldzielonego
# hypervisora): 2026-09-22 4546M (2647889 B/s) = FAIL, 2026-10-23 3075M
# (1790977 B/s) = PASS i banner. Czerwona bramka na v18 NIE jest wiec z gory
# oczekiwana: FAIL przy ISC-68 jest zaakceptowany, kazdy inny FAIL to regresja.
# Orion: do 2026-10-23 mial zapas (3175M / 2516M wobec 4096M); 2026-10-25 po
# restarcie hypervisora zmierzono 5431M (3163212 B/s) i ponownie 5324M
# (3101220 B/s). DECYZJA OPERATORA 2026-10-25: Orion tez zostaje z 4096M,
# niedobor przyjety swiadomie (6G/8G odrzucone). FAIL ISC-68 na Orionie jest
# odtad zaakceptowany jak na Cassiopei; powod i pomiary: ISA.md, Verification.
# Stara v17 jest zarchiwizowana (docs/records/archives/).
	$(TARGET_ENV) tests/lab/probe-gcache.py
	@echo "PASS: brama po budowie — wszystkie sondy stanu ustalonego zmierzone i zielone (zaakceptowane wyjatki ISC-68 musza byc wypisane przy klastrze w ISA.md)"
endif
