# Demonstracja Zadania 5 — Distributed Tracing

Scenariusz dla prowadzącego: pokazuje propagację W3C Trace Context przez API Gateway i mikrousługi, bez zmieniania architektury zadań 2–4.

## 1. Wymagania i uruchomienie

Wymagane są Python 3.12, zależności projektu, HashiCorp Consul oraz Docker Desktop. JMeter jest opcjonalny do uruchomienia planu obciążeniowego. Tracing musi być włączony przed startem procesów; Jaeger jest odrębnym, lokalnym kontenerem.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\start-jaeger.ps1
$env:APP_OTEL_TRACING_ENABLED = 'true'
$env:APP_OTEL_EXPORTER_OTLP_ENDPOINT = 'http://127.0.0.1:4318'
$env:APP_OTEL_TRACES_SAMPLER_PROBABILITY = '1.0'
.\start-all.ps1 -StudentInstances 2
```

Jeśli procesy projektu są już uruchomione i zarządzane przez `start-all.ps1`, konfiguracja środowiska nie zmieni ich w locie. Można je bezpiecznie zatrzymać przez `.\stop-all.ps1` i uruchomić ponownie; skrypt nie zatrzymuje agenta Consul. Niezarządzane instancje nie są restartowane. Gateway nasłuchuje na `127.0.0.1:8080`, a porty backendów są dynamiczne.

Jaeger UI: <http://127.0.0.1:16686>. OTLP/HTTP: `127.0.0.1:4318`; OTLP/gRPC: `127.0.0.1:4317`. Porty hosta są przypisane wyłącznie do loopback. All-in-one używa pamięci ulotnej, więc restarty usuwają ślady.

## 2. Żądanie i korelacja

Wygeneruj żądanie przez Gateway i zweryfikuj, że Trace ID rzeczywiście pojawił się w Jaeger:

```powershell
.\test-tracing.ps1
```

Następnie wyślij poprawny W3C `traceparent` wraz z oddzielnym request ID:

```powershell
.\test-trace-propagation.ps1
```

Każdy skrypt ma limit czasu, nie wypisuje odpowiedzi zawierającej rekord studenta i kończy się kodem błędu, jeżeli Gateway zwróci status inny niż oczekiwany lub dokładny trace nie będzie widoczny w Jaeger. Zmienna `X-Request-ID` pozostaje identyfikatorem żądania aplikacyjnego; Trace ID i Span ID pochodzą z W3C Trace Context.

W Jaeger wybierz `api-gateway` albo `grade-service`, otwórz znaleziony trace i przejrzyj drzewo spanów. W zależności od działania requestu przykładowe spany to:

- automatyczne spany HTTP FastAPI i HTTPX;
- `school.gateway.request`;
- `school.discovery.resolve` oraz `school.loadbalancer.select`;
- `school.student.lookup`, `school.student.validate` i `school.grade.response.prepare`;
- `school.retry.attempt` dla każdej rzeczywistej próby;
- zdarzenia zmian Circuit Breaker i `fallback.activated` albo `fallback.unavailable`.

Porównaj znaczniki czasu spanów, rodzica i dziecko. Atrybuty nie zawierają rekordów studenta, body, Authorization ani surowych wartości query. Ścieżki z ID studenta są redagowane. Logi JSON procesu zawierają `service_name`, `request_id`, `trace_id` i `span_id`; nie dodawaj danych osobowych do własnych request ID.

## 3. Błędy, retry, breaker i fallback

Automatyczne testy używają transportów mockowanych i in-memory span exporterów; ich błędy są kontrolowane w testach i nie są publicznym endpointem fault injection. Uruchom:

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_tracing.py tests\test_student_client.py tests\test_gateway.py -q
.\test-resilience.ps1
```

Testy pokrywają propagację, niepowtarzalne Span ID, hierarchię rodzic–dziecko, timeout/HTTP 5xx, retry, przejścia stanów Circuit Breaker, request ID oraz dostępny i niedostępny fallback. Aplikacyjne 404 nie jest oznaczane jako awaria infrastruktury. W środowisku live nie wstrzykuje się awarii, nie zatrzymuje usług ani współdzielonego agenta Consul. Bezpieczna demonstracja na działającym środowisku obejmuje zwykły request; zdarzenia awarii należy omawiać na podstawie testów mockowanych, chyba że prowadzący udostępni odizolowane instancje testowe.

## 4. Próbkowanie i JMeter

Trzy poziomy próbkowania można porównać bez sieci, Consula lub Jaegera:

```powershell
.\test-sampling.ps1 -Requests 100 -Concurrency 5
```

Wyniki zawierają liczbę requestów, root trace, spanów oraz lokalne średnie i p95. Każdy wariant wykonuje 10 requestów rozgrzewkowych pomijanych w wynikach. To pomiar in-process przez ASGITransport z exporterem pamięciowym, nie pomiar produkcyjnego kosztu OTLP ani liczby śladów w Jaeger. Przy skończonej liczbie próbek obserwowany udział może odbiegać od skonfigurowanej wartości.

Plan JMeter `performance\zadanie5.jmx` używa 5 wątków, ramp-up 2 s i 10 żądań na wątek przez Gateway. Sprawdza status 200 i nie zapisuje danych response body ani nagłówków. Po instalacji JMeter i uruchomieniu wszystkich usług:

```powershell
jmeter -n -t performance\zadanie5.jmx -l .runtime\zadanie5.jtl -e -o .runtime\jmeter-report
```

Taki plan daje 50 żądań i jest ograniczony do portu wejściowego Gateway; nie zmienia portów usług. Nie uruchamiaj go wobec publicznego ani współdzielonego środowiska.

## 5. Zatrzymanie

Zatrzymuj tylko procesy należące do projektu i kontener Jaegera:

```powershell
.\stop-all.ps1
.\stop-jaeger.ps1
```

`stop-all.ps1` nie zatrzymuje Consula. `stop-jaeger.ps1` zatrzymuje tylko usługę `jaeger` w projekcie Compose `school-observability`; zachowuje kontener i nie usuwa wolumenów ani kontenerów innych projektów.

## Status weryfikacji tego checkoutu

- **Unit/in-memory:** PASS; `185` testów pytest zakończonych powodzeniem, w tym test pełnej ścieżki Gateway → grade-service → StudentServiceClient → student-service z jednym Trace ID i osobnymi Span ID.
- **Mock integration:** PASS dla FastAPI/HTTPX, discovery, request ID, błędów, retry, Circuit Breaker, fallback i eksportera in-memory.
- **Live Jaeger i OTLP:** PASS; Trace ID `84fabc909eea4c11b5a23fdcd1bf4797`, 26 spanów (api-gateway 10, grade-service 12, student-service 4), wszystkie 26 Span ID unikalne.
- **Rodzicielstwo i W3C:** PASS; Gateway HTTPX `acfcd5e6f746a0a1` → grade server `8230095dd0cc8b28` → grade HTTPX `dc18d3fc4c8533dc` → student server `fe86bd96dc309331`. Serwerowe spany zachowały `tracestate=copilot=smoke`; `X-Request-ID` pozostał odrębny i dotarł do odpowiedzi grade-service. Jedyny rodzic spoza śladu to syntetyczny klient testowy przed Gateway.
- **Pomiar trace:** Gateway server `54,798 ms`, Gateway HTTPX `46,695 ms`, grade server `40,519 ms`, grade HTTPX `8,532 ms`, student server `8,532 ms`; pełna oś trace’a `54,799 ms`.
- **Live testy:** `test-tracing.ps1`, `test-trace-propagation.ps1`, `test-sampling.ps1`, `test-gateway.ps1` i `test-loadbalancing.ps1 -RequestCount 20`: PASS. Consul zgłaszał dwie zdrowe instancje student-service i po jednej pozostałych usług; Round Robin rozdzielił 20 żądań `10/10`.
- **Resilience i kontrole:** `test-resilience.ps1` PASS; 90 testów celowanych. Pełny pytest `185 passed`, jedno ostrzeżenie deprecacyjne Starlette/httpx. Python `3.12.0`, kompilacja, składnia PowerShell i `git diff --check`: PASS.
- **Diagnoza pierwotnego FAIL:** stary smoke test pytał o nieobsługiwane w Jaeger 2.23 `/api/traces?service=...`. Po przejściu na API v3 exact lookup skrypt nadal mógł zobaczyć tylko pierwszy batch; teraz czeka do 60 s na wszystkie trzy usługi oraz weryfikuje pełną relację rodzic–dziecko przed PASS.
- **Gateway WinError 10054:** zachowane starsze logi pokazują Proactor `ConnectionResetError` po HTTP 200; błędów HTTPX/OTLP nie znaleziono, a najnowszy log po testach jest czysty. Przyczyna zamknięcia przez zdalną stronę nieustalona; bez dowodu defektu kodu nie zmieniano.
- **JMeter:** plan utworzony, wykonanie NOT VERIFIED.
