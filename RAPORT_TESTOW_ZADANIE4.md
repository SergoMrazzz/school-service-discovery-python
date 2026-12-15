# Raport testów Zadania 4

Raport zawiera wyniki wykonane w bieżącym checkoutcie. Scenariusze oznaczone jako symulowane używają mocków i nie stanowią dowodu działania live z Consulem.

## Środowisko i zakres

- Data wykonania: `2026-12-15` (czas lokalny: `+01:00`).
- Gałąź: `zadanie4-resilience`.
- Python: `3.12.0`.
- Pełny pytest: **167 passed**, `12.19 s`; jeden istniejący Starlette deprecation warning dotyczący `httpx` w `TestClient`.
- Python `compileall`: PASS.
- Parsowanie PowerShell: PASS dla 11 plików `.ps1`.
- Skrypt `test-resilience.ps1`: PASS; ukierunkowany zestaw i demonstracje PASS.

## Wyniki

| Obszar | Rezultat | Charakter |
|---|---|---|
| Circuit Breaker | PASS: `CLOSED -> OPEN -> OPEN_REJECTED -> HALF_OPEN -> CLOSED`; 2 wywołania downstream, 1 odrzucenie OPEN, 1 przejście recovery | Deterministyczny zegar in-process |
| Retry i Backoff | PASS: włączone 9 prób dla 3 operacji, 6 retry, 3/3 sukcesy; opóźnienia `[0.2, 0.4]` s na operację | Błędy połączenia mockowane; rzeczywisty `asyncio.sleep` |
| Retry włączone vs wyłączone | Włączone: 100% sukcesu, średnia `620.420 ms`, p95 `633.140 ms`; wyłączone: 0% sukcesu, średnia `0.032 ms`, p95 `0.042 ms` | 3 operacje na tryb, mockowane awarie; nie jest to benchmark HTTP |
| Fallback last-known-good | PASS: HTTP 200 z `degraded=true`, `fallback_used=true`, `source=last_known_good`, `reason=student_service_unavailable`, `cache_age_seconds=0.0` i typowanym studentem | Poprzedni sukces pochodził z przykładowego, zwalidowanego rekordu |
| HTTPX fault transport | PASS: 500, 503, opóźnienie, ConnectError, ReadTimeout i odpowiedź po odzyskaniu | MockTransport; nie wstrzykiwano awarii do publicznej usługi |
| HTTP 500 | PASS: zachowanie statusu 500; brak retry dla GET; breaker rejestruje błąd; POST wykonuje jedną próbę | Testy klienta i Gateway |
| Testy regresji Zadania 2/3 i nowe testy | **166 passed** w pełnym pytest | Jednostkowe/in-process |
| Python compilation | PASS | `compileall` |
| Parsowanie PowerShell | PASS: 11 skryptów | Parser AST PowerShell |
| Consul | Dostępny; 2 passing `student-service`, po 1 `grade`, `schedule`, `attendance`, `fee`; wszystkie sprawdzone `/health` zwróciły `ok` | Odczyt live, bez modyfikowania usług |
| Gateway normalny request path | PASS: `/health` 200; `GET /api/grades/student/1` zwrócił 200 i zachował `X-Request-ID`; brak studenta zwrócił 404 | Live, read-only |
| Gateway live resilience metrics | **NOT VERIFIED**: `GET /_internal/metrics/resilience` na już działającym Gateway zwrócił 404 | Nie restartowano istniejących procesów w celu przeładowania kodu |
| Live Circuit Breaker open/recovery, Retry/Fallback po awarii | **NOT VERIFIED** | Nie wstrzykiwano live awarii; nie zatrzymywano aktywnych usług ani Consula |
| Live test awarii jednej z dwóch instancji | **NOT RUN** | Istniejące procesy pozostawiono bez zmian |

## Ograniczenia pomiarów

Wbudowana demonstracja Retry mierzy lokalny czas kodu i rzeczywiste oczekiwanie `asyncio.sleep` dla ustalonych mockowanych błędów. W tym wykonaniu Backoff podniósł średnią latencję z `0.032 ms` do `620.420 ms`, ale jednocześnie zmienił sukces z `0/3` na `3/3`; nie jest to benchmark HTTP ani wydajności produkcyjnej. Live kontrola potwierdziła zdrowie obecnych usług oraz zwykłe żądanie przez Gateway, ale metryki resilience na już działającym Gateway były niedostępne. Nie uruchomiono `test-all.ps1`, ponieważ jego live część może restartować i celowo zatrzymywać zarejestrowaną instancję student-service; aktywne procesy pozostawiono nietknięte.
