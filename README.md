# System szkolny — Service Discovery, komunikacja REST i API Gateway

Projekt **Zadanie 2 — Service Discovery**, **Zadanie 3 — Load Balancing, RPC i API Gateway** oraz **Zadanie 4 — Odporność na awarie** z przedmiotu **Systemy rozproszone** na Politechnice Koszalińskiej. Wariant: **System Szkolny**. Zgodnie ze zgodą prowadzącego, usługi są zaimplementowane w Pythonie, FastAPI i HashiCorp Consul. Zadanie 4 dodaje asynchroniczne odpowiedniki wzorców Circuit Breaker, Retry i Fallback.

- Indeks studenta: `19848`
- Stos: Python 3.12, FastAPI, Uvicorn, HTTPX, HashiCorp Consul, pytest, Windows PowerShell

## Architektura

Pięć niezależnych procesów FastAPI korzysta ze wspólnej fabryki aplikacji, konfiguracji, klienta HTTP Consula i runnera. `grade-service` może pobrać typowane dane studenta przez `StudentServiceClient`; zachowano też wcześniejszy bezpośredni przykład HTTPX:

| Usługa Consul | Przykładowy endpoint |
|---|---|
| `student-service` | `GET /students` |
| `grade-service` | `GET /grades`, `GET /api/grades/student-service` |
| `schedule-service` | `GET /lessons` |
| `attendance-service` | `GET /attendance` |
| `fee-service` | `GET /fees` |
| `api-gateway` | `http://127.0.0.1:8080` — stały punkt wejścia, nie jest rejestrowany jako backend w Consulu |

Każda usługa udostępnia też `GET /health` i `GET /info`. Przykładowe odpowiedzi domenowe są statyczne, oznaczone polem `example` i nie wymagają bazy danych.

Pięć backendów współdzieli `school_discovery/app.py`, `config.py`, `consul.py` i `runner.py`; API Gateway jest odrębną aplikacją w `school_discovery/gateway.py`. Runner backendów wiąże gniazdo TCP na porcie skonfigurowanym jako `0`, przekazuje to samo otwarte gniazdo Uvicornowi, a usługę rejestruje dopiero po uruchomieniu listenera. Każdy backend ma unikalny identyfikator instancji, rzeczywisty port i kontrolę HTTP Consula na `/health`. Gateway nasłuchuje na wymaganym porcie `8080`, odkrywa backendy w Consulu i nie jest wpisem backendowym w rejestrze.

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

