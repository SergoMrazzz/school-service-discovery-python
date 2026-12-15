# Demonstracja Zadania 3 — Load Balancing, RPC i API Gateway

Przewodnik pokazuje pełny przepływ:

`Klient -> API Gateway -> grade-service -> StudentServiceClient -> Consul -> student-service`

Wszystkie backendy to niezależne procesy FastAPI. Consul przydziela im dynamiczne porty, sprawdza `/health`, a Gateway i `grade-service` odkrywają tylko zdrowe instancje. Przykładowe dane szkolne są demonstracyjne; projekt nie używa bazy danych.

## 1. Wymagania i uruchomienie Consula

Wymagane: Python 3.12+, środowisko projektu z zależnościami oraz Consul dla Windows. W pierwszym oknie PowerShell uruchom współdzielony lokalny agent:

```powershell
consul agent -dev -client=127.0.0.1
```

W drugim oknie potwierdź dostępność:

```powershell
Invoke-RestMethod http://127.0.0.1:8500/v1/status/leader
```

Nie zamykaj ani nie zatrzymuj agenta w trakcie pozostałych demonstracji.

## 2. Start pięciu usług i Gateway

W katalogu projektu utwórz venv (jeśli nie istnieje), zainstaluj zależności i uruchom dwie instancje student-service:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\start-all.ps1 -StudentInstances 2
```

Skrypt uruchamia lub ponownie wykorzystuje pięć usług, czeka na zdrowe `/info`, a potem uruchamia Gateway na `http://127.0.0.1:8080`. Porty backendów są przydzielane przez system; nie zakładaj ich wartości. Odczytaj aktualne zdrowe wpisy:

```powershell
$services = 'student-service','grade-service','schedule-service','attendance-service','fee-service'
foreach ($service in $services) {
    $instances = Invoke-RestMethod "http://127.0.0.1:8500/v1/health/service/$service`?passing=true"
    $instances | ForEach-Object {
        [pscustomobject]@{
            Service = $_.Service.Service
            InstanceId = $_.Service.ID
            Address = $_.Service.Address
            Port = $_.Service.Port
            Checks = ($_.Checks.Status -join ',')
        }
    }
}
Invoke-RestMethod http://127.0.0.1:8080/health
```

Oczekiwany Gateway health: `status=ok`, `service=api-gateway`. Consul powinien zwrócić Passing entries dla pięciu usług oraz dwie zdrowe instancje `student-service`.

## 3. Service Discovery i komunikacja deklaratywna

Zademonstruj pobranie typowanych danych przez `grade-service`; nagłówek request ID powinien pojawić się w odpowiedzi i zostać przekazany dalej:

```powershell
$trace = 'demo-' + [guid]::NewGuid().ToString('N')
Invoke-RestMethod `
  -Uri 'http://127.0.0.1:8080/api/grades/student/1?class_name=2A' `
  -Headers @{ 'X-Request-ID' = $trace }

Invoke-RestMethod `
  -Uri 'http://127.0.0.1:8080/api/grades/student/lookup' `
  -Method Post `
  -ContentType 'application/json' `
  -Headers @{ 'X-Request-ID' = $trace } `
  -Body '{"student_id":1,"class_name":"2A"}'
```

Odpowiedzi zawierają dane `student` oraz `request_id`. Nieistniejący student zwraca HTTP `404`; GET istniejącego studenta można wykonać bezpośrednio przez Gateway:

```powershell
Invoke-RestMethod 'http://127.0.0.1:8080/api/students/1?class_name=2A'
```

## 4. Routing Gateway do pięciu usług

Gateway zachowuje istniejące konwencje backendu: student i grade używają tras `/api/...`; schedule mapuje do `/lessons`, attendance do `/attendance`, a fees do `/fees`.

```powershell
.\test-gateway.ps1
```

Skrypt sprawdza health, routing do wszystkich usług, GET i POST, identyfikator żądania, obsługę nieistniejącego studenta, przejście `Gateway -> grade-service -> student-service` oraz odpowiedź `429` z `Retry-After`. Odpowiedzi aplikacyjne `404` i `500` zachowują semantykę upstreamu; timeouty Gateway są mapowane na `504`.

## 5. Load Balancing i zmiany rejestru

Test sekwencyjny wykonuje żądania do grade-service, które odkrywa dwie zdrowe instancje student-service:

```powershell
.\test-loadbalancing.ps1 -RequestCount 20
```

