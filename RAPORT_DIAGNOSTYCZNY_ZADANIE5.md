# Raport diagnostyczny Zadania 5

## 1. Cel

Dodano rozproszone śledzenie dla istniejącego systemu szkolnego FastAPI. Implementacja nie zastępuje usług, Gateway, Consula ani mechanizmów odporności Zadania 4. Tracing jest konfigurowalny i domyślnie wyłączony, aby awaria eksportera nie blokowała obsługi żądań.

## 2. Architektura i konfiguracja

Każda aplikacja ma własny `TracerProvider` przypisany jawnie do middleware FastAPI i klienta HTTPX, bez instalowania konkurujących globalnych providerów. Zasób ma osobne `service.name` i `service.instance.id`; domyślna nazwa odpowiada `APP_SERVICE_NAME` (Gateway: `api-gateway`). `ParentBased(TraceIdRatioBased(...))`, `BatchSpanProcessor` i OTLP/HTTP kierują spany do `{OTEL_EXPORTER_OTLP_ENDPOINT}/v1/traces`. Eksporter jest zamykany w lifespanie z ograniczonym flush; wyjątki flush/shutdown są jawnie logowane, ale nie zatrzymują aplikacji.

Konfiguracja:

| Zmienna | Domyślnie | Znaczenie |
|---|---:|---|
| `APP_OTEL_TRACING_ENABLED` / `OTEL_TRACING_ENABLED` | `false` | Włączenie tracingu |
| `APP_OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://127.0.0.1:4318` | Bazowy endpoint OTLP/HTTP |
| `APP_OTEL_TRACES_SAMPLER_PROBABILITY` / `OTEL_TRACES_SAMPLER_PROBABILITY` | `1.0` | Prawdopodobieństwo root trace: 0–1 |
| `APP_OTEL_SERVICE_NAME` / `OTEL_SERVICE_NAME` | niezdefiniowane | Opcjonalny override dla jednego procesu; domyślnie nazwa logiczna aplikacji |

Jaeger all-in-one jest przypięty do obrazu `cr.jaegertracing.io/jaegertracing/jaeger:2.23.0`, porty hosta 16686/4317/4318 są związane z `127.0.0.1`. Storage jest ulotne i przeznaczone tylko do laboratorium. Kontenery uruchamiają/zatrzymują osobne skrypty Compose; skrypty usług nie zarządzają Jaegerem ani Consulem.

## 3. Propagacja Trace Context i logi

W3C Trace Context odczytuje i przekazuje `traceparent` oraz `tracestate`. Test end-to-end wykorzystuje testowe aplikacje w jednym procesie i mockowane discovery: External Client → API Gateway → grade-service → StudentServiceClient → student-service. Wszystkie spany miały ten sam zadany Trace ID; Span ID były unikalne, a spany serwera grade/student miały jako rodzica odpowiedni span HTTPX Gateway/grade. `X-Request-ID` zachowano oddzielnie i zweryfikowano na odpowiedzi. Wynik to test in-memory, nie trace zaobserwowany w Jaeger.

Filtr logowania oparty na contextvars dopisuje `trace_id`, `span_id`, `request_id` i `service_name` bez mieszania kontekstu współbieżnych żądań. Logi/trace nie zapisują body, Authorization ani surowego query; ID w ścieżkach studenta jest redagowane. Uvicorn access log został wyłączony, by uniknąć logowania surowych ścieżek. Trace ID nie trafia do etykiet metryk o wysokiej kardynalności. Dotychczasowe procesowe metryki zachowano; korelacja operacyjna jest przez nazwę usługi, czas, logi i trace.

## 4. Spany, błędy i odporność

Oprócz instrumentacji FastAPI/HTTPX dodano spany `school.gateway.request`, `school.discovery.resolve`, `school.loadbalancer.select`, `school.student.lookup_with_fallback`, `school.student.lookup`, `school.student.validate` i `school.grade.response.prepare`. Każda próba retry ma `school.retry.attempt`, numer próby i bezpieczne zdarzenia backoff/sukces/wyczerpanie; czas spanu logicznego obejmuje całą operację. Nie wprowadzono ponownego zliczania błędów Circuit Breaker.