Skrypt sprawdza Consula, uruchamia procesy po kolei przez `.venv\Scripts\python.exe`, czeka na zdrową rejestrację backendów, a następnie uruchamia API Gateway i sprawdza `/health` oraz `/info` na porcie `8080`. Wypisuje nazwy usług, dynamiczne porty backendów i status Gateway. Procesy działają niezależnie od okna, z którego uruchomiono skrypt. Informacje o procesach uruchomionych przez skrypt i ich logi są zapisywane w ignorowanym przez Git katalogu `.runtime\`.

Skrypt ponownie używa zdrowych instancji obsługujących `/info`. Jeżeli znajdzie starą, zdrową instancję bez `/info` (np. uruchomioną przed aktualizacją), **pozostawia ją uruchomioną** i dodaje nową instancję z aktualnym API; oba procesy mają różne ID i porty. Ponowne uruchomienie skryptu nie dodaje kolejnej instancji, jeśli aktualna jest już zdrowa.

Zatrzymaj wyłącznie procesy uruchomione i zapisane przez `start-all.ps1`:

```powershell
.\stop-all.ps1
```

Skrypt wyrejestrowuje zapisane przez siebie ID backendów z Consula i zatrzymuje tylko zapisane PID-y, których linia poleceń zawiera odpowiadający im unikalny token właściciela. Gateway nie jest rejestrowany w Consulu, więc nie wymaga deregistracji. Skrypt nie zatrzymuje istniejących niezarządzanych usług ani agenta Consul. Usługa uruchomiona ręcznie (poza `start-all.ps1`) jest zamykana przez `Ctrl+C` w jej własnym oknie, co uruchamia deregistrację FastAPI.

Pojedynczą usługę można uruchomić ręcznie, na przykład:

```powershell
.\.venv\Scripts\python.exe -m school_discovery --service-name grade-service --port 0
```

Usługa musi mieć jedną z pięciu nazw z tabeli. Port `0` pozwala systemowi operacyjnemu wybrać wolny port. Domyślny host to `127.0.0.1`; ustaw `APP_SERVICE_HOST` na adres IP osiągalny dla agenta Consul, jeśli usługi działają na różnych hostach.

Klient HTTPX używany do komunikacji między usługami ma osobne limity connect, read i pool. Ustawienia `APP_HTTP_CONNECT_TIMEOUT_SECONDS`, `APP_HTTP_READ_TIMEOUT_SECONDS` i `APP_HTTP_POOL_TIMEOUT_SECONDS` są walidowane podczas startu. Consul ma odrębny `APP_CONSUL_TIMEOUT_SECONDS`.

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

`test-all.ps1` uruchamia kontrolę kompilacji, parsowanie skryptów PowerShell, testy jednostkowe, deterministyczne demonstracje odporności, start/reuse usług z dwiema instancjami student-service, test Gateway, sekwencyjny test Round Robin i test awarii/odzyskania. `-SkipLiveFailover` pomija ingerujący test awarii, a `-SkipLoadBalancing` pomija sekwencyjny test obciążenia. Po teście failover wszystkie usługi pozostają uruchomione. Zatrzymanie projektu:

```powershell
.\stop-all.ps1
```

Jednostkowe testy awarii i powrotu rejestru używają kontrolowanych mocków HTTPX. **Rzeczywista niedostępność agenta Consul nie jest symulowana przez `test-all.ps1`**: agent może być współdzielony lub uruchomiony poza projektem, więc skrypty go nie zatrzymują. Weryfikacja live outage jest oznaczana jako NOT VERIFIED, dopóki użytkownik nie przeprowadzi jej w odizolowanym środowisku.

## Zadanie 4 — Circuit Breaker, Retry i Fallback

`grade-service:student-service` ma własny Circuit Breaker i politykę Retry; API Gateway utrzymuje oddzielne polityki dla każdego logicznego backendu. Circuit Breaker obejmuje jedną logiczną operację, wewnątrz której Retry wykonuje ograniczone próby, a klient może przełączyć się między zdrowymi instancjami. Na każdym hopie górną granicą prób HTTP jest `RETRY_MAX_ATTEMPTS × liczba zdrowych instancji`; Gateway i grade-service są osobnymi callerami i mają osobne, ograniczone polityki. Błąd jednej instancji nie zwiększa wyniku błędu logicznego, jeśli failover lub retry zakończy się powodzeniem. Circuit Breaker liczy tylko końcowy wynik operacji; błędy infrastrukturalne (transport, timeout oraz statusy 5xx) są błędami, a odpowiedzi aplikacyjne 4xx nie są. Odrzucone wywołanie w stanie OPEN nie jest liczone jako nowe wywołanie downstream.

Retry jest ograniczone czasem operacji i liczbą prób. `APP_RETRY_MAX_ATTEMPTS` obejmuje pierwszą próbę; opóźnienie rośnie wykładniczo od `APP_RETRY_INITIAL_DELAY_SECONDS` do `APP_RETRY_MAX_DELAY_SECONDS`. Automatyczne ponawianie dotyczy bezpiecznych metod odczytu i błędów przejściowych 502/503/504. POST nie jest ponawiany. Identyczny request ID jest przekazywany przez wszystkie próby.

`GET /api/grades/student/{student_id}` może zwrócić ostatnią poprawną, typowaną odpowiedź z ograniczonego cache tylko po awarii infrastruktury. Wtedy odpowiedź zawiera `degraded`, `fallback_used`, `source`, `reason`, `cache_age_seconds` oraz `request_id`. 404 pozostaje 404; bez cache awaria zwraca 503 lub 504; nieudane POST nie jest raportowane jako sukces. API Gateway ma osobny cache odpowiedzi GET dla tras student/grade; pomija żądania z nagłówkiem Authorization i jawnie oznacza odpowiedź zdegradowaną.

Zmienne `APP_CIRCUIT_BREAKER_*`, `APP_RETRY_*`, `APP_RESILIENCE_OPERATION_TIMEOUT_SECONDS` oraz `APP_FALLBACK_CACHE_*` z `.env.example` są walidowane przy starcie. Metryki Gateway są pod `GET http://127.0.0.1:8080/_internal/metrics/resilience`; dla `grade-service` można je włączyć ustawiając `APP_ENABLE_DEV_METRICS=true`, wtedy endpoint jest dostępny na dynamicznym porcie grade-service. Endpointy metryk działają wyłącznie dla połączeń loopback. Liczniki są lokalne dla procesu i nie są trwałym systemem monitoringu.

Deterministyczne scenariusze jednostkowe nie zatrzymują Consula ani nie dodają endpointu do wstrzykiwania awarii. Uruchom je przez:

```powershell
.\test-circuit-breaker.ps1
.\test-retry.ps1
.\test-fallback.ps1
.\test-resilience.ps1
```

Kompletna demonstracja in-process wypisująca zmierzone opóźnienia i liczniki:

```powershell
.\.venv\Scripts\python.exe -m school_discovery.resilience_demo --scenario all
```

Zestaw wykorzystuje kontrolowany transport HTTPX, jawnie skonfigurowany wyłącznie w testach. Nie udostępnia publicznego endpointu do wstrzykiwania awarii.

## REST API

Każda usługa udostępnia:

- `GET /health` — status zdrowia dla kontroli Consula.
- `GET /info` — `service_name`, `instance_id` i rzeczywisty `listening_port`.
- Endpoint demonstracyjny wskazany w tabeli architektury.

`student-service` udostępnia również `GET /api/students/{student_id}?class_name=...` i `POST /api/students/lookup`. Zwracają stałe, wyraźnie oznaczone dane demonstracyjne; nie ma bazy danych ani zapisu.

Adres i port wszystkich zdrowych instancji można odczytać z Consula lub jego Dashboardu. Przykład odkrywania:

```powershell
Invoke-RestMethod 'http://127.0.0.1:8500/v1/health/service/student-service?passing=true'
```

## Service Discovery i Round Robin

`grade-service` udostępnia `GET /api/grades/student-service`. Odkrywa zdrowe instancje przez Consul API `GET /v1/health/service/student-service?passing=true`, sortuje je deterministycznie po ID i wybiera kolejną instancję algorytmem Round Robin. Stan selektora jest współbieżności-bezpieczny i utrzymuje się przez kolejne żądania; instancje zwracane jako niezdrowe są odfiltrowywane.

