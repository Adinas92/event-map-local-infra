# Event Map Local Infra

Repozytorium uruchamia pełny lokalny stack projektu Next To You / Event Map:

- PostgreSQL + PostGIS (bazy `events` i `next_to_you`),
- Qdrant,
- Redis,
- MailHog,
- `event-ai`,
- `next-to-you`,
- `next-to-you-ui`,
- Playwright uruchamiany w kontenerze na żądanie.

To repo odpowiada za lokalne uruchomienie usług. [Wiki Event Map](https://github.com/Adinas92/event-map-docs) jest źródłem wiedzy o produkcie, architekturze, ADR, standardach i procesach; zacznij od [indeksu wiki](https://github.com/Adinas92/event-map-docs/blob/main/docs/README.md), a przy pracy agentowej od [indeksu LLM](https://github.com/Adinas92/event-map-docs/blob/main/docs/llm/index.md).

## Wymagania

- Docker Engine/Desktop z działającym `docker compose`.
  Podman pozostaje opcjonalnym silnikiem wymagającym osobnej walidacji runtime.
- Python 3.10+ i Git do nowego adaptera E2E.
- `make` oraz powłoka zgodna ze skryptami `bin/`.
- Sąsiednie checkouty trzech repozytoriów kodu (lub ich ścieżki w `.env`).
- Wolne porty z `.env.example`; pierwszy build i pobranie modelu embeddingowego wymagają połączenia z siecią.

## Wymagany układ repozytoriów

```text
Projects/
├── event-map-local-infra/
├── event-map-docs/
├── event-ai/
├── next-to-you/
└── next-to-you-ui/
```

Ścieżki można nadpisać w lokalnym `.env`; wzór znajduje się w `.env.example`.

## Szybki start

```bash
make setup
make up
make status
```

`make setup` tworzy lokalne `.env`, katalogi sekretów, generuje klucz JWT i
pokazuje pełną tabelę oczekiwanych nazw jako `SET` albo `MISSING`.

`make up` wykonuje kolejno:

1. kontrolę `.env` (nieistniejące ścieżki `*_PATH`, dostawca LLM inny niż `anthropic`),
2. pobranie albo weryfikację przypiętej konfiguracji LOCAL z OCI Vault dla `event-ai`,
   `next-to-you` i `next-to-you-ui` oraz skopiowanie do lokalnego katalogu sekretów
   wartości wspólnych z DEV (`LLM_API_KEY`, `IMAGE_API_KEY`, Google OAuth) i
   lokalnego klucza `CARTO_BASEMAPS_API_KEY`,
3. kontrolę kompletu `make secrets-check PROFILE=full-ai` (brak klucza LLM albo klientów
   `oauth-local` zatrzymuje start; bez klucza: `EVENT_MAP_AI_MODE=deterministic` albo `off`),
4. start stacku, odtworzenie serwisów ze zmienioną konfiguracją, seed danych referencyjnych
   (miasta i role, serwis `reference-seed`, także przy `SEED=0`) i oczekiwanie na healthchecki,
5. seed 553 syntetycznych wydarzeń z datami od jutra na co najmniej 30 dni i 13 fikcyjnych
   ofert reklamowych (`make seed-synthetic`);
   pierwszy seed trwa ok. 4 min (embeddingi), ponowny ok. 2 min, `SEED=0` go pomija.

| Przełącznik | Działanie |
| --- | --- |
| `SEED=0` | bez seeda wydarzeń (miasta i role nadal się seedują) |
| `EVENT_MAP_AI_MODE=off` | stack bez `event-ai` i Qdrant, bez seeda wydarzeń ([niżej](#tryb-bez-ai-local)) |
| `CONFIG_SOURCE=local` | bez OCI: tylko lokalny katalog sekretów (`make secrets-set`) |
| `CONFIG_FALLBACK=last-valid` | przy błędzie OCI ostatnia ważna, pobrana wcześniej generacja |
| `CONFIG_OVERWRITE=1` | nadpisuje plik zmieniony ręcznie wartością z OCI |

Bez przełącznika błąd OCI zatrzymuje `make up` przed startem kontenerów i podaje
krok oraz komendę naprawy, np. odnowienie sesji `oci session authenticate`.
Szczegóły i jednorazowe założenie bundle LOCAL: [docs/oci-configuration.md](docs/oci-configuration.md).
`make config-sync` wykonuje wyłącznie krok 2.

Usługi:

| Usługa | Adres |
| --- | --- |
| UI | http://localhost:4200 |
| next-to-you | http://localhost:8100 |
| event-ai | http://localhost:8000 |
| Qdrant | http://localhost:6333/dashboard |
| MailHog | http://localhost:8025 |

## Sekrety

Sekretów nie zapisujemy w `.env`, Compose ani Git. Domyślny katalog to
`~/.config/event-map/secrets`; można go zmienić przez `EVENT_MAP_SECRETS_DIR`.
`CARTO_BASEMAPS_API_KEY` jest wyjątkiem nazewniczym: trafia do przeglądarki i
żądań kafelków, więc jest kluczem publicznym ograniczanym do lokalnego hosta, a nie
sekretem serwerowym. `make up` bierze go z OCI (plik
`next-to-you-ui/CARTO_BASEMAPS_API_KEY` w katalogu sekretów); pierwszeństwo ma zmienna
procesu, potem OCI, na końcu `.env`. Nie commituj jego wartości.

```bash
make secrets-list
make secrets-check PROFILE=full-ai
make secrets-set SERVICE=event-ai NAME=LLM_API_KEY
make secrets-set SERVICE=event-ai NAME=NTY_MCP_OAUTH_CLIENT_SECRET
make secrets-set SERVICE=event-ai NAME=NTY_INGESTION_OAUTH_CLIENT_SECRET
make secrets-remove SERVICE=event-ai NAME=LLM_API_KEY
```

Polecenie `secrets-set` pyta o wartość bez echa. Kontenery dostają tylko katalog
właściwego serwisu pod `/run/secrets` w trybie read-only. Więcej informacji:
[docs/secrets.md](docs/secrets.md).

`make secrets-init` automatycznie tworzy losowy lokalny `APP_AUTH_TOKEN_SECRET`,
żeby rejestracja i logowanie działały bez ręcznego kopiowania klucza. Klucz
`LLM_API_KEY` i Google OAuth dostarcza `make up` z OCI; `make secrets-set` służy
trybowi `CONFIG_SOURCE=local` i nazwom spoza OCI.

### OAuth S2S na LOCAL

Tokeny service-to-service (`next-to-you` → `event-ai`, `event-ai` → MCP
`next-to-you` i ingest `event-ai` → `next-to-you`) wydaje kontener `oauth-local`
(ADR 0025). Działa tylko w sieci
Compose, bez portu na hoście, z własnym kluczem i `iss`, więc jego tokeny nie
przechodzą w DEV/PROD. `make secrets-init` tworzy klucz podpisu, generuje
brakujące poświadczenia klientów i buduje rejestr `oauth-local/clients.json` ze
skrótami SHA-256 sekretów. Istniejących wartości nie nadpisuje: można ustawić te
same `client_id` i sekret co w DEV.

```bash
make secrets-init
make up
make smoke-oauth
```

`make smoke-oauth` pobiera token klientów, wywołuje `event-ai`, MCP
`next-to-you` i ingest (`POST /api/v1/events/ingest` ze scope `events:ingest`, syntetyczne
wydarzenie `oauth-local-smoke`, zapisywane przez upsert, więc bez duplikatów) oraz sprawdza
odrzucenie tokenu z obcym podpisem i brak tokenu. Smoke zostawia na stacku jedno wydarzenie
`source=oauth-local-smoke` w kolejce `NEEDS_REVIEW` (kolejne przebiegi je aktualizują). Po
aktualizacji repo uruchom raz `make secrets-init`: bez pliku klienta ingestu `make up` zatrzymuje
się w każdym trybie AI na `MISSING event-ai/NTY_INGESTION_OAUTH_CLIENT_*`. Dla R15
(`SearchProjectionCommand`, ADR 0008) pobiera token klienta `next-to-you` ze scope
`event-data.search-project` i sprawdza, że endpoint `event-ai` przyjmuje go (komenda
z celowo błędnym digestem kończy się `422`), a token R2 bez tego scope dostaje `403`. Dla R17 (generowanie zdjęcia wydarzenia, scope `event-image.generate`, osobny klient `next-to-you`)
sprawdza tylko autoryzację trasy `event-ai` (brak tokenu `401`, token R2 bez scope `403`, token LOCAL z pustym ciałem `400`);
nie woła dostawcy obrazów. Wypisuje tylko
PASS/FAIL i kody HTTP. Po `make secrets-set` lub `make secrets-remove` klienta
OAuth uruchom `make secrets-init` i zrestartuj `next-to-you` albo `event-ai`. Brak klucza lub
rejestru pokazuje healthcheck `oauth-local` (nazwy pozycji, bez wartości), a
odrzucony sekret — log `oauth-local` z nazwą pliku klienta. Nakładka
`compose.oci.yaml` usuwa te ustawienia; w trybie OCI parametry OAuth LOCAL
muszą być w bundle LOCAL.

Akcje UI Evi (przyciski do formularza wydarzenia, filtrów i sekcji aplikacji; flaga `NTY_AI_UI_ACTIONS_ENABLED` w `next-to-you`) są lokalnie domyślnie
włączone; `false` jest przełącznikiem wycofania. Bramkę projektów dokumentów prawnych w pomocy Evi (`EVI_LEGAL_DRAFTS_VISIBLE` w `event-ai`) steruje ta
sama zmienna `LEGAL_DRAFTS_VISIBLE` co bramką UI (domyślnie `true`), więc Evi i strona dokumentów nie rozjeżdżają się. Nakładka OCI
(`compose.oci.yaml`) zastępuje te środowiska i nie dziedziczy wartości z compose, ale obie flagi są też domyślnie włączone w samych aplikacjach
(`next-to-you`, `event-ai`), więc na OCI/DEV są włączone, dopóki zmienna ich nie wyłączy.

Streszczanie historii czatu (R19, scope `ai-chat.summarize`) i dzienny przegląd Evi (R20, scope `evi.daily-digest`, flaga `NTY_EVI_DAILY_ENABLED`, lokalnie domyślnie `true`; na DEV i wyżej decyzja środowiskowa) mają wspólnego klienta `next-to-you`
(`NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_ID` i `_SECRET`), więc po aktualizacji repo uruchom raz `make secrets-init`.
Streszczanie jest zawsze włączone w aplikacji; progi ustaw zmienną procesu albo wpisem w `.env`
(`NTY_AI_CHAT_HISTORY_SUMMARY_THRESHOLD_MESSAGES` i `..._BATCH_MESSAGES`, do smoke np. 6 i 4). Szczegóły: [docs/secrets.md](docs/secrets.md).

### Profil deterministyczny AI (LOCAL)

Bez klucza do dostawcy LLM stack może uruchomić `event-ai` z providerem
`scripted`, który odpowiada wyłącznie z pliku skryptu. Włącz go jednym
przełącznikiem, wspólnym dla `make`, `bin/compose` i `bin/secrets`:

```bash
make secrets-check PROFILE=full-ai EVENT_MAP_AI_MODE=deterministic LLM_SCRIPT_FILE=<plik>.json
make up EVENT_MAP_AI_MODE=deterministic LLM_SCRIPT_FILE=<plik>.json
```

Zamiast zmiennej możesz wpisać `EVENT_MAP_AI_MODE=deterministic` do `.env`
stacku (niepusta zmienna procesu ma pierwszeństwo przed `.env`; aby wrócić do Claude, usuń tę linię z `.env`). Plik skryptu leży w `LLM_SCRIPTS_DIR` (domyślnie `fixtures/llm-scripts/`),
a jego nazwę podaje `LLM_SCRIPT_FILE`. Tryb nie łączy się z `compose.oci.yaml`;
wrapper odrzuca taką kombinację. Wynik w tym trybie nie dowodzi jakości modelu ani
integracji z Claude.
Ta sama nakładka ustawia `IMAGE_PROVIDER=scripted` w `event-ai` (stały obraz fixture, bez klucza i bez dostawcy;
tylko przy `EVENT_AI_ENVIRONMENT=local`; plik `fixtures/images/botanical-garden.jpg` jest montowany tylko do odczytu pod
`/run/image-fixtures/` i wskazany przez `IMAGE_SCRIPTED_FIXTURE_PATH`) i włącza `NTY_EVENT_IMAGE_GENERATION_ENABLED=true` w `next-to-you`;
bez przełącznika flaga jest `false`. Szczegóły: [docs/secrets.md](docs/secrets.md).

### Tryb bez AI (LOCAL)

Do smoke zmian, które nie dotykają AI ani wyszukiwania, stack startuje bez `event-ai`
i Qdrant, więc bez klucza LLM, bez pobierania modelu embeddingów i bez ruchu do
dostawcy LLM. Ten sam przełącznik co w profilu deterministycznym:

```bash
make up EVENT_MAP_AI_MODE=off PROJECT=<projekt>
make test-accounts PROJECT=<projekt>
```

- `bin/compose` dokłada `compose.no-ai.yaml`: `event-ai` i Qdrant dostają profil
  `ai-off`, którego nic nie włącza, a `next-to-you` ma `AI_SEARCH_ENABLED=false`
  (wyszukiwanie AI odpowiada HTTP 503 `disabled`) i nie czeka na `event-ai`.
- `make up` pomija seed syntetycznych wydarzeń z komunikatem (wymaga `event-ai` i
  Qdrant); `make seed-synthetic` kończy się wtedy `EVENT_AI_CONTAINER_UNAVAILABLE`.
  Miasta i role seeduje `reference-seed` jak zawsze.
- `make secrets-check PROFILE=full-ai` wypisuje `SKIP ai-provider`; sekrety OAuth
  S2S zostają wymagane.
- Tryb nie łączy się z `compose.oci.yaml`. Testy E2E bez AI uruchamia na nim
  `make test-e2e E2E_AI_MODE=off` (sekcja „Tryb AI w `make test-e2e`”).
- Wynik nie dowodzi niczego o AI ani o wyszukiwaniu wektorowym.

W profilu deterministycznym `make up` sprawdza przed startem, że `LLM_SCRIPT_FILE`
jest nazwą istniejącego pliku w `LLM_SCRIPTS_DIR`; inaczej kończy się `BLOCKED` z
dwoma wyjściami (wskazać skrypt albo `EVENT_MAP_AI_MODE=off`) i nie uruchamia usług.

Lista wszystkich nazw, profili i przeznaczenia jest wersjonowana w
[`config/secrets-manifest.tsv`](config/secrets-manifest.tsv). Nie commitujemy
pustych plików sekretów, ponieważ mogłyby nadpisywać bezpieczne wartości domyślne
pustym stringiem.

Jawne wartości w `config/next-to-you/local-defaults` nie są sekretami. Pozwalają
uruchomić aplikację bez konfigurowania opcjonalnego Google OAuth i włączają pulę
kandydatów AI Event Search w Redis (`AI_SEARCH_CANDIDATE_POOL_HMAC_KEY`) bez
osobnego klucza. Pliki z lokalnego
katalogu sekretów mają nad nimi pierwszeństwo, więc ustawione dane Google są
wczytywane automatycznie bez zmiany Compose ani plików śledzonych przez Git.

### Embeddingi (Voyage) i wspólny cache modelu

`event-ai` liczy embeddingi wyłącznie modelem Voyage `voyage-4-lite` (1024 wymiary, API zewnętrzne;
`EMBEDDINGS_PROVIDER=voyage` w `compose.yaml`). Wymaga sekretu `event-ai/VOYAGE_API_KEY`
(`make secrets-set SERVICE=event-ai NAME=VOYAGE_API_KEY`; profil `full-ai` w manifeście sekretów,
wartość nigdy nie trafia do `.env` ani logów). Bez klucza `event-ai` nie startuje; jedyny wyjątek to stos
deterministyczny z `EVENT_MAP_EMBEDDINGS_CACHE_MODE=cache-only` (wektory z `fixtures/embeddings-cache/`, szczegóły w
[`docs/synthetic-events.md`](docs/synthetic-events.md#cache-wektorów-embeddingów); `make test-e2e` ustawia ten tryb sam,
chyba że operator ustawił go w procesie albo w `.env`, i zatrzymuje się, gdy cache nie ma wpisów). Testy z dynamicznymi
frazami zapytań (`search-limit.spec.ts`, suita `local`) nie działają w `cache-only`: uruchamiaj je z `EVENT_MAP_EMBEDDINGS_CACHE_MODE=off`
i kluczem Voyage. Wysyłaj do Voyage
wyłącznie dane syntetyczne (LOCAL i DEV, warunki D-47..D-52). Worker seeda (`bin/seed-synthetic-events`)
i indeksu fixture (`bin/index-fixture`) budują embeddingi tym samym adapterem (ścieżka dokumentowa
z limitami partii i ponowieniami), więc seed wykonuje wywołania do API Voyage. Kolekcja o innym
wymiarze (np. dawna 384) jest odrzucana przy starcie; dla takiego projektu użyj nowej kolekcji
(`QDRANT_COLLECTION_EVENTS`) albo `make reset CONFIRM=yes`.

**Wzbogacenie indeksu i próg źródła kandydatów AI.** Przy `LLM_PROVIDER=anthropic` seed (`bin/seed-synthetic-events`)
indeksuje wydarzenia jak produkcja: `EventService` z wzbogaceniem (jedno wywołanie Haiku na wydarzenie: destylat i
frazy wyszukiwania) i planem punktów `planned_point_ids(..., enriched=True)`; wynik workera ma pole `enrichment`
(liczba wywołań, tokeny, wyniki). `INDEX_ENRICHMENT_ENABLED=false` (zmienna procesu albo `.env`) wyłącza wzbogacenie,
tylko do pomiaru A/B; przy trybie `scripted` jest ono wyłączone zawsze. `AI_SEARCH_CANDIDATE_MIN_SIMILARITY`
(domyślnie `0.50`, skalibrowany na Voyage; `0` wyłącza próg) trafia do `event-ai` i ustawia próg podobieństwa
źródła kandydatów AI, a `AI_SEARCH_TEXT_CHANNEL_TIMEOUT_SECONDS` (domyślnie `2`) budżet kanału tekstowego.

**Wypełnienie indeksu: worker albo projekcja EM-414.** `event-ai` pokazuje tylko punkty z `visibility == ACTIVE`
(filtr jest stały), więc indeks musi je mieć. Dwa warianty seeda (`--index` albo `SEED_INDEX`):

- `worker` (domyślny): worker w kontenerze `event-ai` zapisuje punkty z `visibility=ACTIVE` i wzbogaceniem
  (plan `enriched=True`). `EventService` w `event-ai` oznacza własne punkty jako `INACTIVE`, więc worker
  wymusza `ACTIVE` dla punktów seeda (kontrakt `event-ai` bez zmian). Szybki i niezawodny; nie przechodzi przez producenta NTY, więc punkty nie mają
  `projection_revision` i `fields_digest`, a pierwszy przebieg rekonsyliacji uzna je za nieaktualne.
- `projection`: seed zapisuje tylko bazę, a indeks wypełnia prawdziwa ścieżka EM-414: rekonsyliacja `next-to-you`
  wydaje `UPSERT` dla brakujących wydarzeń (embedding Voyage i wzbogacenie Haiku w `event-ai`). Ustaw w `.env`
  `NTY_SEARCH_PROJECTION_RECONCILIATION_DRY_RUN=false` i `NTY_SEARCH_PROJECTION_RECONCILIATION_CRON=0 * * * * *`
  (co minutę), uruchom `SEED_INDEX=projection make up`, czytaj log `Search projection reconciliation finished` i
  powtarzaj do zera `missing`, `stale`, `visibilityMismatch`, `orphan` (bramka z runbooka synchronizacji projekcji).
  Wzbogacone `UPSERT` trwa kilkanaście sekund, więc compose podnosi `NTY_SEARCH_PROJECTION_RESPONSE_TIMEOUT_MILLIS` do
  60000 i zmniejsza `NTY_SEARCH_PROJECTION_BATCH_SIZE` do 10 (domyślne 5 s i 20 dawały timeouty i powtórzenia).
  Rekonsyliacja na LOCAL potrzebuje scope `event-data.search-projection-read`, który `oauth-local` nadaje
  klientowi `next-to-you` (po aktualizacji repo uruchom `make secrets-init`). Po bramce przywróć domyślny harmonogram.

**Cache wag Hugging Face nie jest już potrzebny.** `event-ai` nie pobiera żadnego modelu lokalnie,
ale mount `/root/.cache/huggingface` i wolumen `event-map-model-cache` zostają bez zmian do osobnej
decyzji o ich usunięciu (nie usuwaj ich przy okazji tej zmiany). Wolumen służył dawnemu lokalnemu
modelowi (ok. 480 MB), jest wspólny dla wszystkich projektów Compose na tym silniku (`external` w
`compose.yaml`) i poniższe zasady jego tworzenia i usuwania nadal obowiązują. Pierwszy start `event-ai`
nie pobiera już wag, więc healthcheck nie potrzebuje długiego rozruchu.

- `bin/compose` tworzy wolumen przed `up`, `run`, `create`, `start` i `restart` (skrypt
  `bin/model-cache-ensure`, uruchamiany przez nadzorcę blokady po wejściu z kolejki, więc
  czekający start nie dotyka silnika); `make up` i `bin/test-ui` korzystają z tego wrappera. Polecenia `config`, `ps`, `logs` i `down` go
  nie dotykają. W trybie `EVENT_MAP_AI_MODE=off` wolumen powstaje pusty i nic go nie montuje.
- `make down` oraz `make reset CONFIRM=yes` nie usuwają wspólnego cache ani nie wpływają
  na inne projekty. Pozostałe wolumeny (Postgres, Qdrant, Redis, logi) zostają per projekt.
- Równoległe pierwsze starty na pustym cache są bezpieczne: blokady plików Hugging Face Hub
  w wolumenie serializują pobranie, a drugi proces korzysta z wag pierwszego (sprawdzone na
  Dockerze; bramka stacku i tak ogranicza liczbę jednocześnie startujących projektów).
- Stan: `make model-cache-status`. Usunięcie to osobne, jawne polecenie
  `make model-cache-remove CONFIRM=yes`; silnik odmówi, gdy jakikolwiek kontener
  (także zatrzymany) nadal używa wolumenu. Po usunięciu następny start `event-ai`
  pobierze model ponownie.
- Nazwę zmienia `EVENT_AI_MODEL_CACHE_VOLUME` (zmienna procesu albo `.env`), np. do
  odseparowania próby od wspólnego cache. Zmienną czytają wrapper, Compose i `make` (`bin/model-cache-name`); wartość z pliku podanego
  przez `--env-file` nie jest brana pod uwagę, więc ustaw ją w `.env` albo w procesie.
- Dawne wolumeny `<projekt>_event-ai-model-cache` nie są migrowane ani używane. Po sprawdzeniu,
  że projekt jest zbędny, usuń je ręcznie (`docker volume rm <projekt>_event-ai-model-cache`,
  za zgodą właściciela projektu), aby odzyskać dysk.
- Podmana ta zmiana nie była sprawdzana.

### Limit wyszukiwania tekstowego (LOCAL)

`next-to-you` ogranicza `GET /ui/v1/events/search` do określonej liczby żądań na adres klienta w oknie
stałym (per instancja backendu); po przekroczeniu odpowiada `429`. Usługa `next-to-you` dostaje
ustawienia z procesu (lub `.env`), a bez nich wartości aplikacji:

| Zmienna | Domyślnie | Znaczenie |
| --- | --- | --- |
| `NTY_EVENTS_SEARCH_REQUESTS_PER_WINDOW` | `60` | żądań na adres klienta w oknie |
| `NTY_EVENTS_SEARCH_RATE_WINDOW_SECONDS` | `60` | długość okna w sekundach |
| `NTY_EVENTS_SEARCH_RATE_MAX_TRACKED_CLIENTS` | `10000` | górna granica śledzonych adresów (najdawniej użyty jest zwalniany) |

```bash
make up                                                  # 60 żądań na 60 s, jak w aplikacji
make up NTY_EVENTS_SEARCH_REQUESTS_PER_WINDOW=600        # wyższy limit dla serii testów z jednego adresu
bin/compose config | grep NTY_EVENTS_SEARCH              # wartości, z którymi wstanie backend
```

Domyślne wartości są równe `application.yml` aplikacji; gdy zmieni się tam domyślna, zmień ją także w
`compose.yaml`. Compose podstawia wartość domyślną tylko dla zmiennej niezdefiniowanej lub pustej, więc
`0` albo tekst trafia do aplikacji, a ta odrzuca start (niedodatnia liczba kończy start błędem z nazwą
właściwości, tekst błędem wiązania liczby); kontener `next-to-you` nie staje się zdrowy, zamiast po cichu
przyjąć inną wartość. Wartość nie jest tajna, ale nie dodawaj jej do `.env.example`.

Profil E2E: `make test-e2e` przy `STACK_MODE=start` (domyślnym) startuje stack z
`NTY_EVENTS_SEARCH_REQUESTS_PER_WINDOW=600`, jeśli zmienna procesu (lub `make`) nie ma własnej niepustej wartości. Wartość z `.env`
liczy się tylko wtedy, gdy zmienna procesu jest pusta: proces ma pierwszeństwo przed `.env`, więc profil ją nadpisze, a własny limit
dla `make test-e2e` ustaw w poleceniu (`make test-e2e NTY_EVENTS_SEARCH_REQUESTS_PER_WINDOW=120`). Profil obejmuje tylko przebiegi
`make test-e2e`; stack dla pozostałych plików testów startuje się ręcznie z tą
zmienną w `make up`. `STACK_MODE=existing` nie zmienia działającego stacku: ustaw zmienną wcześniej w `make up`. Uzasadnienie wartości
i przypadek sprawdzający reakcję UI na `429` (osobny stack z obniżonym limitem): README repo
[event-map-e2e](https://github.com/Adinas92/event-map-e2e) (plik `search-limit.spec.ts` w suicie `special`).

## Stack jak DEV

`EVENT_MAP_DEV_LIKE=1` (zmienna procesu, argument `make` albo linia w `.env` stacku) uruchamia lokalny stack skonfigurowany jak
przyszłe DEV: flagi funkcji włączone i bramka beta. Jest to cel suit E2E `dev` i `local`; testy nie zmieniają między sobą konfiguracji.
`bin/compose` dokłada `compose.dev-like.yaml` po `compose.yaml`, a nakładkę trybu AI (`compose.deterministic-ai.yaml`) zostawia
ostatnią. Backend dostaje etykietę `com.event-map.dev-like: "true"`: runner `event-map-e2e` na celu głównym sprawdza ją w preflight
i bez niej daje `BLOCKED` (stack uruchomiony przed dodaniem etykiety trzeba odtworzyć przez `make up`). Dozwolone wartości: `1`, `0` albo pusta. Tryb nie łączy się z `EVENT_MAP_AI_MODE=off` ani z `compose.oci.yaml`.

```bash
# Skryptowany LLM i obraz, embeddingi z cache; checkout event-map-e2e obok tego repo albo E2E_REPO_PATH.
make up CONFIG_SOURCE=local EVENT_MAP_DEV_LIKE=1 EVENT_MAP_AI_MODE=deterministic \
  EVENT_MAP_EMBEDDINGS_CACHE_MODE=cache-only LLM_SCRIPTS_DIR=../event-map-e2e/config/llm-scripts LLM_SCRIPT_FILE=<plik>.json
make test-accounts PROJECT=<projekt> EVENT_MAP_DEV_LIKE=1
```

Suity `dev` i `local` oczekują stałych portów. Wpisz je w `.env` stacku razem z własną nazwą projektu:

```dotenv
COMPOSE_PROJECT_NAME=<projekt>
NEXT_TO_YOU_UI_PORT=4576
NEXT_TO_YOU_PORT=8576
MAILHOG_UI_PORT=8578
```

Pozostałe porty muszą być wolne; porty celu opisuje `config/targets.json` w `event-map-e2e`.

Bez `EVENT_MAP_AI_MODE=deterministic` stack używa prawdziwego LLM, a limit gościa (1000 tur) i dzienny przegląd Evi, który rusza od
razu, dają wtedy koszt. Wrapper wypisuje `WARN` i dokłada `compose.dev-like-live.yaml`: zdjęcie wydarzenia nadal jest stałym plikiem
(prawdziwy dostawca obrazów wymaga DPA i zgody prawnika), a rozmowa jest streszczana już po 6 wiadomościach, żeby test historii zużywał
mniej płatnych tur. Seed nie wzbogaca opisów (`INDEX_ENRICHMENT_ENABLED=false`), bo to jedno płatne wywołanie modelu na wydarzenie;
`INDEX_ENRICHMENT_ENABLED=true` włącza je jawnie.

W tym trybie wszystkie flagi są włączone na stałe: `NTY_AI_UI_ACTIONS_ENABLED=false` ze środowiska jest tu pomijane.

Trwałe ustawienia (zwłaszcza `EVENT_MAP_DEV_LIKE=1`) wpisz w `.env` stacku: kolejne `bin/compose`, `make down` i `make logs`
widzą wtedy ten sam skład. Ponowne `make up` z tym samym `.env` nie odtwarza backendu, bo hash bramki jest zapisany.

Wymagania:

- `htpasswd` (hash BCrypt hasła beta): macOS ma go w systemie, na Linuksie pakiet `apache2-utils` albo `httpd-tools`.
- Plik `config/nominatim-stub/nginx.conf` z `event-map-e2e` (`E2E_REPO_PATH`, domyślnie `../event-map-e2e`; sam plik można wskazać
  przez `EVENT_MAP_NOMINATIM_STUB_CONF`). Po zmianie pliku odtwórz `nominatim-stub`.
- Zdjęcia w OCI: pliki `NTY_IMAGE_STORAGE_OCI_NAMESPACE`, `_BUCKET` i `oci_config` w `next-to-you/` katalogu sekretów
  (`make config-sync` pobiera je z OCI). Wartość z `.env` ma pierwszeństwo, a pusta linia w `.env` przesłania plik, więc jej
  nie zostawiaj. Brak kończy polecenie `BLOCKED` przed startem. Jawne `NTY_IMAGE_STORAGE_OCI_ENABLED=false` (także linia z
  `.env.example`) zapisuje zdjęcia lokalnie i wypisuje `WARN`: taki stack nie sprawdza zapisu w OCI.

### Dostęp beta

Przed `up`, `create`, `start`, `restart` i `run` wrapper wywołuje `bin/beta-access`. Hasło i sekret cookie są wyliczane z tego
samego klucza lokalnego co [konta testowe](#konta-testowe-user-i-admin); hash BCrypt powstaje raz i zostaje w pliku. Pliki (katalogi
`0700`, pliki `0600`, poza repo):

| Plik w `<katalog kont testowych>/<projekt>/` | Zawartość |
| --- | --- |
| `beta-access.json` | `{"schemaVersion": 1, "project": "<projekt>", "password": "...", "passwordHash": "..."}`; stąd hasło czyta runner E2E |
| `beta-configtree/beta.access.password-hash`, `beta-configtree/beta.access.cookie-secret` | pliki montowane w `next-to-you` tylko do odczytu |

Hasło, hash i sekret nie trafiają na wydruk, do zmiennych Compose, `.env` ani repozytorium. `make test-accounts` sam przechodzi
bramkę (`POST /ui/beta/access`); zapisany stan sesji zawiera ciasteczko `nty_beta_access`, nie hasło.

### Flagi i parametry

| Flaga | Wartość | Powód |
| --- | --- | --- |
| `NTY_AI_CALENDAR_ENABLED` | `true` | flaga funkcji (kalendarz w czacie) |
| `NTY_AI_UI_ACTIONS_ENABLED` | `true` | flaga funkcji (akcje Evi w UI) |
| `NTY_AI_CHAT_HISTORY_ENABLED` | `true` | flaga funkcji (historia czatu) |
| `NTY_EVI_DAILY_ENABLED` | `true` | flaga funkcji (codzienny przegląd) |
| `NTY_EVENT_IMAGE_GENERATION_ENABLED` | `true` | zdjęcie zawsze od dostawcy `scripted`, także z prawdziwym LLM; prawdziwy dostawca wymaga DPA i zgody prawnika |
| `NTY_IMAGE_STORAGE_OCI_ENABLED` | `true` (domyślna nakładki) | zdjęcia jak na DEV; `.env` może to jawnie wyłączyć |
| `NTY_EVENT_DATA_AUTHORIZATION_ENABLED` | `true` | zmienia tylko `/api/internal/event-data/ingest-authorizations`; bez polityk odpowiada `BLOCKED` (fail-closed), a stack i seed go nie wołają |
| `BETA_ACCESS_ENABLED`, `BETA_FEEDBACK_ENABLED` | `true` | bramka beta i zgłoszenia z bety |
| `AI_SEARCH_QDRANT_PRICE_RANGE_PREFILTER_ENABLED` | `true` | punkty z obecnego kodu mają `price_min` i `price_max`; stary indeks najpierw wymaga seeda albo rekonsyliacji |
| `AI_SEARCH_ENABLED`, `AI_SEARCH_REDIS_ENABLED`, `AI_SEARCH_RETRY_ENABLED`, `AI_SEARCH_NTY_RELEVANCE_RANKING_ENABLED`, `AI_SEARCH_BROADEN_ENABLED`, `NTY_AI_CREDITS_ENABLED`, `NTY_MODERATION_REPORTS_ENABLED`, `NTY_RETENTION_ENABLED`, `LEGAL_DRAFTS_VISIBLE` | `true` | już domyślne; nakładka ich nie zmienia |
| `EVI_LEGAL_DRAFTS_VISIBLE` | jak `LEGAL_DRAFTS_VISIBLE` (`true`) | Evi podaje linki do tych samych projektów dokumentów, które pokazuje UI |
| `INDEX_ENRICHMENT_ENABLED` | domyślna | przy `LLM_PROVIDER=scripted` wzbogacenie i tak nie działa |
| `nty.messaging.sqs.enabled`, `nty.security.dev-mode.enabled` | `false` (na stałe w aplikacji) | SQS wymaga kolejki AWS; tryb deweloperski omija zabezpieczenia |
| `NTY_SEARCH_PROJECTION_RECONCILIATION_DRY_RUN` | `true` (domyślna) | przełącznik naprawy indeksu, nie funkcja; zob. sekcja o wypełnieniu indeksu |

Parametry (zmienna procesu albo `.env` je nadpisuje). Liczniki na adres klienta są wyższe, bo cały zestaw testów idzie z jednego
adresu; pliki sprawdzające same limity należą do suity `special`.

| Parametr | Wartość w nakładce | Domyślna aplikacji |
| --- | --- | --- |
| `NTY_AI_CREDITS_WINDOW`, `NTY_AI_CREDITS_LIMIT` | `DAILY`, `10000` (jak DEV) | `WEEKLY`, `10000` |
| `AI_SEARCH_USAGE_DAILY_GUEST_LIMIT` | `1000` | `10` |
| `NTY_EVI_DAILY_SWEEP_CRON` | `*/20 * * * * *` | `0 */10 * * * *` |
| `NTY_EVI_DAILY_WINDOW_START`, `NTY_EVI_DAILY_WINDOW_END`, `NTY_EVI_DAILY_WINDOW_GRACE_MINUTES` | `00:00`, `00:01`, `1439` (przegląd zaraz po włączeniu, o każdej porze) | `06:00`, `08:00`, `10` |
| `NTY_EVENTS_SEARCH_REQUESTS_PER_WINDOW` | `600` | `60` |
| `NTY_MODERATION_REPORTS_PER_WINDOW` | `1000` | `5` |
| `BETA_ACCESS_ACCESSATTEMPTSPERWINDOW` | `1000` | `10` |
| `BETA_FEEDBACK_SUBMISSIONSPERWINDOW` | `1000` | `5` |

Geokodowanie (`next-to-you` i `event-ai`) idzie do lokalnej zaślepki `nominatim-stub`, która zna tylko adresy z testów; nieznany adres
daje pustą listę. Adres powrotny po potwierdzeniu e-maila to UI tego stacku (`NEXT_TO_YOU_UI_PORT`). Wynik trybu `deterministic` nie
dowodzi jakości modelu ani integracji z dostawcami.

## Codzienna praca

```bash
make up          # build i start całego stacku
make infra-up    # tylko zależności infrastrukturalne
make postgis-image  # zbuduj natywny obraz PostGIS (arm64/amd64); używany też przez Testcontainers w next-to-you
make logs        # zbiorcze logi z ograniczonym backlogiem
make logs SERVICE=event-ai
make status
make down
make seed-reference                # ponów seed miast i ról (PROJECT=<projekt>)
make grant-admin EMAIL=<adres>     # rola ADMIN dla istniejącego konta (PROJECT=<projekt>)
make test-accounts                 # konta testowe USER i ADMIN dla smoke i Playwright (PROJECT=<projekt>)
make docker-prune                  # podgląd: nieużywane obrazy projektów event-map-* i stary build cache (nic nie usuwa)
make test-e2e E2E_REPO=/sciezka/event-map-e2e  # E2E, domyślnie entry.spec.ts
make test-e2e-mocked  # zachowane regresje UI z mockami
```

`make test-e2e` korzysta z czystego checkoutu osobnego `event-map-e2e`.
Domyślnie buduje/startuje stack, czeka do 900 s na readiness i uruchamia `entry.spec.ts`
przez istniejący UI, bez drugiego Angular dev servera. Podczas cudzych runów używaj
`STACK_MODE=existing`, który nie zmienia usług. Wybierz jawnie
`CONTAINER_ENGINE=docker|podman` (domyślnie Docker); `bin/compose` respektuje ten sam wybór.

```sh
make test-e2e STACK_MODE=existing E2E_REPO=/sciezka/event-map-e2e
# Opcjonalny silnik wymagający osobnej walidacji:
make test-e2e CONTAINER_ENGINE=podman STACK_MODE=existing E2E_REPO=/sciezka/event-map-e2e
make test-runner
```

#### Wybór plików

Jednostką uruchomienia jest plik testu z `event-map-e2e`, zawsze w suicie `dev`. `FILES` to lista po
przecinku, domyślnie `entry.spec.ts`. Adapter obsługuje:

| Plik | Wymaga |
| --- | --- |
| `entry.spec.ts` | nic |
| `local-baseline.spec.ts` | `FIXTURE` |
| `discovery-flows.spec.ts`, `discovery-map.spec.ts` | `FIXTURE` z potwierdzeniem indeksu; nie działają przy `E2E_AI_MODE=off` |

```sh
make test-e2e FILES=entry.spec.ts,local-baseline.spec.ts FIXTURE=/sciezka/fixture.json
```

Inny plik, powtórzenie albo pusta lista daje `BLOCKED` `FILES_NOT_SUPPORTED` przed startem stacku;
pozostałe pliki uruchamia runner E2E. Limit czasu kontenera to suma limitów plików z
`config/test-files.json`, po 30 s na plik i 600 s zapasu (nadpisuje `TEST_TIMEOUT`). `PASS` wymaga
raportu zbiorczego i dokładnie jednego raportu na plik, z kompletem scenariuszy bez pominięć i ponowień.

#### Tryb AI w `make test-e2e`

Domyślnie `make test-e2e` nigdy nie trafia do prawdziwego LLM: `E2E_AI_MODE=deterministic`
wymusza profil deterministyczny (nakładka `compose.deterministic-ai.yaml`, provider
`scripted`). Przy `STACK_MODE=start` adapter uruchamia `compose up` z
`EVENT_MAP_AI_MODE=deterministic`, `LLM_SCRIPT_FILE=main.json` i
`LLM_SCRIPTS_DIR=` wskazującym `config/llm-scripts` w checkoucie repo E2E podanym w
`E2E_REPO` (`<workspace>/event-map-e2e`), nie w prywatnej kopii w `reports/`. Skrypt jest z repo E2E; pliki obsługiwane
przez adapter nie wykonują tur AI.

```sh
make test-e2e                    # deterministic (domyślnie)
make test-e2e E2E_AI_MODE=live   # tylko na żądanie; nic nie wymusza, zostaje konfiguracja operatora
make test-e2e E2E_AI_MODE=off PROJECT=<projekt>   # stack bez event-ai i Qdrant, tylko pliki bez AI
```

`E2E_AI_MODE=off` (z `STACK_MODE=start` i `existing`) ustawia w procesie `EVENT_MAP_AI_MODE=off`, więc
`bin/compose` dokłada `compose.no-ai.yaml`; adapter nie uruchamia ani nie czeka na `event-ai` i Qdrant
i nie czyta etykiety trybu `event-ai`. Przed startem stacku sprawdza w `config/test-files.json` checkoutu
E2E każdy plik z `FILES`: wymagane `ai: none`, a pole `needsEventAi: true` (dziś oba pliki `discovery-*`:
wyszukiwanie tekstowe potrzebuje `event-ai` i Qdrant) blokuje go. Tryb stacku adapter mierzy: po readiness
sprawdza w silniku kontenerów, że w projekcie nie ma żadnego kontenera (także zatrzymanego) usług `event-ai` ani `qdrant`
(etykiety Compose, nigdy `Config.Env`). Raport `orchestration.json` ma wtedy
`aiMode: {requested: off, observed: off, absentServices: [event-ai, qdrant], presentServices: []}`,
`stackServices` bez obu usług i `services.ai: not deployed (ai-mode off)`; komunikat końcowy dopisuje
`ai-mode off: no AI evidence`. Do kontenera runnera trafia `E2E_AI_MODE=off`, a adapter wymaga, by raport
każdego pliku miał `aiMode.requested: off` (starsze E2E bez tej obsługi daje `BLOCKED`, więc scal najpierw zmianę w
`event-map-e2e`). PASS w tym trybie nie dowodzi niczego o AI ani o wyszukiwaniu wektorowym; w runtime sprawdzono
tylko `entry.spec.ts`. Plik z AI blokuje też runner E2E (`npm run test:e2e` z `E2E_AI_MODE=off`). `PROJECT=<projekt>` (opcjonalny, bez niego `event-map-local`) wskazuje Compose project
stacku, np. izolowany stack worktree; bez `PROJECT` `make test-e2e` zawsze celuje w `event-map-local`.
Projekt wcześniej uruchomiony pełnym stackiem trzeba zatrzymać (`make down` bez trybu), bo `off` nie zatrzymuje
istniejących kontenerów `event-ai` i Qdrant, także zatrzymanych (wynik `AI_MODE_MISMATCH`).

Po `make test-e2e` w trybie domyślnym stack zostaje w trybie `deterministic` (czat AI
odpowiada ze skryptu); `make up` bez przełącznika przywraca Claude. Stack montuje skrypty z checkoutu `E2E_REPO`, więc wskazuj trwały checkout `event-map-e2e`, a nie worktree zadania, który potem zostanie usunięty.

`E2E_AI_MODE=live` w `make test-e2e` znaczy tylko: nie wymuszaj `deterministic` i
potwierdź brak etykiety. Testy z prawdziwym LLM uruchamia wyłącznie runner E2E
(`npm run test:e2e -- --suite dev --file <plik>` z `E2E_AI_MODE=live` i `E2E_AI_LIVE_MAX_TURNS`),
na zbiorczej liście testów live, nie domyślnie. Przed uruchomieniem testów (po readiness, dla obu `STACK_MODE`) adapter
odczytuje etykietę `com.event-map.ai-mode` kontenera `event-ai` (nigdy `Config.Env`);
nakładka ustawia ją na `deterministic`, brak etykiety oznacza `live`. Raport ma
`aiMode: {requested, observed}`. Kody `BLOCKED` (kontener testów się nie uruchamia):

| Kod | Znaczenie |
| --- | --- |
| `AI_MODE_INVALID` | `E2E_AI_MODE` (albo `--ai-mode`) inne niż `deterministic`, `live` i `off`. |
| `AI_MODE_UNCONFIRMED` | Żądany `deterministic`, a `event-ai` nie ma etykiety `deterministic` (albo nie da się jej odczytać). |
| `AI_MODE_MISMATCH` | Żądany `live`, a `event-ai` działa w trybie `deterministic`; albo żądany `off`, a w projekcie istnieje kontener `event-ai` lub `qdrant`. |
| `AI_OFF_SUITE_REQUIRES_AI` | Żądany `off`, a plik ma `ai` inne niż `none` (przed startem stacku). |
| `AI_OFF_SUITE_REQUIRES_EVENT_AI` | Żądany `off`, a plik ma `needsEventAi: true` (przed startem stacku). |
| `SUITE_CONFIG_UNAVAILABLE` | `config/test-files.json` checkoutu E2E nie opisuje wybranego pliku w suicie `dev`. |
| `AI_SCRIPT_MISSING` | Brak `config/llm-scripts/main.json` w checkoucie repo E2E (start deterministyczny). |

Kody adaptera (`AI_MODE_UNCONFIRMED`, `AI_MODE_MISMATCH`) różnią się od kodów runnera
E2E (`DEPENDENCY_AI_*`, a `AI_MODE_MISMATCH` ma tam inne znaczenie); zob. README
repo `<workspace>/event-map-e2e`.

Stack uruchomiony przed tą zmianą nie ma etykiety. Przy `STACK_MODE=existing` odtwórz
`event-ai` z nakładką, np. `make up EVENT_MAP_AI_MODE=deterministic LLM_SCRIPT_FILE=<plik>.json`
(recreate), albo uruchom `make test-e2e` ze `STACK_MODE=start`.

Raport i ograniczona diagnostyka pozostają prywatnie w `reports/<run>/` na hoście.
Dla jawnie wybranego Podmana wrapper używa `podman-compose`.
Inny provider Podmana można wskazać przez `PODMAN_COMPOSE_PROVIDER`.
Brak silnika, readiness lub raportu daje `BLOCKED` z niezerowym statusem; brak Podmana
to `NOT RUN` dla zgodności tego silnika. Testy kontraktu nie dowodzą zgodności runtime.
`entry.spec.ts` rozpoznający bramkę beta nie potwierdza Discovery/loginu/AI. Plik z potrzebą `fixture`
wymaga prywatnej `FIXTURE=/sciezka/fixture.json` (0600, mount read-only). Plik z potrzebą `searchIndex`
wymaga też prywatnych katalogów `index-state/datasets`
obok fixture (oba 0700, właściciel operatora, bez dowiązań). Adapter montuje katalog
aktualnych potwierdzeń RO. Publiczny `config/dependencies.json` w czystym E2E musi
deklarować `activeAttestationContract: "fixture-index-slot-v1"`; starszy kontrakt daje
`BLOCKED` przed startem stacku. E2E sprawdza aktywny slot po atomowym usunięciu
lub zastąpieniu; nie czyta poświadczeń fixture. `BASE_URL` wybiera localhost albo127.0.0.1 na porcie4200;
origin musi odpowiadać fixture. Dane przygotowuje osobno właściciel, bez resetu bazy.

`make test-e2e-mocked` zachowuje stare `npm run test:e2e:ai` z repo UI. Ten zestaw
podstawia auth/beta/eventy/NDJSON; jego sukces jest dowodem regresji z mockami.
Nowy adapter usuwa tylko własny kontener i nie zatrzymuje stacku ani wolumenów.
Wersje usług bez manifestu deploymentu pozostają `unknown`.

Pełna konfiguracja, rootless/UID, DNS/proxy/secure context, kody, wspólny
`E2E_LOCK_DIR`, retencja i ograniczenia:
[runbook runnera UI](https://github.com/Adinas92/event-map-docs/blob/main/docs/runbook/ui-suite-runner.md).

Osobny setup własnej projekcji wyszukiwania udostępnia `bin/index-fixture index|cleanup`.
Przyjmuje wyłącznie prywatny eksport dwóch UUID z UI, blokuje namespace/ID i zapisuje
dokładny plan punktów/chunków. Nie wykonuje się automatycznie z testami; potwierdzenie
indeksacji nie zastępuje weryfikacji przez UI. Kontrakt, ograniczenia i cleanup opisuje
[procedura własnego indeksu fixture](docs/fixture-index.md).

Stały syntetyczny zestaw 553 wydarzeń (53 scenariuszy i 500 wygenerowanych na 30 dni)
i 13 fikcyjnych ofert reklamowych do ręcznych testów i e2e ładuje `make seed-synthetic` (albo `./bin/seed-synthetic-events --project <projekt>`).
Treść jest wersjonowana, a daty przesuwają się w przyszłość przy każdym uruchomieniu.
Seed jest idempotentny w bazie i w Qdrant i zapisuje katalog
`.synthetic-seed/catalog.json` dla e2e. Szczegóły i mapa scenariuszy:
[syntetyczny zestaw wydarzeń](docs/synthetic-events.md).

Miasta zestawu i role `ROLE_USER`/`ROLE_ADMIN` wstawia przy każdym starcie stacku,
także izolowanego i bez `event-ai`, serwis `reference-seed`. Rolę ADMIN dla konta
założonego przez UI nadaje `make grant-admin`. Szczegóły:
[dane referencyjne stacku](docs/reference-seed.md).

### Konta testowe USER i ADMIN

`make test-accounts [PROJECT=<projekt>]` przygotowuje na działającym stacku dwa
konta do smoke i testów Playwright: zwykłe (`event-map.user@example.com`)
i administratora (`event-map.admin@example.com`). Adresy i hasła są wspólne dla wszystkich
projektów (zob. niżej). Polecenie zakłada konta przez
`POST /ui/auth/signup`, potwierdza adresy linkiem z MailHog tego projektu, nadaje
rolę ADMIN tą samą funkcją co `make grant-admin`, loguje oba konta przez port UI
i sprawdza dostęp do moderacji (ADMIN 200, USER 403).

Hasło konta jest wyliczane (HMAC-SHA256 z rolą) z jednego klucza lokalnego, a nie
losowane per projekt. Klucz to plik `.key` (`0600`, tworzony przy pierwszym użyciu)
w katalogu głównym kont albo wartość zmiennej `EVENT_MAP_TEST_ACCOUNTS_KEY` (ma
pierwszeństwo, np. gdy klucz pochodzi z zewnętrznego magazynu sekretów). Dzięki temu
smoke, e2e i taski w dowolnym stacku używają tego samego adresu i hasła, a po
usunięciu katalogu plik konta jest odtwarzany z klucza. Utrata klucza oznacza nowe
hasła: konta istniejące w bazie ze starym hasłem kończą się `LOGIN_FAILED` (usuń je albo
wolumeny projektu); tak działa też rotacja klucza (usuń `.key` albo zmień zmienną, potem
wolumeny projektów). Klucz musi mieć co najmniej 32 znaki (krótszy to `KEY_INVALID`). Wspólne
hasło wymaga tego samego katalogu głównego kont albo tej samej zmiennej klucza. Klucz i konta
służą wyłącznie lokalnym stackom: nie ustawiaj go dla DEV ani środowisk wspólnych, nie wpisuj do
`.env`, logów ani dowodów. Porty stacku są domyślnie dostępne w sieci lokalnej, więc hasło ADMIN
jest wspólne dla stacków tej maszyny.

Hasła i stan sesji trafiają wyłącznie do prywatnego katalogu
`${EVENT_MAP_TEST_ACCOUNTS_DIR:-${XDG_CONFIG_HOME:-~/.config}/event-map/test-accounts}/<projekt>/`
(katalog `0700`, pliki `0600`), nigdy do repo:

| Plik | Zawartość |
| --- | --- |
| `user.json`, `admin.json` | adres, hasło i rola konta |
| `user.storage-state.json`, `admin.storage-state.json` | stan sesji Playwright (`PLAYWRIGHT_STORAGE_STATE`) dla hostów `localhost` i `127.0.0.1` |

Wydruk zawiera tylko rolę, adres, ścieżki plików, stan (`created` albo `existing`)
i kod dostępu do moderacji. Ponowne uruchomienie używa istniejących kont bez
zmiany hasła i roli. Po `make reset CONFIRM=yes` albo usunięciu wolumenów
projektu polecenie zakłada konta od nowa z tym samym hasłem. Brakujący plik konta
jest odtwarzany z klucza; plik z hasłem losowanym per projekt (starszy schemat) jest
zastępowany. Brak MailHog, brak roli `ROLE_ADMIN` w bazie, uszkodzony klucz
(`KEY_INVALID`) i nieznany projekt kończą się kodem `2` i JSON
`{"status": "BLOCKED", "reason": ..., "message": ...}` przed zmianą w bazie.
Katalog projektu można usunąć w każdej chwili: nic w nim nie jest jedynym źródłem hasła.

Na stacku z bramką beta ([stack jak DEV](#stack-jak-dev)) polecenie najpierw przechodzi ją hasłem z `beta-access.json`; brak pliku
albo odrzucone hasło to `BLOCKED` (`BETA_CREDENTIALS_MISSING`, `BETA_ACCESS_FAILED`).

Usunięcie wolumenów jest chronione jawnym potwierdzeniem:

```bash
make reset CONFIRM=yes
```

Reset usuwa wolumeny projektu, ale zostawia [wspólny cache modelu](#wspólny-cache-modelu-embeddingów).

## Sprzątanie obrazów i build cache

`make docker-prune` pokazuje, co usunąłby, i niczego nie kasuje bez `CONFIRM=yes`.
Usuwa wyłącznie wypisane zasoby, a obrazów nigdy nie usuwa z `--force`.

```bash
make docker-prune                                   # podgląd: obrazy event-map-* starsze niż 24 h i cache
make docker-prune CONFIRM=yes                       # usuń to, co pokazał podgląd
make docker-prune MIN_AGE_HOURS=72                  # inny próg wieku, całkowite godziny od 1 do 8760
make docker-prune PROJECT=event-map-<nazwa>         # podgląd obrazów jednego projektu, bez progu wieku (finalize zadania)
make docker-prune PROJECT=event-map-<nazwa> CONFIRM=yes
make docker-prune CACHE_ONLY=yes CONFIRM=yes        # tylko nieużywany build cache
```

Obraz jest usuwany tylko wtedy, gdy zbudował go Compose (etykiety projektu i usługi),
każdy jego tag to dokładnie `<projekt>-<usługa>` w projekcie `event-map-*`, nie ma
żadnego innego tagu i nie używa go żaden kontener, także zatrzymany. Obraz z innym tagiem,
np. współdzielonym `localhost/event-map/postgis:*` albo `localhost/event-map/oauth-local:*`,
jest pomijany w całości; obrazy bazowe (`node`, `nginx`, `playwright`) nie są rozważane.
Wiek obrazu liczy się od późniejszego z czasu utworzenia i ostatniego otagowania.
Podgląd build cache jest szacunkiem (Docker nie ma trybu podglądu dla `builder prune`);
usuwany jest tylko cache nieużywany od co najmniej progu. Wolumeny obsługuje wyłącznie
`make reset CONFIRM=yes`. Polecenie nie bierze blokady stacku, bo nie uruchamia Compose. Tuż przed usunięciem
sprawdza, że tagi nadal wskazują obraz z podglądu (przebudowa w trakcie przenosi tag i taki obraz
jest pomijany), pojedynczy tag usuwa po ID obrazu, a obraz, który zacznie być używany, Docker
odmówi usunąć. `PROJECT` ze środowiska powłoki jest ignorowany; tryb projektu włącza tylko jawne
`PROJECT=<projekt>` w poleceniu. Podgląd cache liczy od ostatniego użycia (przy braku od utworzenia),
a `builder prune` działa na bieżącym builderze buildx. Obsługiwany jest tylko
`CONTAINER_ENGINE=docker`. Kody wyjścia: `0` podgląd lub komplet usunięć, `1` część usunięć
się nie powiodła, `2` błędne wywołanie albo brak dostępu do silnika (nic nie usunięto).

## Telemetria zużycia Claude Code

Opcjonalny kolektor OpenTelemetry zapisuje lokalnie tokeny i koszt sesji Claude Code per model i sub-sesja, bez promptów i identyfikatorów konta. Działa jako osobny projekt Compose:

```bash
make telemetry-up
make telemetry-status
make telemetry-down
```

Konfigurację klienta, listę zapisywanych atrybutów i retencję opisuje [docs/claude-telemetry.md](docs/claude-telemetry.md).

## Repozytoria źródłowe

- https://github.com/Adinas92/event-map-docs
- https://github.com/Adinas92/event-ai
- https://gitlab.com/event-map-group/next-to-you
- https://gitlab.com/adriansieradzan/next-to-you-ui

## Wyłączność stacku podczas testu

`bin/test-ui`, `make up` (`bin/local-up`) i operacje `bin/compose` dzielą lokalną blokadę procesu użytkownika między checkoutami. Operacje, które budują albo uruchamiają kontenery, czekają na nią w jednej kolejce FIFO i przechodzą bramkę zasobów (niżej). Zatrzymanie i odczyt stanu stoją poza kolejką. Zajęta blokada daje BLOCKED bez uruchomienia równoległej operacji i wypisuje procesy ją trzymające. `EVENT_MAP_STACK_LOCK_WAIT=<sekundy>` pozwala poczekać na swoją kolej zamiast od razu kończyć BLOCKED (domyślnie 0); po tym czasie operacja kończy się BLOCKED z kodem 2 i powodem. Deskryptor blokady trzyma wyłącznie nadzorca `bin/stack_lock.py`; procesy potomne (Compose, buildx, credential helpery) go nie dziedziczą, więc zawieszony lub osierocony potomek nie blokuje stacku po zakończeniu operacji. Zagnieżdżone wywołania tej samej operacji (np. `bin/compose` z `bin/local-up`) dołączają do blokady przodka przez losowy token `EVENT_MAP_STACK_LOCK_TOKEN`, ważny tylko, dopóki przodek trzyma blokadę. Ctrl+C trafia do operacji, a nadzorca czeka na jej koniec; SIGTERM i SIGHUP przekazuje dalej. Zabicie samego nadzorcy przez SIGKILL zwalnia blokadę, choć operacja może jeszcze trwać. Bezpośrednie polecenia silnika zmieniające współdzielony stack poza tym kontraktem są niedopuszczalne podczas runu. Runner porównuje containerId/imageId/sourceSHA przed i po suicie; wykryta zmiana daje `RUNTIME_CHANGED_DURING_RUN`, nigdy PASS dla starej wersji. To blokada lokalna; nie deklaruje koordynacji operacji z innego hosta.

### Kolejka, zatrzymanie poza kolejką i bramka zasobów

- **Kolejka FIFO.** Czekająca operacja dostaje numerowany bilet w katalogu `queue/` obok pliku blokady (`/tmp/event-map-stack-lock-<uid>/queue/`). Blokady próbuje tylko pierwsza żywa operacja, więc wchodzą po kolei: najdłużej czekająca pierwsza, niezależnie od momentu odpytywania. Kolejność obowiązuje między checkoutami, które mają kolejkę; checkout ze starszym `bin/stack_lock.py` odpytuje blokadę poza kolejką i może ją przejąć przed pierwszą operacją, także w przerwach między sprawdzeniami zasobów. Żywotność biletu pilnuje blokada pliku biletu: operacja zabita albo zakończona nie zostawia miejsca. Czekająca operacja wypisuje na stderr powód i miejsce w kolejce przy zmianie oraz co minutę.
- **Poza kolejką.** `bin/compose` pomija kolejkę dla `stop`, `down`, `kill`, `rm`, `ps`, `ls`, `logs`, `top`, `images`, `port`, `stats`, `config`, `version`, `events`, `pause`, `unpause`, `wait`, `attach` (zwalniają pamięć albo tylko czytają stan, więc nie czekają na cudzy build). Nie uruchamiaj ich dla projektu innego wątku. `up`, `build`, `run`, `start`, `restart`, `create`, `watch`, `scale` i `make up` czekają w kolejce; pozostałe podkomendy (np. `exec`, `pull`) i `bin/test-ui --stack-mode existing` czekają w kolejce bez bramki zasobów.
- **Próg wolnej pamięci.** Operacja startu (`up`, `build`, `run`, `start`, `restart`, `create`, `watch`, `scale`, `make up`, `bin/test-ui --stack-mode start`) jest wpuszczana, gdy wolna pamięć silnika (`MemTotal` z `docker info` minus suma użycia kontenerów z `docker stats`) wynosi co najmniej `EVENT_MAP_STACK_MIN_FREE_MEMORY_GIB` (domyślnie `3`; `0` wyłącza). Brak pamięci to oczekiwanie w kolejce z komunikatem `not enough free engine memory`; po `EVENT_MAP_STACK_LOCK_WAIT` operacja kończy się BLOCKED z kodem 2. Na Linuksie z natywnym Dockerem `MemTotal` to pamięć hosta, więc wynik jest zawyżony o pamięć innych procesów.
- **Limit stacków.** `EVENT_MAP_STACK_MAX_FULL` (domyślnie `3`; `0` wyłącza) ogranicza liczbę jednocześnie działających stacków. Pełny stack (z `event-ai`) liczy za 1, stack w trybie `EVENT_MAP_AI_MODE=off` (bez `event-ai` i Qdranta) za 0,5; liczą się projekty Compose z działającą usługą `next-to-you` albo `event-ai`. Start jest wpuszczany, gdy suma działających stacków i nowego nie przekracza limitu. Przekroczenie czeka tak jak brak pamięci, a po limicie czekania daje BLOCKED z listą działających projektów i nie zatrzymuje żadnego z nich. Limit jest górną granicą liczby stacków, nie gwarancją pojemności: start dopuszczony przez limit nadal musi przejść próg wolnej pamięci, więc przy zajętej pamięci (np. w trakcie budowania obrazów albo przy małej pamięci silnika) może czekać także poniżej limitu.
- **Start czekający na zasoby.** Start, który nie przeszedł bramki, zachowuje miejsce w kolejce, ale nie zatrzymuje operacji za sobą, które nie potrzebują zasobów (`exec`, `pull`, `bin/test-ui --stack-mode existing`) ani przeładowania działającego stacku; te wchodzą przed nim. Kolejny nowy start czeka za nim. Czekający start mierzy zasoby bez trzymania blokady co 5 s; przy ciągłym ruchu operacji, które go omijają, może przegrać wyścig o blokadę do końca `EVENT_MAP_STACK_LOCK_WAIT`.
- **Projekt, który już działa.** Ponowne `up`, `build` albo `run` w projekcie z działającym `next-to-you` albo `event-ai` (przeładowanie kontenera, `make seed-reference`) omija próg i limit: ich pamięć jest już zajęta, a start nie dodaje stacku. Projekt z samą infrastrukturą (np. po `make infra-up`) nie jest stackiem i przechodzi bramkę; start samej infrastruktury w nowym projekcie (`make infra-up`) jest też liczony jak pełny stack.
- **Silnik inny niż `docker`.** Dla Podmana oraz gdy silnik nie odpowiada, bramka jest pomijana z komunikatem `Resource check skipped` (jeden raz na operację); kolejka FIFO działa dalej.
- **Co trzyma blokadę w `make up`.** Blokada obejmuje konfigurację z OCI, build, odtworzenie serwisów i `up --wait`. Syntetyczny seed (`bin/seed-synthetic-events`) działa już po jej zwolnieniu: używa bezpośrednio silnika kontenerów, nie `bin/compose`, a zapis w bazie jest jedną transakcją, więc kolejny wątek może zacząć start w czasie seeda. `make up --config-only` pozostaje w całości pod blokadą bez bramki zasobów.

Wartości zmiennych `EVENT_MAP_STACK_*` sprawdza `bin/stack_gate.py`; niepoprawna wartość kończy operację BLOCKED przed uruchomieniem polecenia. Kolejka żyje w tym samym katalogu co blokada (`EVENT_MAP_STACK_LOCK_DIR` w testach).

Blokada leży w `/tmp/event-map-stack-lock-<uid>/stack.lock`. Opcjonalna zmienna
`EVENT_MAP_STACK_LOCK_DIR` (ścieżka absolutna) wskazuje inny katalog blokady z tą samą
walidacją (katalog `0700` użytkownika, bez symlinku); katalog nadrzędny też musi należeć
do użytkownika. Zmienna służy wyłącznie testom: `setUpModule` w `tests/test_runner.py`
ustawia ją na prywatny katalog tymczasowy dla wszystkich testów modułu i ich podprocesów,
niezależnie od sposobu uruchomienia (`make test-runner` lub `unittest discover`). Testy
nie konkurują więc z blokadą hosta trzymaną przez inny checkout podczas `compose build/up`
i nie zwalniają jej. Nowy moduł testów, który wywołuje `bin/compose` lub `stack_lock`,
musi ustawić tę samą izolację, a dla `bin/compose` z silnikiem `docker` także prywatne `XDG_CACHE_HOME`, by nie zapisywać konfiguracji Dockera stacku w katalogu domowym. Test, który uruchamia start stacku (`up`, `build`, `make up`), ustawia też `EVENT_MAP_STACK_MIN_FREE_MEMORY_GIB=0` i `EVENT_MAP_STACK_MAX_FULL=0` albo podstawia silnik, żeby nie mierzyć silnika hosta. Nie ustawiaj zmiennej dla prawdziwych operacji na stacku,
bo wyłącza wzajemne wykluczanie z innymi checkoutami; wrapper `bin/stack_lock.py` (używany
przez `bin/compose`) ostrzega wtedy na stderr, `bin/test-ui` nie ostrzega.

### Credential helper Dockera i odblokowanie

Docker Desktop zapisuje w `~/.docker/config.json` `"credsStore": "desktop"`. Każde pobranie metadanych obrazu przy budowie uruchamia wtedy `docker-credential-desktop`, który potrafi się zawiesić (np. w sesji bez dostępu do pęku kluczy), a build kończy się `DeadlineExceeded`. Dlatego `bin/compose` dla silnika `docker` ustawia własny `DOCKER_CONFIG` w `${XDG_CACHE_HOME:-~/.cache}/event-map/docker-config` (`bin/docker_config.py`). Ta konfiguracja zachowuje kontekst (`currentContext`, katalog `contexts`), wtyczki CLI (`cliPluginsExtraDirs`), stan `buildx` i `proxies`, ale nie ma `credsStore`, `credHelpers` ani zapisanych `auths`. Obrazy stacku są publiczne, więc pobieranie jest anonimowe. `EVENT_MAP_DOCKER_CREDENTIALS=user` przywraca konfigurację użytkownika, np. dla prywatnego rejestru albo po przekroczeniu limitu anonimowych pobrań z Docker Hub. `bin/test-ui` używa tej samej konfiguracji także dla bezpośrednich wywołań `docker` (obraz Playwright). Wpis `proxies` z poświadczeniami w URL nie jest kopiowany. Blokady to nie dotyczy: nawet z konfiguracją użytkownika helper nie dziedziczy deskryptora.

Blokadę trzymaną przez osierocony helper ze starszej wersji skryptów zwalnia:

```bash
./bin/stack-unlock --dry-run
./bin/stack-unlock
```

Skrypt zatrzymuje wyłącznie procesy, które jednocześnie trzymają `stack.lock`, nazywają się `docker-credential-*`, mają PPID 1 i należą do bieżącego użytkownika, i wypisuje ich PID. Inne procesy z otwartym plikiem blokady wypisuje jako `LEFT RUNNING` i kończy kodem 1 (trwa lub czeka operacja na stacku); kod 0 oznacza, że żaden inny proces nie ma blokady otwartej. `--dry-run` niczego nie zatrzymuje i kończy kodem 1, gdy jakikolwiek proces ma blokadę otwartą.

## Opcjonalna konfiguracja z OCI Vault

Przypięte wersje konfiguracji LOCAL i DEV można pobierać przez `bin/secrets oci`.
[Instrukcja](docs/oci-configuration.md) opisuje katalog nazw, prywatne generacje,
tryb Compose bez nadpisujących env oraz rotację i rollback. Dostarczenie narzędzia
nie potwierdza migracji środowisk ani usunięcia kopii CI.