Circuit Breaker emituje przejścia CLOSED→OPEN, OPEN→HALF_OPEN i HALF_OPEN→CLOSED, ponowne otwarcie po nieudanej próbie oraz odrzucenie wywołania. Zdarzenie zawiera zależność i klasyfikację awarii. Fallback last-known-good jest oznaczony jako użyty ze źródłem i bezpiecznym powodem; brak wartości cache tworzy zdarzenie unavailable i status błędu. 404 nie jest oznaczane jako błąd infrastrukturalny. Atrybuty nie zawierają treści wyjątku, rekordów studentów, sekretów ani tokenów.

## 5. Wyniki automatyczne i sampling

Pełny pytest: **185 passed**, jedno ostrzeżenie Starlette o deprecacji `httpx` w `TestClient`. Testy obejmują konfigurację, in-memory exporter, W3C extraction/injection i tracestate, FastAPI + HTTPX, asynchroniczną izolację log context, hierarchię Gateway/grade/student, unikalne Span ID, statusy 404/500/503, retry spans, Circuit Breaker events, fallback, redakcję ścieżek i awarię eksportera. Testy jednostkowe nie wymagają Dockera ani Jaegera.

Kontrolowane opóźnienie fault-injection korzysta teraz z monotonicznego deadline loop, aby Windows timer coarse wake-up nie zakończył sztucznego opóźnienia przed skonfigurowanym limitem. Dedykowane testy oraz końcowy pełny pytest przeszły.

Próba porównawcza wykonana po 10 pominiętych żądaniach rozgrzewkowych na ustawienie, po 100 żądań pomiarowych i concurrency 5. W całości użyto lokalnego ASGITransport, instrumentacji FastAPI/HTTPX i in-memory exporter:

| Prawdopodobieństwo | Żądania | Root trace zapisane | Spany wyeksportowane in-memory | Udział trace | Średnia ms | p95 ms |
|---:|---:|---:|---:|---:|---:|---:|
| 1.0 | 100 | 100 | 400 | 100% | 4,387 | 6,363 |
| 0.5 | 100 | 46 | 184 | 46% | 3,867 | 5,855 |
| 0.1 | 100 | 10 | 40 | 10% | 3,087 | 4,766 |

To rzeczywisty wynik pojedynczego krótkiego uruchomienia, nie benchmark sieciowy. Próbki finite mogą różnić się od prawdopodobieństwa. Latencja in-process jest wrażliwa na scheduler/cache i kolejność wariantów; bez kontrolowanego baseline’u OTLP nie stanowi wiarygodnej estymacji kosztu telemetrycznego. Liczba eksportowanych spanów obejmuje spany klienckie, serwerowe i odpowiedzi ASGI. Nie jest to liczba trace’ów widocznych w Jaeger.

## 6. Wydajność, trace timeline i diagnoza

Plan JMeter jest przygotowany jako `performance/zadanie5.jmx`: 5 wątków, 2 s ramp-up, 10 iteracji, łącznie 50 żądań `GET /api/grades/student/1` przez Gateway. Plan sprawdza HTTP 200 i nie zapisuje response body/nagłówków. Apache JMeter nie był dostępny, więc wykonanie planu: **NOT VERIFIED**. Istniejący Python/HTTPX benchmark Zadania 4 nie został uruchomiony ponownie jako pomiar Zadania 5.

Live trace w Jaeger: **`84fabc909eea4c11b5a23fdcd1bf4797`**, 26 spanów (api-gateway 10, grade-service 12, student-service 4), 26 unikalnych Span ID. Wszystkie spany mają ten sam Trace ID. Zweryfikowane relacje parent–child:

| Span | Span ID | Parent Span ID | Czas |
|---|---|---|---:|
| api-gateway HTTP server | `3ca484d122c9a056` | `01504c4929dd4b30` (zewnętrzny test client) | 54,798 ms |
| api-gateway HTTPX client | `acfcd5e6f746a0a1` | span wewnętrzny Gateway | 46,695 ms |
| grade-service HTTP server | `8230095dd0cc8b28` | `acfcd5e6f746a0a1` | 40,519 ms |
| grade-service HTTPX client | `dc18d3fc4c8533dc` | span wewnętrzny grade-service | 8,532 ms |
| student-service HTTP server | `fe86bd96dc309331` | `dc18d3fc4c8533dc` | 8,532 ms |