Wybrana instancja jest wywoływana przez współdzielony klient HTTPX na `/info`. Odpowiedź endpointu grade zawiera ID i port odczytane z odpowiedzi rzeczywistej instancji oraz liczbę zdrowych instancji widzianych w Consulu. Przy braku zdrowych instancji lub błędzie Consula endpoint zwraca HTTP 503. Jeżeli instancja zniknie albo nie odpowie po discovery, grade-service próbuje pozostałe znalezione instancje; po błędzie transportowym unieważnia cache, aby kolejne żądanie pobrało aktualny rejestr.

### Cache Service Discovery

Wyniki zdrowego discovery są buforowane osobno dla każdej logicznej nazwy usługi. Domyślny TTL to `2` sekundy; zmień go przez `APP_DISCOVERY_CACHE_TTL_SECONDS` w środowisku lub `.env`. Wartość `0` wyłącza cache i powoduje zapytanie do Consula przy każdym wywołaniu. Dopuszczalny zakres to `0–300` sekund.

Cache używa zegara monotonicznego, współdzieli równoległe odświeżenie dla tej samej usługi i nie zapisuje wyników błędnych żądań Consula. Puste wyniki będące poprawną odpowiedzią rejestru także podlegają TTL. Round Robin wybiera spośród zdrowych instancji z bieżącego wpisu cache; dlatego zmiana stanu w Consulu może być widoczna z opóźnieniem do TTL. Błąd transportowy podczas wywołania instancji unieważnia wpis całej usługi, a następne żądanie odświeża go z Consula. Można też jawnie wywołać `ConsulClient.invalidate_discovery_cache(service_name)`; licznik invalidacji zwiększa się przy usunięciu istniejącego wpisu w ten sposób, a wygaśnięcie TTL jest liczone jako miss i odświeżenie. Cache nie wymaga Redis ani bazy danych.

Każdy proces utrzymuje lokalne liczniki `cache_hits`, `cache_misses`, `cache_refreshes`, `cache_invalidations`, `consul_discovery_requests` i `cache_hit_rate`. Są one dostępne jako `GET /_internal/metrics/discovery` dopiero po włączeniu `APP_ENABLE_DEV_METRICS=true`. Konfiguracja odrzuci tę opcję, jeżeli usługa nasłuchuje na adresie innym niż loopback. Endpoint nie pokazuje ID instancji, adresów ani portów; opcja jest przeznaczona do lokalnego developmentu.

## Deklaratywna komunikacja REST

`StudentServiceClient` (`school_discovery/student_client.py`) udostępnia typowane metody `get_student(student_id=1, class_name="2A")` i `lookup_student(StudentLookupRequest(...))`. Klient ukrywa budowanie żądań HTTP, odkrywa `student-service` przez istniejący klient Consula i jego TTL cache, wybiera instancję przez istniejący Round Robin oraz waliduje odpowiedź Pydantic `StudentResponse`. Używa współdzielonego `httpx.AsyncClient`; aplikacja tworzy i zamyka jego pulę połączeń w lifespanie FastAPI. Klient można wstrzyknąć do `create_app`.

`grade-service` udostępnia:

| Metoda i ścieżka | Operacja zdalna | Parametry |
|---|---|---|
| `GET /api/grades/student/{student_id}?class_name=2A` | `StudentServiceClient.get_student(...)` → `GET /api/students/{student_id}` | ID w ścieżce, opcjonalny filtr `class_name` w query |
| `POST /api/grades/student/lookup` | `StudentServiceClient.lookup_student(...)` → `POST /api/students/lookup` | JSON `student_id` i opcjonalny `class_name` |

Oba endpointy zwracają obiekt `student` oraz `request_id`; identyfikator `X-Request-ID` jest przekazywany do student-service i zwracany w nagłówku odpowiedzi. Jeśli klient nie poda identyfikatora, grade-service generuje UUID. GET jest bezpiecznie ponawiany na kolejnych zdrowych instancjach po błędzie transportu lub odpowiedzi serwerowej. POST nie jest automatycznie ponawiany. Brak instancji lub błąd połączenia mapuje się na `503`, timeout odpowiedzi na `504`, downstream `400`/`404` zachowują status, błędy downstream `5xx` mapują się na `502`, a błędne dane odpowiedzi również na `502`. Szczegóły wewnętrznych wyjątków ani body błędu upstream nie są zwracane klientowi.

Przykłady PowerShell. Zastąp `<GRADE_PORT>` portem dynamicznym wypisanym przez `start-all.ps1`:

```powershell
$gradeUrl = 'http://127.0.0.1:<GRADE_PORT>'
Invoke-RestMethod "$gradeUrl/api/grades/student/1?class_name=2A" `
  -Headers @{ 'X-Request-ID' = 'demo-request-1' }

Invoke-RestMethod "$gradeUrl/api/grades/student/lookup" `
  -Method Post `
  -ContentType 'application/json' `
  -Body '{"student_id":1,"class_name":"2A"}'
```

Wcześniejszy `GET /api/grades/student-service` pozostaje bezpośrednim przykładem HTTPX i zachowuje dotychczasowe Service Discovery, Round Robin oraz failover. Szczegółowe porównanie architektury obu stylów znajduje się w [POROWNANIE_KLIENTOW_HTTP.md](POROWNANIE_KLIENTOW_HTTP.md); nie przypisuje ono żadnej metodzie niezmierzonych korzyści wydajnościowych.

