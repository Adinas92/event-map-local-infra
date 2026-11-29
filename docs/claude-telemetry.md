# Telemetria zużycia Claude Code

Lokalny kolektor OpenTelemetry zapisuje zużycie tokenów i koszt sesji Claude Code z podziałem na model, sesję i sub-sesję. Dane służą do porównania kosztu i wyniku ról harnessu Event Map; agreguje je `event-map-usage` z [event-map-tools](https://github.com/Adinas92/event-map-tools). Zasady stopki pomiaru opisuje [usage.md](https://github.com/Adinas92/event-map-docs/blob/main/.agents/skills/workflow-impl/references/usage.md) w wiki.

Kolektor to osobny projekt Compose `event-map-telemetry`, niezależny od stacku aplikacji. Nie zbiera telemetrii produktu.

## Uruchomienie

```bash
make telemetry-up       # start kolektora na 127.0.0.1:4318
make telemetry-status   # stan kontenera i plików danych
make telemetry-logs     # ostatnie logi kolektora
make telemetry-down     # zatrzymanie; dane zostają
```

| Zmienna | Domyślnie | Znaczenie |
| --- | --- | --- |
| `EVENT_MAP_TELEMETRY_DIR` | `~/.local/share/event-map/telemetry` | Prywatny katalog danych poza repo, tworzony z prawami `0700`. |
| `CLAUDE_OTEL_HTTP_PORT` | `4318` | Port OTLP/HTTP na `127.0.0.1`. |
| `TELEMETRY_UID`, `TELEMETRY_GID` | `id -u`, `id -g` | Użytkownik kontenera, aby katalog `0700` był zapisywalny. |

`EVENT_MAP_TELEMETRY_DIR` ustawiasz w powłoce albo jako `make telemetry-up EVENT_MAP_TELEMETRY_DIR=...`; Makefile eksportuje go z pierwszeństwem przed `.env`. Port można ustawić także w `.env`.

Makefile zawsze podaje `-p event-map-telemetry`. Bez tego `COMPOSE_PROJECT_NAME` z `.env` dołączyłby kolektor do projektu stacku aplikacji.

Obraz `otel/opentelemetry-collector-contrib:0.165.0` jest przypięty digestem w [compose.telemetry.yaml](../compose.telemetry.yaml). Konfiguracja jest w [config/otel-collector/claude-telemetry.yaml](../config/otel-collector/claude-telemetry.yaml).

## Konfiguracja klienta

Claude Code ignoruje eksportery `OTEL_*` w projektowym `.claude/settings.json`, więc ustawienia należą do `~/.claude/settings.json` użytkownika (klucz `env`) albo do środowiska powłoki. Zmiana tego pliku jest zmianą konfiguracji maszyny i wymaga zgody jej właściciela.

```json
{
  "env": {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "OTEL_METRICS_EXPORTER": "otlp",
    "OTEL_LOGS_EXPORTER": "otlp",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
    "OTEL_METRICS_INCLUDE_ACCOUNT_UUID": "false"
  }
}
```

Nie włączaj `OTEL_LOG_USER_PROMPTS`, `OTEL_LOG_TOOL_DETAILS`, `OTEL_LOG_TOOL_CONTENT`, `OTEL_LOG_ASSISTANT_RESPONSES` ani `OTEL_LOG_RAW_API_BODIES`. Gdy kolektor nie działa, klient pomija eksport, a sesja pracuje dalej; ten okres nie ma danych. Proxy HTTP w środowisku wymaga `127.0.0.1` w `NO_PROXY`.

## Zapisywane dane

Kolektor przepuszcza tylko:

- metryki `claude_code.token.usage` (`type`: `input`, `output`, `cacheRead`, `cacheCreation`) i `claude_code.cost.usage` (USD),
- zdarzenia `api_request` z liczbą tokenów, kosztem i czasem zapytania.

Każdy rekord jest zredukowany do listy dozwolonych atrybutów: `session.id`, `prompt.id`, `model`, `query_source`, `agent_id`, `parent_agent_id`, `agent.name`, `skill.name`, `effort`, `speed`, liczby tokenów, `cost_usd`, `duration_ms`, znacznik czasu i wersja klienta (`service.version`). Kolektor usuwa `user.email`, `user.account_uuid`, `organization.id`, `terminal.type` i każdy inny atrybut spoza listy oraz czyści treść zdarzenia. Pozostałe zdarzenia, m.in. `user_prompt` i `tool_result`, są odrzucane.

Plik `claude-usage.jsonl` ma format OTLP JSON, po jednym eksporcie w linii. Rotacja następuje co 50 MB; kolektor trzyma 20 kopii, najwyżej 365 dni. `event-map-usage` czyta cały katalog, razem z kopiami po rotacji. `cost_usd` to szacunek klienta, a nie faktura. Identyfikatory sesji i agentów są danymi roboczymi: nie wklejaj ich do PR, trackera ani wiki.

Sub-sesja (narzędzie Agent) ma w zdarzeniach `agent_id` zgodny z `agentId` z wyniku narzędzia oraz `query_source` w postaci `agent:<rodzaj>:<nazwa>`. Główny wątek nie ma `agent_id`. Zagnieżdżona sub-sesja ma dodatkowo `parent_agent_id`. Dzięki temu zużycie sub-sesji nie wlicza się drugi raz do orkiestratora. Nazwy atrybutów i to zachowanie sprawdzono na Claude Code 2.1.332; po aktualizacji klienta powtórz [sprawdzenie](#sprawdzenie) i porównaj atrybuty zdarzenia.

## Sprawdzenie

1. `make telemetry-up`, następnie krótka sesja `claude -p "Reply with ok"` z ustawieniami klienta.
2. Po kilku sekundach `make telemetry-status` pokazuje `claude-usage.jsonl`.
3. `event-map-usage --tasks <repo>/.ai/tasks --telemetry "$EVENT_MAP_TELEMETRY_DIR"` pokazuje zdarzenia jako `unassigned`, dopóki stopka zadania ich nie przypisze.

Testy kontraktu: `python3 -m unittest tests.test_telemetry -v`. Nie wymagają Dockera i nie dowodzą działania runtime.