Oś czasu trace’a wyniosła **54,799 ms**. Jedynym rodzicem spoza eksportowanego trace’a jest syntetyczny span klienta przekazany w początkowym `traceparent`; każdy pozostały rodzic istnieje w tym samym trace. Serwerowe spany trzech usług zachowały `tracestate=copilot=smoke`. Test potwierdził też odrębny `X-Request-ID` w nagłówku odpowiedzi Gateway i polu `request_id` odpowiedzi grade-service.

Pierwotna awaria testu nie wskazywała na exporter: skrypt odpytywał nieobsługiwane w Jaeger 2.23 `GET /api/traces?service=...` zamiast dokładnego endpointu v3 `GET /api/v3/traces/{trace-id}`. Po zmianie API drugą przyczyną przedwczesnego FAIL była asynchroniczna eksportacja batchy — pierwsza odpowiedź v3 może zawierać tylko część usług. Polling czeka teraz na wszystkie trzy wymagane nazwy usług, zanim sprawdzi komplet spanów, relacje i rodzica zewnętrznego.

Porównanie scenariuszy normal/delay/retry/breaker/fallback nie było wykonywane live; fault injection i odporność sprawdzono deterministycznymi testami/mockami. JMeter plan jest przygotowany, ale jego wykonanie pozostaje **NOT VERIFIED**.

## 7. Status live i ograniczenia

| Weryfikacja | Status |
|---|---|
| OpenTelemetry runtime, OTLP/HTTP i Jaeger trace lookup | **PASS**; trace `84fabc909eea4c11b5a23fdcd1bf4797` |
| Trace Gateway→grade-service→student-service, W3C parentage/tracestate | **PASS**; 26 spanów, kompletna hierarchia |
| `test-tracing.ps1` / `test-trace-propagation.ps1` | **PASS**; exact Trace ID, trzy usługi, request ID |
| Jaeger UI/API i Consul API dostępne | **PASS**; Jaeger `16686`/OTLP `4318`, Consul `8500` |
| Consul passing health | **PASS**; 2 student-service i po 1 z czterech pozostałych backendów |
| Gateway routing i request ID | **PASS**; wszystkie pięć usług, GET/POST, 404 i 429 |
| Service Discovery / Round Robin | **PASS**; 20 żądań, 10/10 przez dwie zdrowe instancje |
| Circuit Breaker, Retry, Fallback i fault-injection tests | **PASS**; deterministyczna demonstracja i 90 testów celowanych |
| Python 3.12.0, kompilacja, parser PowerShell, `git diff --check` | **PASS** |
| Pełny pytest | **PASS**; 185 passed, jedno ostrzeżenie deprecacyjne |
| Live fault injection oraz JMeter | **NOT VERIFIED** |

Procesy aplikacyjne należące do projektu uruchomiono ponownie z tracingiem włączonym (`APP_OTEL_TRACING_ENABLED=true`, endpoint `http://127.0.0.1:4318`, sampling `1.0`); współdzielonego agenta Consul ani Jaegera nie restartowano. Lokalny ignorowany `.env` miał wcześniej tracing wyłączony i został ustawiony na `true`; `.env.example` zachowuje bezpieczny domyślny stan `false`. Gateway `/health` i `/ready` odpowiadają poprawnie, a wszystkie pięć usług ma passing health w Consulu.

W zachowanych starszych logach Gateway wystąpił `ConnectionResetError: [WinError 10054]` w callbacku `_ProactorBasePipeTransport._call_connection_lost` podczas `socket.shutdown`, po zakończonych odpowiedziach HTTP 200. Nie znaleziono towarzyszących błędów HTTPX ani OTLP; w najnowszym logu po testach błąd nie wystąpił. Źródła zdalnego zamknięcia nie da się ustalić na podstawie tych logów, a brak dowodu na defekt aplikacji, więc kodu nie zmieniano.

## 8. Wnioski

Eksport do Jaegera i pełna propagacja przez trzy usługi zostały potwierdzone prawdziwym Trace ID, 26 spanami, parentage i pomiarami czasów. Live testy Gateway, discovery i load balancing oraz jednostkowe testy odporności przeszły. Pozostałe ograniczenia: JMeter i scenariusze awarii live nie zostały wykonane; `WinError 10054` pozostaje nieprzypisanym, niereprodukowanym w najnowszym logu zdarzeniem zamknięcia socketu.