## API Gateway

Osobna aplikacja `school_discovery.gateway` udostępnia centralny punkt wejścia `http://127.0.0.1:8080`. Gateway nie jest rejestrowany w Consulu: dynamicznie odkrywa pięć logicznych usług backendowych przez istniejący `ConsulClient`, korzysta z jego cache TTL i używa istniejącego, współbieżności-bezpiecznego `RoundRobinLoadBalancer` (osobny selektor dla każdej usługi). Do wywołań backendów używa współdzielonego `httpx.AsyncClient`, zamykanego w lifespanie aplikacji.

| Ścieżka Gateway | Usługa | Ścieżka backendu |
|---|---|---|
| `/api/students/{student_id}`, `/api/students/lookup` | `student-service` | Bez zmian (`/api/students/...`); sam prefiks `/api/students` trafia do istniejącego `/students` |
| `/api/grades/...` | `grade-service` | Bez zmian (`/api/grades/...`); sam prefiks `/api/grades` trafia do istniejącego `/grades` |
| `/api/schedule` i `/api/schedule/{path}` | `schedule-service` | `/lessons` dla ścieżki bazowej; dla podścieżki usuwany jest prefiks `/api/schedule` |
| `/api/attendance` i `/api/attendance/{path}` | `attendance-service` | `/attendance` dla ścieżki bazowej; dla podścieżki usuwany jest prefiks `/api/attendance` |
| `/api/fees` i `/api/fees/{path}` | `fee-service` | `/fees` dla ścieżki bazowej; dla podścieżki usuwany jest prefiks `/api/fees` |

Mapowanie schedule, attendance i fees jest konieczne, ponieważ istniejące backendy używają tras `/lessons`, `/attendance` i `/fees`, a nie tras z prefiksem `/api`. Nie dodano nowych endpointów biznesowych do backendów. Gateway przekazuje metodę HTTP, powtarzające się parametry query, surowe body oraz nagłówki potrzebne do komunikacji (w tym `Authorization` i `X-Request-ID`); usuwa nagłówki hop-by-hop, `Host`, długość body i przychodzące `X-Forwarded-*`. Adres klienta limitowania pochodzi z połączenia TCP, a nie z dowolnego `X-Forwarded-For`.

Odpowiedzi JSON zachowują status HTTP backendu, w tym 4xx i 5xx. Gateway zwraca `502` dla niepoprawnego JSON upstreamu, `503` przy braku zdrowych instancji, awarii Consula lub niedostępności backendu oraz `504` po timeoutach upstreamu. `GET`, `HEAD` i `OPTIONS` mogą ponowić próbę na kolejnej odkrytej instancji po błędzie transportowym; liczba prób jest ograniczona liczbą zdrowych instancji. Operacje `POST`, `PUT`, `PATCH` i `DELETE` nie są automatycznie ponawiane. Błąd aplikacyjny upstreamu, np. `404` lub poprawny JSON `500`, nie jest traktowany jako awaria Gateway.

Middleware generuje lub propaguje bezpieczny składniowo `X-Request-ID`, mierzy czas i dodaje `X-Gateway-Duration-Ms`, `X-RateLimit-Limit` oraz `X-RateLimit-Remaining`. Log jest strukturalnym JSON-em i zawiera metodę, ścieżkę, status, czas, adres TCP klienta oraz request ID; nie zapisuje nagłówków autoryzacji ani body.

`GET /health` sprawdza wyłącznie proces Gateway i pozostaje dostępny niezależnie od backendów. `GET /ready` sprawdza możliwość komunikacji z Consulem, ale nie wymaga, aby każdy backend miał zdrową instancję. `GET /info` zwraca tożsamość procesu i jest dostępny dla skryptów zarządzających. Te trzy endpointy są wyłączone z limitowania operacyjnego. Limit domyślny wynosi `30` żądań w `60` sekund na adres klienta; po przekroczeniu zwracane jest `429` i `Retry-After`. Można go zmienić przez `APP_GATEWAY_RATE_LIMIT_REQUESTS` i `APP_GATEWAY_RATE_LIMIT_WINDOW_SECONDS`. Stan limitera jest lokalny dla procesu; wdrożenie wielu instancji Gateway wymaga współdzielonego magazynu limitów (nie jest częścią tej demonstracji).

Lokalny endpoint `GET /_internal/metrics` zwraca liczniki żądań i statusów HTTP, średni oraz p95 czas Gateway, próbki opóźnień (ostatnie maksymalnie 5000), cache discovery Consula, wybory instancji, awarie downstream, próby failover i timeouty puli. Jest dostępny wyłącznie dla połączeń loopback (adresu klienta TCP); nagłówek `X-Forwarded-For` nie zmienia tej decyzji. Metryki są procesowe i resetują się po restarcie Gateway; nie są zamiennikiem współdzielonego monitoringu produkcyjnego.

Uruchom lub sprawdź Gateway razem z usługami:

```powershell
.\start-all.ps1 -StudentInstances 2
.\test-gateway.ps1
Invoke-RestMethod http://127.0.0.1:8080/health
```

