# System szkolny — Service Discovery

Projekt **Zadanie 2 — Service Discovery** z przedmiotu **Systemy rozproszone** na Politechnice Koszalińskiej. Wariant: **System Szkolny**. Zgodnie ze zgodą prowadzącego, usługi są zaimplementowane w Pythonie, FastAPI i HashiCorp Consul.

- Indeks studenta: `19848`
- Stos: Python 3.12, FastAPI, Uvicorn, HTTPX, HashiCorp Consul, pytest, Windows PowerShell

## Architektura

Pięć niezależnych procesów FastAPI korzysta ze wspólnej fabryki aplikacji, konfiguracji, klienta HTTP Consula i runnera:

| Usługa Consul | Przykładowy endpoint |
|---|---|
| `student-service` | `GET /students` |
| `grade-service` | `GET /grades` |
| `schedule-service` | `GET /lessons` |
| `attendance-service` | `GET /attendance` |
| `fee-service` | `GET /fees` |

Każda usługa udostępnia też `GET /health` i `GET /info`. Przykładowe odpowiedzi domenowe są statyczne, oznaczone polem `example` i nie wymagają bazy danych.

Wszystkie aplikacje współdzielą `school_discovery/app.py`, `config.py`, `consul.py` i `runner.py`; różnią się nazwą i demonstracyjnym endpointem/danymi w `services.py`. Runner wiąże gniazdo TCP na porcie skonfigurowanym jako `0`, przekazuje to samo otwarte gniazdo Uvicornowi, a usługę rejestruje dopiero po uruchomieniu listenera. Każdy proces ma unikalny identyfikator instancji, rzeczywisty port i kontrolę HTTP Consula na `/health`. Przy zamknięciu FastAPI wyrejestrowuje instancję.

## Consul

Domyślny adres API: `http://127.0.0.1:8500`. Adres można ustawić przez `APP_CONSUL_URL` w środowisku lub `.env`. Rejestracja i deregistracja korzystają z oficjalnych API agenta; wykrywanie zdrowych instancji używa `GET /v1/health/service/{service_name}?passing=true`.

Zainstaluj Consul dla Windows i uruchom lokalnego agenta deweloperskiego w osobnym oknie PowerShell:

```powershell
consul agent -dev -client=127.0.0.1
```

Sprawdzenie dostępności API:

```powershell
Invoke-RestMethod http://127.0.0.1:8500/v1/status/leader
```

Tryb `-dev` jest przeznaczony wyłącznie do lokalnego developmentu. Skrypt startowy sprawdza istniejącego agenta i nigdy sam nie uruchamia drugiego.

## Konfiguracja i uruchamianie (Windows PowerShell 5.1+)

Utwórz środowisko i zainstaluj zależności:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Uruchom wszystkie usługi bez aktywowania venv:

```powershell
.\start-all.ps1
```

