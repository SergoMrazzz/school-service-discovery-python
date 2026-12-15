# Demonstracja Zadania 4 — odporność na awarie

Projekt jest demonstracją wzorców Circuit Breaker, Retry i Fallback dla systemu szkolnego zbudowanego wcześniej w ramach zadań 2 i 3. Python, FastAPI, HTTPX i Consul realizują odpowiedniki architektoniczne mechanizmów Spring Cloud i Resilience4j opisanych w poleceniu. Projekt nie używa bibliotek Java ani Resilience4j.

## Architektura i ścieżka żądania

```text
Klient
  -> API Gateway (8080)
  -> grade-service
  -> StudentServiceClient
  -> Consul: zdrowe instancje student-service
  -> student-service
```

Breaker jest lokalny dla procesu i logicznej zależności: w grade-service chroni `grade-service:student-service`, a Gateway utrzymuje odrębny breaker dla każdego backendu. Jedna logiczna operacja obejmuje wewnętrzny failover między zdrowymi instancjami oraz ograniczone próby Retry. Na każdym hopie maksymalna liczba prób HTTP wynosi `RETRY_MAX_ATTEMPTS × liczba zdrowych instancji`; retry Gateway i grade-service są niezależne, ponieważ chronią różne zależności/callerów. Breaker rejestruje końcowy rezultat tej operacji, nie każdą nieudaną instancję oddzielnie. Sukces po failover/retry liczy się jako sukces; wyczerpanie prób jako jeden błąd logiczny. Wywołanie odrzucone w stanie OPEN nie generuje nowej próby do downstream.

Retry ma limit prób obejmujący pierwsze wywołanie, wykładnicze opóźnienie i całkowity budżet czasu operacji. Ponawiane są bezpieczne metody odczytu przy przejściowych błędach 502/503/504. POST nie jest automatycznie ponawiany. Ten sam `X-Request-ID` jest przekazywany przez kolejne próby.

## Circuit Breaker: CLOSED, OPEN i HALF_OPEN

- **CLOSED** — żądania przechodzą; dla ostatnich wywołań liczony jest wskaźnik awarii. Domyślne otwarcie następuje przy progu 50%, po minimum 5 wywołaniach w oknie 10.
- **OPEN** — wywołanie jest odrzucane natychmiast i nie wywołuje chronionego downstream. Po domyślnych 10 sekundach breaker dopuszcza stan HALF_OPEN.
- **HALF_OPEN** — wpuszczane są maksymalnie 2 równoległe próby. Komplet udanych prób zamyka breaker; niepowodzenie ponownie otwiera go.

Uruchom deterministyczną demonstrację stanu i odzyskania:

```powershell
.\test-circuit-breaker.ps1
```

Skrypt używa wstrzykiwanego zegara monotonicznego, więc przejścia stanów są deterministyczne i nie wymagają czekania 10 sekund. Oczekiwane przejścia:

```text
CLOSED -> OPEN -> OPEN_REJECTED -> HALF_OPEN -> CLOSED
```

Odrzucenie OPEN nie zwiększa liczby wywołań chronionego downstream.

## Retry i wykładniczy Backoff

Domyślna konfiguracja: 3 próby łącznie, początkowe opóźnienie 0,2 s, mnożnik 2 i maksymalnie 2 s. Pierwsze dwie symulowane próby demonstracji kończą się błędem połączenia, a trzecia powodzeniem; oczekiwane opóźnienia to `0,2 s` i `0,4 s`.

```powershell
.\test-retry.ps1
```

Tryb włączony i wyłączony wykonują po trzy logiczne wywołania względem tego samego deterministycznego rodzaju awarii. Raportowane są rzeczywiste czasy wykonania tego procesu lokalnego, sukcesy, liczba prób i opóźnienia. To demonstracja kosztu Backoff, nie benchmark HTTP ani usługi produkcyjnej.

## Fallback i graceful degradation

`GET /api/grades/student/{student_id}` zwraca cache last-known-good po błędzie infrastruktury 502/503/504, jeżeli istnieje wcześniej poprawna i zwalidowana odpowiedź dla dokładnego klucza studenta i klasy. Cache ma limit rozmiaru, TTL oparty o zegar monotoniczny i kopiuje typowane wartości. Odpowiedź zdegradowana wskazuje `degraded`, `fallback_used`, `source=last_known_good`, `reason`, `cache_age_seconds` i `request_id`.

Bez cache niedostępność daje 503 lub timeout 504; nieprawidłowa odpowiedź upstream daje 502. Prawdziwy 404 pozostaje 404. POST lookup nie używa cache jako sukcesu i nie jest ponawiany. Cache Gateway dotyczy tylko wybranych GET tras student/grade; żądania z Authorization nie są buforowane ani obsługiwane z fallback cache.

```powershell
.\test-fallback.ps1
```

Demonstracja buduje cache na typowanej przykładowej odpowiedzi, po czym symuluje błąd upstream. Payload nadal jawnie mówi, że źródłem jest poprzednia odpowiedź; dane przykładowe nie są przedstawiane jako świeży odczyt.

## Monitoring

Gateway udostępnia lokalny endpoint:

```powershell
Invoke-RestMethod http://127.0.0.1:8080/_internal/metrics/resilience |
    ConvertTo-Json -Depth 8
```

Zawiera stan i liczniki breakerów, Retry, fallback, failover i ograniczone próbki czasu odpowiedzi (średnia oraz p95). Metryki są process-local i znikają po restarcie. Endpoint odpowiada tylko klientom loopback i nie jest rejestrowany w OpenAPI. Metryki grade-service są dostępne po ustawieniu `APP_ENABLE_DEV_METRICS=true` przed uruchomieniem usługi; konfiguracja odrzuci publikowanie metryk na nie-loopbackowym hoście.

## Odzyskiwanie i kontrolowane awarie

Testy używają `ScriptedFaultTransport` opartego o HTTPX MockTransport. Obsługuje odpowiedzi 500/503, opóźnienie, błąd połączenia i timeout odczytu, a następnie może zwrócić sukces odzyskania. Transport jest jawnie przekazywany w testach; nie jest podłączony do aplikacji produkcyjnej i nie tworzy publicznego endpointu awaryjnego.

```powershell
.\test-resilience.ps1
```

Ten skrypt uruchamia trzy demonstracje i celowany zestaw testów. Pełny test projektu:

```powershell
.\test-all.ps1
```

Testy automatyczne nie zatrzymują współdzielonego agenta Consul. Live scenariusze z rzeczywistym zatrzymaniem instancji powinny być wykonywane wyłącznie po uruchomieniu projektu przez `start-all.ps1`, które zapisuje własne PID-y i tokeny w `.runtime`. Nie zatrzymuj Consula ani procesów uruchomionych poza skryptami projektu.

## Bezpieczne uruchomienie i zamknięcie

1. W osobnym oknie PowerShell uruchom lokalnego Consula, jeżeli nie działa: `consul agent -dev -client=127.0.0.1`.
2. W katalogu repozytorium uruchom `.\start-all.ps1 -StudentInstances 2`.
3. Uruchom testy/demonstrację powyższymi poleceniami. Porty usług pobierane są dynamicznie; Gateway działa na 8080.
4. Zatrzymaj tylko procesy należące do projektu poleceniem `.\stop-all.ps1`. Skrypt nie zatrzymuje agenta Consul.