`test-gateway.ps1` weryfikuje routing do pięciu backendów, student/grade GET i POST, propagację request ID, błędny student ID, oba student-service za ścieżką grade-service oraz `429`/`Retry-After`. `start-all.ps1` nie uruchomi drugiej instancji, jeśli port `8080` odpowiada już jako Gateway; procesy uruchomione przez skrypt zapisuje w `.runtime\managed-processes.json` z tokenem właściciela. Jeżeli port należy do innej aplikacji, start zakończy się błędem bez zatrzymywania tego procesu. `stop-all.ps1` zatrzymuje wyłącznie procesy z zapisanym PID-em i pasującym tokenem; nie wyrejestrowuje Gateway z Consula.

## Performance i metryki

Kontrolowany benchmark HTTPX uruchamia cztery scenariusze (`20`, `100`, `500` i `1000` żądań) z ograniczoną współbieżnością. Launcher `test-performance.ps1` tworzy osobny, tymczasowy Gateway na porcie `8081` (można zmienić `-Port`), z jawnym limitem `2000/60 s`, aby całe 1620 żądań testu nie zostało przypadkowo ograniczonych domyślnym limitem `30/60 s`. Zwykły Gateway na `8080` i jego konfiguracja nie są modyfikowane. Po teście launcher zatrzymuje wyłącznie proces, którego PID, token właściciela i argument uruchomieniowy pasują do procesu testowego; nieznany listener pozostawia bez zmian.

```powershell
.\test-performance.ps1 -Concurrency 25
```

Wynik JSON zawiera liczbę sukcesów i błędów, rozkład statusów, oczekiwane `429` osobno od błędów, średnią/medianę/p95/p99 opóźnienia, żądania na sekundę oraz rozkład `selectedInstanceId`. Można uruchomić surowy klient wobec Gateway, który już działa, ale wtedy jego skonfigurowany limit obowiązuje:

```powershell
.\.venv\Scripts\python.exe .\test-performance.py --base-url http://127.0.0.1:8080 --concurrency 10
```

Benchmark mierzy pełny endpoint `GET /api/grades/student-service`; jest zależny od lokalnego komputera, obciążenia i działających usług. Nie należy traktować pojedynczego pomiaru jako gwarancji wydajności produkcyjnej. `test-all.ps1 -RunPerformanceBenchmark` uruchamia go jawnie, po testach, bez zmiany zachowania domyślnego zestawu.

## Scenariusz demonstracyjny Zadania 3

Szczegółowy przewodnik dla prowadzącego, obejmujący start, discovery, klienta deklaratywnego, Load Balancing, rate limiting, failover, benchmark, monitoring i bezpieczne zatrzymanie, znajduje się w [DEMONSTRACJA_ZADANIE3.md](DEMONSTRACJA_ZADANIE3.md).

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

Mocki HTTPX pokrywają API Consula i komunikację między usługami. Testy sprawdzają cache, Round Robin, walidację modeli, metody GET/POST, parametry ścieżki/query, błędy HTTP, timeouty, failover, limitowanie współbieżnych żądań i cykl życia klientów HTTPX. Testy jednostkowe nie wymagają działającego agenta Consul. Testy Gateway można uruchomić osobno:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\test_gateway.py
```

Osobno można uruchomić testy klienta:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\test_student_client.py
```

Porównanie wariantu bez cache (`TTL=0`) z wariantem buforowanym można uruchomić osobno:

```powershell
.\.venv\Scripts\python.exe -m pytest -q -s tests\test_discovery_cache.py
```

Test wypisuje rzeczywistą liczbę zapytań Consul, hit rate oraz czas dla 12 wywołań przez lokalny `MockTransport` z 2 ms symulowanego opóźnienia rejestru. Jest to pomiar testowy in-process, nie benchmark sieciowy ani wynik z działającego agenta Consul. Pozostałe testy pliku sprawdzają TTL, równoległe missy, błędne odpowiedzi, filtrowanie krytycznych instancji, unieważnienie i aktualizację po zmianie rejestru.

## Wyniki weryfikacji

Poniższe wyniki rozróżniają wcześniejszy raport historyczny od późniejszego, ponownie wykonanego testu live:

- Wcześniejszy raport historyczny projektu: `49` testów pytest zakończonych powodzeniem, `20` sekwencyjnych żądań rozłożonych `10/10`, failover `10/10`, a po restarcie instancji ponownie działał Load Balancing. W jednym z wcześniejszych pomiarów Consul wykluczył instancję po `1,75 s`. Rzeczywista awaria agenta Consul nie była w tym raporcie zweryfikowana; zaliczono jedynie mockowane testy awarii i powrotu rejestru.
- Ponowna weryfikacja podczas przygotowania publikacji: `49` testów pytest zakończonych powodzeniem, `20` żądań `10/10`, zmierzony czas wykluczenia w kontrolowanej awarii `6,84 s`, failover `10/10` do instancji ocalałej oraz odzyskanie z nowym ID i ruchem `5/5`. Wpis awarii miał status `critical` i nadal był widoczny w katalogu. Rzeczywista awaria agenta Consul nadal pozostaje **NOT VERIFIED**.
- Zadanie 3, fazy 1–2 — wcześniejsza próba live przed kontrolowanym restartem: `90` testów pytest zakończonych powodzeniem i kontrola kompilacji Pythona. Wówczas działające procesy używały starszej wersji aplikacji i zwracały `404`; późniejsza kontrolowana weryfikacja zaktualizowanych procesów potwierdziła endpointy studenta i grade-service, dwie instancje student-service, Round Robin oraz failover.
- Zadanie 3, faza 3 — aktualna weryfikacja API Gateway: `113` testów pytest zakończonych powodzeniem; `compileall` oraz parsowanie skryptów PowerShell zakończone powodzeniem. Live Consul zgłaszał wszystkie pięć usług jako Passing; Gateway działał na `127.0.0.1:8080`. `test-gateway.ps1` potwierdził routing do pięciu backendów, student i grade GET/POST (`200`), nieistniejącego studenta (`404`), propagację request ID, ruch przez grade-service do obu instancji student-service oraz limit `429` z `Retry-After` przy dostępnym `/health`. Dwa student-service działały na dynamicznych portach `57487` i `49252`; pozostałe porty w tej sesji: grade `61522`, schedule `61530`, attendance `61539`, fee `61545`. Test Round Robin rozłożył `20` żądań `10/10`. Kontrolowany failover wykryto w `2,60 s`, przekierowano `10/10` żądań do ocalałej instancji, a po odzyskaniu oba healthy student-service obsłużyły po `5` żądań. Consul i backendy pozostały uruchomione. Nadal pojawia się ostrzeżenie Starlette o deprecacji `httpx` w `TestClient`; zależności nie były zmieniane.
- Zadanie 3, faza 4 — świeża weryfikacja: Python `3.12.0`, `compileall` zakończony powodzeniem, `121` testów pytest zakończonych powodzeniem, a siedem skryptów PowerShell przeszło parser składni. Wystąpiło jedno istniejące ostrzeżenie Starlette o deprecacji `httpx` w `TestClient`; zależności nie były zmieniane.
- Live Consul zgłaszał wszystkie pięć usług jako Passing, w tym dwie instancje student-service. Przy końcowej weryfikacji dynamiczne porty wynosiły: student `59136` i `49252`, grade `61522`, schedule `61530`, attendance `61539`, fee `61545`; Gateway działał na `8080`. Po bezpiecznym odświeżeniu wyłącznie zarządzanego Gateway `GET /health`, `/ready` i loopback `/_internal/metrics` zwracały poprawne odpowiedzi. Live `test-gateway.ps1` potwierdził routing pięciu usług, GET/POST (`200`), propagację request ID, brak studenta (`404`), komunikację Gateway → grade → student oraz `429` z `Retry-After`, przy zachowanym `/health`. Round Robin po odzyskaniu rozłożył `20` żądań `10/10`.
- Live failover: skrypt zweryfikował dokładne PID/token dla obu zdrowych instancji przed działaniem. Jedna zarządzana instancja została zatrzymana; Consul wykluczył ją z passing discovery po `8,23 s`, stan health był `critical`, a wpis pozostał w katalogu. Grade-service obsłużył `10/10` żądań przez ocalałą instancję. Odzyskanie zarejestrowało nową instancję `student-service-15a983d1-346e-4bbd-972c-8fa4eaf48d01` na dynamicznym porcie `59136`; po odzyskaniu obie instancje obsłużyły po `5` żądań. Agent Consul nie był zatrzymywany.
- Benchmark HTTPX przez tymczasowy Gateway Phase 4: concurrency `25`, łącznie `1620` żądań, wszystkie zakończone HTTP `200`; zero błędów aplikacyjnych, infrastrukturalnych, transportowych i oczekiwanych `429`. Ruch rozłożył się równo między dwa student-service. Średnie opóźnienie obejmuje czas oczekiwania na slot współbieżności.

| Żądania | Sukcesy | Błędy / 429 | Średnia ms | Mediana ms | p95 ms | p99 ms | RPS | Podział instancji |
|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 20 | 20 | 0 / 0 | 130,828 | 133,116 | 166,215 | 168,569 | 111,037 | 10 / 10 |
| 100 | 100 | 0 / 0 | 433,802 | 438,238 | 746,365 | 763,026 | 125,450 | 50 / 50 |
| 500 | 500 | 0 / 0 | 1962,512 | 1944,646 | 3782,202 | 3906,743 | 126,479 | 250 / 250 |
| 1000 | 1000 | 0 / 0 | 3842,851 | 3809,322 | 7238,155 | 7509,384 | 131,816 | 500 / 500 |

- Migawka metryk działającego Gateway po testach: `38` żądań, statusy `200=36`, `404=1`, `429=1`, średnia `7,046 ms`, p95 `14,112 ms`, discovery cache `25` hitów i `6` missów. Liczniki wyboru obejmowały obie zdrowe instancje student-service; w tej migawce nie odnotowano downstream failures ani prób failover. Benchmark to pojedynczy lokalny pomiar zależny od maszyny, a nie gwarancja produkcyjnej przepustowości.
- Ograniczenia weryfikacji: odpowiedź downstream `500` i mapowanie awarii/timeoutów zweryfikowano przez mockowane testy jednostkowe; celowego live HTTP `500` nie wstrzykiwano. Rzeczywista niedostępność współdzielonego agenta Consul pozostaje **NOT VERIFIED**. Żaden wynik wcześniejszych faz nie jest traktowany jako wynik bieżącego benchmarku.

Wyniki są dowodem z konkretnych wykonań, a nie gwarancją czasu detekcji na innym środowisku. Samo opublikowanie repozytorium nie oznacza ponownego wykonania tych testów.

## Struktura