Skrypt sprawdza Consula, uruchamia procesy po kolei przez `.venv\Scripts\python.exe`, czeka na zdrową rejestrację oraz wypisuje nazwy usług, ID instancji, porty i status. Procesy działają niezależnie od okna, z którego uruchomiono skrypt. Informacje o procesach uruchomionych przez skrypt i ich logi są zapisywane w ignorowanym przez Git katalogu `.runtime\`.

Skrypt ponownie używa zdrowych instancji obsługujących `/info`. Jeżeli znajdzie starą, zdrową instancję bez `/info` (np. uruchomioną przed aktualizacją), **pozostawia ją uruchomioną** i dodaje nową instancję z aktualnym API; oba procesy mają różne ID i porty. Ponowne uruchomienie skryptu nie dodaje kolejnej instancji, jeśli aktualna jest już zdrowa.

Zatrzymaj wyłącznie procesy uruchomione i zapisane przez `start-all.ps1`:

```powershell
.\stop-all.ps1
```

Skrypt wyrejestrowuje zapisane przez siebie ID instancji z Consula i zatrzymuje tylko zapisane PID-y, których linia poleceń zawiera odpowiadający im unikalny token właściciela. Nie zatrzymuje istniejącego procesu `student-service`, innych usług ani agenta Consul. Usługa uruchomiona ręcznie (poza `start-all.ps1`) jest zamykana przez `Ctrl+C` w jej własnym oknie, co uruchamia deregistrację FastAPI.

Pojedynczą usługę można uruchomić ręcznie, na przykład:

```powershell
.\.venv\Scripts\python.exe -m school_discovery --service-name grade-service --port 0
```

Usługa musi mieć jedną z pięciu nazw z tabeli. Port `0` pozwala systemowi operacyjnemu wybrać wolny port. Domyślny host to `127.0.0.1`; ustaw `APP_SERVICE_HOST` na adres IP osiągalny dla agenta Consul, jeśli usługi działają na różnych hostach.

## Health Check, awaria i failover

Consul odpytuje każdą instancję przez `GET /health`. Konfiguracja w `.env`:

```text
APP_HEALTH_CHECK_INTERVAL=10s
APP_HEALTH_CHECK_TIMEOUT=5s
APP_HEALTH_CHECK_DEREGISTER_AFTER=5m
```

Wartości interwału i timeoutu są przekazywane w payloadzie rejestracji Consul. Pięciominutowy czas krytyczny pozwala zaobserwować status `critical`, zanim Consul automatycznie usunie wpis z katalogu. Discovery pobiera tylko instancje spełniające wszystkie kontrole (`passing=true`); instancja krytyczna nie jest wybierana przez Round Robin. Wpis może pozostać w katalogu nawet po wykluczeniu z listy zdrowych — to odrębne stany i test zapisuje je oddzielnie.

Test awarii wymaga dwóch instancji `student-service` i co najmniej jednej `grade-service`, uruchomionych przez `start-all.ps1`:

```powershell
.\start-all.ps1 -StudentInstances 2
.\test-failover.ps1
```

Skrypt wybiera jedną instancję wyłącznie wtedy, gdy jej ID, token właściciela i PID-y pasują do `.runtime\managed-processes.json` oraz linii poleceń procesów Windows. Zatrzymuje siłą tylko procesy tej instancji i nie wysyła żądania deregistracji Consul. Polling jest ograniczony przez `-DetectionTimeoutSeconds`; wynik z czasami awarii i wykrycia, stanem critical, obecnością w katalogu, wynikami failover i nowym ID po odzyskaniu jest zapisywany w `.runtime\failover-results.json`. Po awarii pozostała instancja powinna być jedyną zdrową; grade-service jest sprawdzany wieloma żądaniami z limitem czasu. Następnie skrypt uruchamia student-service ponownie z nowym tokenem i dynamicznym portem oraz weryfikuje powrót Round Robin do obu zdrowych instancji.

Uruchom zestaw testów i demonstracji:

```powershell
.\test-all.ps1
```

`test-all.ps1` uruchamia testy jednostkowe, start/reuse usług, sekwencyjny test Round Robin i test awarii/odzyskania. `-SkipLiveFailover` pomija ingerujący test awarii, a `-SkipLoadBalancing` pomija sekwencyjny test obciążenia. Po teście failover wszystkie usługi pozostają uruchomione. Zatrzymanie projektu:

```powershell
.\stop-all.ps1
```

Jednostkowe testy awarii i powrotu rejestru używają kontrolowanych mocków HTTPX. **Rzeczywista niedostępność agenta Consul nie jest symulowana przez `test-all.ps1`**: agent może być współdzielony lub uruchomiony poza projektem, więc skrypty go nie zatrzymują. Weryfikacja live outage jest oznaczana jako NOT VERIFIED, dopóki użytkownik nie przeprowadzi jej w odizolowanym środowisku.

## REST API

Każda usługa udostępnia:

- `GET /health` — status zdrowia dla kontroli Consula.
- `GET /info` — `service_name`, `instance_id` i rzeczywisty `listening_port`.
- Endpoint demonstracyjny wskazany w tabeli architektury.

Adres i port wszystkich zdrowych instancji można odczytać z Consula lub jego Dashboardu. Przykład odkrywania:

```powershell
Invoke-RestMethod 'http://127.0.0.1:8500/v1/health/service/student-service?passing=true'
```

## Service Discovery i Round Robin

`grade-service` udostępnia `GET /api/grades/student-service`. Przy każdym wywołaniu pobiera z Consula aktualne zdrowe instancje przez `GET /v1/health/service/student-service?passing=true`, sortuje je deterministycznie po ID i wybiera kolejną instancję algorytmem Round Robin. Stan selektora jest współbieżności-bezpieczny i utrzymuje się przez kolejne żądania. Gdy zestaw instancji się zmienia, wybór opiera się na aktualnym zestawie; instancje zwracane jako niezdrowe są odfiltrowywane.

Wybrana instancja jest wywoływana przez współdzielony klient HTTPX na `/info`. Odpowiedź endpointu grade zawiera ID i port odczytane z odpowiedzi rzeczywistej instancji oraz liczbę zdrowych instancji widzianych w Consulu. Przy braku zdrowych instancji lub błędzie Consula endpoint zwraca HTTP 503. Jeżeli instancja zniknie albo nie odpowie po discovery, grade-service próbuje pozostałe znalezione instancje; jeśli żadne nie odpowiadają, zwraca HTTP 503. Każde żądanie wykonuje aktualne discovery — nie ma cache'u ani stałych adresów/portów.

## Dwie instancje student-service

Uruchom lub uzupełnij zestaw usług tak, aby w Consulu były co najmniej dwie zdrowe instancje student-service:

```powershell
.\start-all.ps1 -StudentInstances 2
```

Port `0` jest przekazywany każdemu osobnemu procesowi, więc system operacyjny przydziela dwa różne porty. Obie instancje rejestrują się pod tą samą nazwą logiczną, lecz mają różne ID. Skrypt ponownego uruchomienia nie tworzy duplikatów, jeżeli wymagana liczba instancji z `/info` jest już zdrowa. Domyślne `.\start-all.ps1` nadal uruchamia/reużywa jedną instancję każdej usługi. `.\stop-all.ps1` wyrejestrowuje i zatrzymuje wszystkie procesy zapisane jako uruchomione przez skrypt, w tym dodatkowe instancje.

Uruchom test integracyjny Round Robin po starcie Consula, grade-service i dwóch student-service:

```powershell
.\test-loadbalancing.ps1
```

Skrypt wykonuje sekwencyjne żądania do grade-service, sprawdza, że odpowiedzi wskazują instancje z aktualnego zdrowego rejestru i że obie otrzymały ruch. Dla większej próbki można podać liczbę żądań, np. `.\test-loadbalancing.ps1 -RequestCount 40`. Ten test weryfikuje zachowanie sekwencyjne; kolejność przy równoczesnych żądaniach nie jest gwarantowana jako ścisła naprzemienność.

## Testy

Uruchom testy jednostkowe i aplikacyjne:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Mocki HTTPX pokrywają API Consula i komunikację między usługami. Testy weryfikują filtrowanie zdrowych instancji, deterministyczny i współbieżny Round Robin, zmiany rejestru, błędy/timeouty oraz walidację metadanych zwróconych przez rzeczywistą instancję. Testy jednostkowe nie wymagają działającego agenta Consul; test live uruchamia `test-loadbalancing.ps1`.

## Wyniki weryfikacji

Poniższe wyniki rozróżniają wcześniejszy raport historyczny od późniejszego, ponownie wykonanego testu live:

- Wcześniejszy raport historyczny projektu: `49` testów pytest zakończonych powodzeniem, `20` sekwencyjnych żądań rozłożonych `10/10`, failover `10/10`, a po restarcie instancji ponownie działał Load Balancing. W jednym z wcześniejszych pomiarów Consul wykluczył instancję po `1,75 s`. Rzeczywista awaria agenta Consul nie była w tym raporcie zweryfikowana; zaliczono jedynie mockowane testy awarii i powrotu rejestru.
- Ponowna weryfikacja podczas przygotowania publikacji: `49` testów pytest zakończonych powodzeniem, `20` żądań `10/10`, zmierzony czas wykluczenia w kontrolowanej awarii `6,84 s`, failover `10/10` do instancji ocalałej oraz odzyskanie z nowym ID i ruchem `5/5`. Wpis awarii miał status `critical` i nadal był widoczny w katalogu. Rzeczywista awaria agenta Consul nadal pozostaje **NOT VERIFIED**.

Wyniki są dowodem z konkretnych wykonań, a nie gwarancją czasu detekcji na innym środowisku. Samo opublikowanie repozytorium nie oznacza ponownego wykonania tych testów.

## Struktura

```text
school_discovery/
├── app.py
├── config.py
├── consul.py
├── health_monitor.py
├── load_balancer.py
├── process_ownership.py
├── runner.py
└── services.py
tests/
├── test_config.py
├── test_consul.py
├── test_health_monitor.py
├── test_load_balancer.py
├── test_process_ownership.py
├── test_service_discovery_endpoint.py
└── test_services.py
start-all.ps1
stop-all.ps1
test-loadbalancing.ps1
test-failover.ps1
test-all.ps1
DEMONSTRACJA_ZADANIE2.md
requirements.txt
.env.example
```

## Ograniczenia

- Dane domenowe są przykładowe i przechowywane w kodzie; nie ma bazy danych ani logiki biznesowej.
- Round Robin działa w pamięci pojedynczego procesu grade-service; nie koordynuje stanu między wieloma instancjami grade-service.
- Wywołanie downstream ma ograniczony timeout, ale nie ma cache'u discovery ani Circuit Breakera.
- Consul outage sprawdzany jest automatycznie przez mocki; niedostępność rzeczywistego agenta nie jest celowo wymuszana automatycznie, aby nie zatrzymać współdzielonego procesu.
- Testy automatyczne używają mocków i same nie dowodzą dostępności Consula; live status należy sprawdzić w Consul Dashboard lub przez API.
