# Porównanie klientów HTTP

Dokument porównuje dwa sposoby komunikacji `grade-service` z `student-service` w tym projekcie. Nie przypisuje żadnemu wariantowi przewagi wydajnościowej — nie wykonano benchmarku tych implementacji.

## A. Bezpośredni HTTPX

Endpoint `GET /api/grades/student-service` w `school_discovery/app.py` jawnie pobiera zdrowe instancje z Consula, wybiera je przez `RoundRobinLoadBalancer`, składa URL z adresu i portu zwróconego przez rejestr oraz wykonuje żądanie współdzielonym `httpx.AsyncClient`.

Ten styl pokazuje dokładnie, jak działa Service Discovery i failover. Jednocześnie kod endpointu odpowiada za szczegóły transportu, sprawdzenie odpowiedzi `/info`, wykluczenie nieudanych instancji i błędy HTTP. Jest użyteczny w demonstracji infrastruktury, ale szczegóły sieciowe są widoczne w logice endpointu.

## B. Typowany `StudentServiceClient`

`school_discovery/student_client.py` udostępnia metody domenowe:

- `get_student(student_id=1, class_name="2A")` — GET z parametrem ścieżki i opcjonalnym parametrem query.
- `lookup_student(StudentLookupRequest(...))` — POST z walidowanym modelem żądania.

Klient sam korzysta z istniejącego `ConsulClient`, TTL cache, `RoundRobinLoadBalancer` i współdzielonego `httpx.AsyncClient`. Składa adres wybranej instancji, przekazuje `X-Request-ID`, waliduje odpowiedź jako `StudentResponse` i ogranicza failover do bezpiecznego GET. POST nie jest automatycznie ponawiany. Zasoby transportowe tworzy i zamyka lifespan FastAPI; sam wrapper klienta nie tworzy własnej puli połączeń.

## Zestawienie architektoniczne

| Obszar | Bezpośredni HTTPX | Typowany klient |
|---|---|---|
| Czytelność | Kod endpointu pokazuje discovery, wybór i szczegóły HTTP. | Endpoint wywołuje metodę o nazwie domenowej; transport pozostaje w kliencie. |
| Rozdzielenie odpowiedzialności | Endpoint łączy logikę orkiestracji z obsługą sieci. | `StudentServiceClient` obsługuje discovery, adresowanie, timeouty, retry i walidację odpowiedzi. |
| Typowanie | Odpowiedź HTTP jest parsowana i sprawdzana ręcznie. | Pydantic `StudentResponse` waliduje odpowiedź; request POST używa `StudentLookupRequest`. |
| Testowalność | Testy muszą znać implementację endpointu i mockować klienta HTTP. | Klient można testować niezależnie przez `httpx.MockTransport` i wstrzyknąć do aplikacji. |
| Błędy | Endpoint mapuje błędy konkretnego połączenia. | Klient klasyfikuje brak instancji, timeout, błąd transportu i błędną odpowiedź; API mapuje je na status HTTP. |
| Timeouty | Ustawia je współdzielony `AsyncClient`. | Klient korzysta z tej samej puli i konfiguracji connect/read/pool; nie tworzy osobnego klienta. |
| Service Discovery | Jawnie wywoływane w kodzie endpointu. | Ukryte za metodami klienta, ale nadal oparte o tę samą integrację Consul i cache. |
| Utrzymanie | Proste dla pojedynczej, demonstracyjnej integracji. | Ułatwia ponowne użycie i utrzymanie kontraktu, jeśli liczba wywołań rośnie. |

Oba warianty korzystają z HTTPX, Consula, cache i Round Robin. Typowany klient zmienia organizację kodu, a nie protokół ani mechanizm równoważenia obciążenia. Aktualne testy automatyczne weryfikują zachowanie funkcjonalne; przedstawione tu różnice dotyczą struktury i odpowiedzialności kodu.