```text
school_discovery/
├── app.py
├── circuit_breaker.py
├── config.py
├── consul.py
├── fallback.py
├── fault_injection.py
├── gateway.py
├── health_monitor.py
├── load_balancer.py
├── process_ownership.py
├── resilience_demo.py
├── resilience_metrics.py
├── retry.py
├── runner.py
├── schemas.py
├── services.py
└── student_client.py
tests/
├── test_config.py
├── test_consul.py
├── test_health_monitor.py
├── test_load_balancer.py
├── test_process_ownership.py
├── test_service_discovery_endpoint.py
├── test_services.py
├── test_discovery_cache.py
├── test_student_client.py
├── test_circuit_breaker.py
├── test_retry.py
├── test_fallback.py
└── test_fault_injection.py
start-all.ps1
stop-all.ps1
test-loadbalancing.ps1
test-failover.ps1
test-circuit-breaker.ps1
test-retry.ps1
test-fallback.ps1
test-resilience.ps1
test-all.ps1
DEMONSTRACJA_ZADANIE4.md
RAPORT_TESTOW_ZADANIE4.md
DEMONSTRACJA_ZADANIE2.md
POROWNANIE_KLIENTOW_HTTP.md
requirements.txt
.env.example
```

## Ograniczenia

- Dane domenowe są przykładowe i przechowywane w kodzie; nie ma bazy danych ani logiki biznesowej.
- Round Robin działa w pamięci pojedynczego procesu grade-service; nie koordynuje stanu między wieloma instancjami grade-service.
- Cache discovery jest lokalny dla procesu i może utrzymywać stan zdrowia do końca skonfigurowanego TTL; transport failure natychmiast go unieważnia. Circuit Breaker i cache last-known-good to osobne mechanizmy z odrębnymi celami.
- Consul outage sprawdzany jest automatycznie przez mocki; niedostępność rzeczywistego agenta nie jest celowo wymuszana automatycznie, aby nie zatrzymać współdzielonego procesu.
- Testy automatyczne używają mocków i same nie dowodzą dostępności Consula; live status należy sprawdzić w Consul Dashboard lub przez API.

## Zadanie 5 — Distributed Tracing i observability

Tracing oparty jest na OpenTelemetry SDK, instrumentacji FastAPI i HTTPX oraz OTLP/HTTP. Każdy backend dziedziczy logiczne `service.name` z własnego `APP_SERVICE_NAME`; Gateway ma nazwę `api-gateway`. `service.instance.id` jest generowane osobno dla każdej instancji. W3C Trace Context propaguje `traceparent` i `tracestate`, natomiast istniejący `X-Request-ID` pozostaje odrębnym identyfikatorem i jest zachowywany przez Gateway, grade-service i retry. Logi JSON zawierają `service_name`, `request_id`, `trace_id` i `span_id`; ścieżki z ID studenta są redagowane, a body i nagłówki Authorization nie są logowane ani umieszczane w atrybutach spanów. Trace ID nie jest etykietą metryki.

Tracing jest domyślnie wyłączony, aby start aplikacji nie zależał od Jaegera. Po uruchomieniu Dockera włącz Jaegera i ustaw konfigurację dla nowych procesów:

```powershell
.\start-jaeger.ps1
$env:APP_OTEL_TRACING_ENABLED = 'true'
$env:APP_OTEL_EXPORTER_OTLP_ENDPOINT = 'http://127.0.0.1:4318'
$env:APP_OTEL_TRACES_SAMPLER_PROBABILITY = '1.0'
.\start-all.ps1 -StudentInstances 2
```

Obraz `cr.jaegertracing.io/jaegertracing/jaeger:2.23.0` udostępnia UI tylko na loopback `http://127.0.0.1:16686`, OTLP/gRPC na `4317` i OTLP/HTTP na `4318`. Jaeger all-in-one przechowuje ślady w pamięci tymczasowej; nie jest to trwałość produkcyjna. Zmienne środowiskowe są dziedziczone przez procesy uruchomione przez `start-all.ps1`. Skrypt ponownie używa zdrowych już uruchomionych instancji — nie zmienia ich konfiguracji; włącz tracing przed pierwszym startem albo zatrzymaj wyłącznie procesy zarządzane przez projekt przez `.\stop-all.ps1`, a następnie uruchom ponownie. Jaeger nie jest uruchamiany ani zatrzymywany przez `start-all.ps1`/`stop-all.ps1`; `.\stop-jaeger.ps1` zatrzymuje wyłącznie usługę Jaeger tego projektu Compose, bez usuwania kontenera i innych zasobów Docker.

Nie ustawiaj wspólnego `APP_OTEL_SERVICE_NAME` dla wszystkich procesów. Pozostaw tę opcję nieustawioną, aby każda usługa otrzymała własną nazwę logiczną. Jeśli potrzebny jest override, ustawiaj go osobno dla danego procesu. Sam adres eksportera jest adresem bazowym; aplikacja wysyła OTLP do `/v1/traces`. Dla lokalnego endpointu można także ustawić `OTEL_TRACING_ENABLED`, `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT` i `OTEL_TRACES_SAMPLER_PROBABILITY` bez prefiksu `APP_`.

