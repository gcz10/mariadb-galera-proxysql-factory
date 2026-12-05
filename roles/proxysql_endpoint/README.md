# proxysql_endpoint

**ASSETY, NIE ROLA** (brak `tasks/main.yml` — nigdy nie wywoływać nazwą roli;
patrz `tests/validation/probe-role-contract.py`).

## Zawartość

- `templates/keepalived.conf.j2` — para VRRP dla VIP endpointu (priorytet,
  `keepalived_connect_any` przy SELinux, auth ≤8 znaków — polityka
  `KEEPALIVED_AUTH_PASS`).
- `files/check_proxysql.sh` — sprawdza wildcardowy nasłuch IPv4 należący
  do użytkownika usługi ProxySQL. Nie skanuje deskryptorów innych procesów,
  nie otwiera połączenia klienckiego i nie mierzy zajętości kolejki `accept`.
  Następnie przez
  `/etc/proxysql/admin-check.cnf` (0600, bez sekretu w argumentach) sprawdza
  liczbę aktywnych grup i writerów `ONLINE`. Brak nasłuchu, poświadczeń
  lub wiarygodnego wyniku SQL oznacza niezdrową instancję.

## Konsumenci

- `playbooks/f8_keepalived.yml` — zarządza skryptem sondy i konfiguracją VRRP.
  Skrypt wchodzi w następnym cyklu. Zmiana konfiguracji bez automatycznego
  powrotu VIP jest stosowana przez przeładowanie Keepalived.

## Kontrakty

VIP zostaje na zdrowym proxy, gdy nie ma jeszcze najemców albo co najmniej
jeden najemca ma writera `ONLINE`. Przy aktywnych grupach bez żadnego writera
Keepalived wycofuje VIP z instancji. To kontrola lokalnego nasłuchu i routingu,
nie zastępstwo za próbę SQL aplikacji przez VIP.
Zmiana ścieżki/tożsamości admin-check.cnf = zmiana kontraktu z warstwą
wspólną (`make platform-proxysql`).

## Powrót VIP i ręczne przeniesienie ruchu

`proxysql.endpoint.automatic_failback` należy do platformy, nie do najemcy.
Bez tego pola VIP wraca na preferowane proxy. Po ustawieniu `false` zdrowe
proxy, które przejęło ruch, zachowuje VIP po powrocie drugiego węzła.
F8 sprawdza właściciela na wszystkich proxy, także przy `--limit`.

Jeśli trzeba przenieść VIP ręcznie, zrób to w oknie serwisowym:

1. Ustal bieżącego właściciela na podstawie adresów na obu hostach. Potwierdź,
   że docelowe proxy ma aktywny Keepalived, przechodzi `/usr/local/bin/check_proxysql.sh`
   oraz obsługuje połączenia TLS każdego najemcy ze strony aplikacji.
2. Na bieżącym właścicielu wykonaj `systemctl stop keepalived`. Nie zatrzymuj
   ProxySQL ani Galery. Potwierdź, że tylko docelowe proxy ma VIP i że SQL
   przez VIP działa dla każdego najemcy. Jeśli przejęcie się nie uda, wznów
   Keepalived na wyjściowym hoście i sprawdź właściciela ponownie.
3. Na wyjściowym hoście wykonaj `systemctl start keepalived`. Przy
   `automatic_failback: false` uruchomiony węzeł pozostaje zapasowy, dopóki
   bieżący właściciel jest zdrowy. Potwierdź ponownie stan VIP i SQL.