Wyniki wypisują rzeczywiste ID, porty z Consula oraz liczbę wyborów. Sekwencyjne Round Robin powinno użyć obu instancji; przy ruchu równoległym nie należy oczekiwać ścisłego przeplatania odpowiedzi.

## 6. Rate Limiting

Gateway domyślnie dopuszcza 30 żądań w 60 sekund z jednego adresu TCP. Zbadaj próg i nagłówek:

```powershell
.\test-gateway.ps1 -RateLimitProbeCount 40
```

Po przekroczeniu limitu odpowiedź ma HTTP `429` oraz dodatni `Retry-After`; `/health` pozostaje dostępny. Test jednostkowy kontroluje zegar i nie czeka na rzeczywiste 60 sekund. Współbieżne żądania są synchronizowane blokadą procesu. Przy wielu instancjach Gateway wymagany byłby współdzielony magazyn limitów; nie jest częścią projektu.

## 7. Failover i odzyskiwanie

Kontrolowany test awarii może siłowo zakończyć jedną instancję student-service, ale wyłącznie po dopasowaniu PID, tokenu i metadanych w `.runtime\managed-processes.json`:

```powershell
.\test-failover.ps1
```

Skrypt sprawdza, że dwie instancje i procesy są zarządzane przez projekt, zatrzymuje tylko wybraną instancję, czeka na wykluczenie z passing discovery, kieruje żądania do ocalałej instancji, a następnie uruchamia odzyskaną instancję z nowym dynamicznym portem. Nie zatrzymuje Consula ani niezwiązanych procesów. Jeżeli ownership nie jest jednoznaczny, test ma zakończyć się błędem bez wymuszania zatrzymania.

Awaria samego współdzielonego agenta Consul nie jest testowana przez ten skrypt.

## 8. Kontrolowany performance test

Uruchom scenariusze `20/100/500/1000` żądań:

```powershell
.\test-performance.ps1 -Concurrency 25
```

Launcher startuje osobny tymczasowy Gateway na porcie `8081` i ustawia mu jawny limit `2000/60 s` (sumarycznie scenariusze wysyłają 1620 żądań). Limit głównego Gateway na `8080` nie jest wyłączany ani zmieniany. Jeśli port testowy jest zajęty, launcher odmawia startu i nie zatrzymuje jego listenera. Po zakończeniu zostaje zatrzymany wyłącznie proces z pasującym PID, tokenem i poleceniem Gateway. Parametr `-Port` pozwala wskazać inny wolny port.

Raport zawiera łączną liczbę żądań, sukcesy, błędy aplikacyjne i infrastrukturalne, transport errors, rozkład statusów, spodziewane `429` osobno, average/median/p95/p99 latency, RPS oraz statystyki `selectedInstanceId`. Współbieżność jest ograniczona semaforem i pulą połączeń HTTPX. Wynik zależy od środowiska i nie jest gwarancją produkcyjnej przepustowości.

Można też odpytać już działający lokalny endpoint przy jego normalnym limicie:

```powershell
.\.venv\Scripts\python.exe .\test-performance.py `
  --base-url http://127.0.0.1:8080 `
  --concurrency 10
```

## 9. Monitoring

`GET /health` informuje wyłącznie o stanie procesu, `/ready` sprawdza Consul, a loopback-only `GET /_internal/metrics` pokazuje metryki Gateway:

```powershell
Invoke-RestMethod http://127.0.0.1:8080/health
Invoke-RestMethod http://127.0.0.1:8080/ready
Invoke-RestMethod http://127.0.0.1:8080/_internal/metrics | ConvertTo-Json -Depth 8
```

Metryki zawierają request/status counts, średni czas, p95 z ostatnich maksymalnie 5000 żądań, cache Consula, wybrane instancje, downstream failures, failover attempts i pool timeouts. Są przechowywane w pamięci jednego procesu; endpoint zwraca `404` dla adresów klienta spoza loopback. Dane nie obejmują nagłówków autoryzacji ani body.

## 10. Testy i bezpieczne zatrzymanie

Uruchom testy jednostkowe i składnię/kompilację:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m compileall -q school_discovery tests test-performance.py
```

Zatrzymaj wyłącznie procesy zapisane jako zarządzane przez projekt:

```powershell
.\stop-all.ps1
```

Skrypt nie zatrzymuje Consula ani procesów bez pasującego PID i tokenu właściciela. Agent Consul należy zatrzymać ręcznie tylko wtedy, gdy jest to bezpieczne dla innych użytkowników; w tej demonstracji pozostaw go działającego.