Przykładowy ślad `/api/grades/student/{student_id}` obejmuje automatyczne spany HTTP Gateway i grade-service, wywołania HTTPX, `school.gateway.request`, `school.discovery.resolve`, `school.loadbalancer.select`, `school.student.lookup`, `school.retry.attempt`, `school.student.validate` i `school.grade.response.prepare`. Przy fallbacku rejestrowane są bezpieczne zdarzenia `fallback.activated` albo `fallback.unavailable`. Circuit Breaker emituje zdarzenia zmiany stanów i odrzucenia. Odpowiedź 404 pozostaje błędem aplikacyjnym, a nie awarią infrastruktury. `school_discovery/tracing.py` nie instaluje globalnego `TracerProvider`; provider jest przypisany jawnie do danej aplikacji i klienta HTTPX.

Wysyłaj testowy request i sprawdź Jaegera:

```powershell
.\test-tracing.ps1
.\test-trace-propagation.ps1
```

Zweryfikowany trace live: `84fabc909eea4c11b5a23fdcd1bf4797`, 26 spanów (api-gateway: 10, grade-service: 12, student-service: 4), 26 unikalnych Span ID i jeden Trace ID. Jaeger API v3 potwierdziło relacje HTTPX Gateway → serwer grade-service → HTTPX grade-service → serwer student-service. Czasy spanów: Gateway server `54,798 ms`, Gateway HTTPX `46,695 ms`, grade server `40,519 ms`, grade HTTPX `8,532 ms`, student server `8,532 ms`; cała oś trace’a `54,799 ms`. Wszystkie trzy spany serwerowe zachowały `tracestate=copilot=smoke`. Jedyny rodzic spoza zwróconego trace’a to jawny span klienta testowego na granicy Gateway; pozostałe spany są połączone w jednym grafie.

Wyniki: `test-tracing.ps1`, `test-trace-propagation.ps1`, `test-sampling.ps1`, `test-gateway.ps1`, `test-loadbalancing.ps1 -RequestCount 20` i `test-resilience.ps1` PASS. Pełny pytest: `185 passed` i jedno ostrzeżenie deprecacyjne Starlette/httpx. Round Robin rozdzielił 20 żądań `10/10` między dwie zdrowe instancje. Python 3.12.0, kompilacja, parser PowerShell i `git diff --check` PASS. JMeter: **NOT VERIFIED**.

Pierwotna awaria nie oznaczała niedziałającego eksportera: wcześniejszy skrypt pytał o nieobsługiwane w Jaeger 2.23 `GET /api/traces?service=...`. Test używa teraz dokładnego `GET /api/v3/traces/{trace-id}` i ponawia odczyt, aż Jaeger zwróci wszystkie trzy usługi; OTLP eksportuje batche asynchronicznie, więc wczesne odpowiedzi API mogą być częściowe. Wysyłany jest rzeczywisty W3C `traceparent`/`tracestate`, a wynik sprawdza dokładny Trace ID, parentage, brak zduplikowanych spanów, pojedynczego zewnętrznego rodzica Gateway i request ID w odpowiedzi grade-service.

W zachowanych starszych logach Gateway wystąpił `ConnectionResetError: [WinError 10054]` w callbacku asyncio Proactor po HTTP 200. Nie towarzyszył mu błąd HTTPX ani OTLP, a w najnowszym logu po testach go nie zaobserwowano. Konkretnego źródła zdalnego zamknięcia nie ustalono; nie ma dowodu na błąd aplikacyjny, więc kodu nie zmieniano.

Otwórz Jaeger UI, wybierz usługę `api-gateway` albo `grade-service`, wyszukaj Trace ID i sprawdź drzewo, zdarzenia retry/breaker/fallback oraz czas najwolniejszego spanu. Skrypty nie wypisują odpowiedzi zawierającej dane studenta. `X-Request-ID` służy do korelacji żądania aplikacyjnego i nie zastępuje Trace ID.

Lokalne porównanie próbkowania używa takiej samej liczby żądań i współbieżności dla wartości `1.0`, `0.5` i `0.1`:

```powershell
.\test-sampling.ps1 -Requests 100 -Concurrency 5
```

Ten test działa in-process przez ASGITransport i eksportuje do pamięci; raportuje faktyczną liczbę requestów, root trace/spanów i opóźnienie. Nie łączy się z Jaeger ani nie mierzy ruchu sieciowego. Liczba próbek przy małej próbie może różnić się od oczekiwanego prawdopodobieństwa. Istniejące `test-performance.ps1` pozostaje dodatkowym benchmarkiem HTTPX. Plan Apache JMeter jest w `performance\zadanie5.jmx`; zachowuje limit 5 wątków, ramp-up 2 s i 10 iteracji, nie zapisuje body/response headers i testuje wyłącznie stały punkt wejścia Gateway `8080`. Po zainstalowaniu JMeter można uruchomić:

```powershell
jmeter -n -t performance\zadanie5.jmx -l .runtime\zadanie5.jtl -e -o .runtime\jmeter-report
```

Wszystkie wyniki są osobno opisane w [DEMONSTRACJA_ZADANIE5.md](DEMONSTRACJA_ZADANIE5.md) i [RAPORT_DIAGNOSTYCZNY_ZADANIE5.md](RAPORT_DIAGNOSTYCZNY_ZADANIE5.md). `.\test-observability.ps1 -SkipLiveJaeger` uruchamia testy tracingu i sampling in-process bez Dockera, Consula ani zatrzymywania procesów. `.\test-observability.ps1` dodaje do tego testy live Gateway→Jaeger i wymaga, aby Consul, usługi, Gateway i Jaeger były już uruchomione. Raport nie oznacza testów live jako PASS, jeśli nie znaleziono faktycznie wyeksportowanego śladu.
