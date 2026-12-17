# Demonstracja Projektu 2 — Service Discovery

Instrukcja demonstracji pięciu usług szkolnych: Python 3.12+, FastAPI, Uvicorn i Consul. Polecenia zakładają Windows PowerShell 5.1 uruchomiony w katalogu projektu.

## 1. Uruchomienie Consula

Uruchom agenta deweloperskiego w osobnym oknie PowerShell. Jeśli Consul już działa, nie uruchamiaj drugiego:

```powershell
consul agent -dev -client=127.0.0.1
```
Тут Сірьожка,в тебе по іншому 
```powershell
& "C:\Tools\Consul\consul.exe" agent -dev
```

W oknie projektu potwierdź dostępność:

```powershell
Invoke-RestMethod http://127.0.0.1:8500/v1/status/leader
```

Adres można zmienić przez `APP_CONSUL_URL` w `.env`. Tryb `-dev` służy wyłącznie do lokalnej demonstracji.

## 2. Uruchomienie pięciu usług i dwóch instancji student-service

Jeśli środowisko nie jest jeszcze przygotowane:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Uruchom wszystkie pięć usług, w tym dwie niezależne instancje student-service:

```powershell
.\start-all.ps1 -StudentInstances 2
```

Skrypt używa `.venv\Scripts\python.exe`, portów dynamicznych i stanu PID/token w `.runtime\managed-processes.json`. Powinien wypisać dwa różne ID i porty student-service oraz po jednej instancji grade, schedule, attendance i fee. Powtórzenie polecenia powinno zdrowe instancje ponownie wykorzystać, a nie dublować.

Konfiguracja kontroli zdrowia znajduje się w `.env`:

```text
APP_HEALTH_CHECK_INTERVAL=10s
APP_HEALTH_CHECK_TIMEOUT=5s
APP_HEALTH_CHECK_DEREGISTER_AFTER=5m
```

Pięć minut retencji critical pozwala sprawdzić przejście kontroli do stanu krytycznego przed automatycznym usunięciem wpisu.

## 3. Service Discovery

Consul zwraca jedynie zdrowe instancje:

```powershell
Invoke-RestMethod 'http://127.0.0.1:8500/v1/health/service/student-service?passing=true'
```

Lista zawiera dynamiczne porty i identyfikatory instancji. Grade-service przy każdym wywołaniu endpointu discovery odpytuje rejestr ponownie — nie korzysta ze stałej listy adresów.

## 4. Round Robin

Wykonaj sekwencyjny test integracyjny:

```powershell
.\test-loadbalancing.ps1
```

Skrypt wykonuje 20 wywołań `GET /api/grades/student-service`, weryfikuje ID/port odpowiedzi względem bieżących zdrowych wpisów w Consulu i wymaga ruchu do obu instancji. Liczbę żądań można zmienić:

```powershell
.\test-loadbalancing.ps1 -RequestCount 40
```

## 5. Wymuszona awaria, czas wykrycia i failover

Uruchom pełny scenariusz:

```powershell
.\test-failover.ps1
```

Skrypt:

1. Wymaga dokładnie dwóch zdrowych student-service oraz potwierdza, że obie instancje są zarządzane projektem.
2. Wypisuje oba ID/porty i PID-y instancji docelowej.
3. Waliduje PID-y, linię poleceń i token właściciela, a następnie wymusza zakończenie wyłącznie procesu drzewa wybranej instancji. Nie wywołuje deregistracji Consul.
4. Zapisuje znaczniki czasu awarii i wykrycia. Polluje endpoint `passing=true` w ograniczonym czasie; `-DetectionTimeoutSeconds` i `-PollIntervalMilliseconds` pozwalają dostosować granice.
5. Odczytuje stan kontroli z `passing=false` oraz osobno sprawdza, czy wpis nadal istnieje w katalogu. Oczekiwany status kontroli to `critical`; krytyczny wpis może nadal figurować w katalogu.
6. Wysyła kolejne żądania do grade-service i wymaga, aby każde wskazywało pozostałą zdrową instancję, z ograniczeniem `-RequestTimeoutSeconds`.
7. Uruchamia student-service ponownie z nowym tokenem i dynamicznym portem, czeka na nową unikalną rejestrację i Passing, a potem sprawdza ruch Round Robin do obu zdrowych ID.

Wyniki pomiaru są zapisywane w `.runtime\failover-results.json`. Czas jest mierzony podczas danego wykonania; nie należy zakładać konkretnej wartości z góry.

## 6. Consul outage

Testy automatyczne symulują niedostępność rejestru i jego powrót za pomocą mocków HTTPX:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

W scenariuszu symulowanym lokalny `/health` usługi nadal odpowiada, wywołanie grade-service zwraca HTTP 503 podczas awarii registry, a discovery działa ponownie po przywróceniu registry. `test-all.ps1` nie zatrzymuje rzeczywistego Consul: agent może być współdzielony albo uruchomiony poza projektem. Dlatego rzeczywisty outage/recovery Consul jest **NOT VERIFIED** przez tę demonstrację. Nie zatrzymuj współdzielonego agenta w trakcie pokazu.

## 7. Pełny zestaw i zamknięcie

Uruchom automatyczne testy oraz wszystkie live sprawdzenia:

```powershell
.\test-all.ps1
```

Live failure można pominąć, jeśli demonstracja nie powinna kończyć procesu:

```powershell
.\test-all.ps1 -SkipLiveFailover
```

Bezpiecznie zatrzymaj wyłącznie instancje zarejestrowane przez skrypty projektu:

```powershell
.\stop-all.ps1
```

`stop-all.ps1` używa zapisanych PID-ów i tokenów właściciela, wyrejestrowuje zapisane identyfikatory instancji i nie zatrzymuje agenta Consul ani procesów spoza projektu.
