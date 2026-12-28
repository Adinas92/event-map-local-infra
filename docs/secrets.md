# Sekrety lokalnego stacku

## Model

- wartości nie trafiają do Git ani `.env`,
- helper przyjmuje wartość interaktywnie bez echa,
- pliki i katalogi mają uprawnienia odpowiednio `0600` i `0700`,
- każdy kontener dostaje tylko katalog własnego serwisu,
- `event-ai` czyta pliki przez Pydantic `secrets_dir`,
- `next-to-you` czyta pliki przez Spring `configtree`,
- Playwright ładuje tylko jawnie dozwolone pliki auth w procesie testowym.

Nazwa pliku jest nazwą ustawienia, np.:

```text
~/.config/event-map/secrets/
├── event-ai/
│   └── LLM_API_KEY
├── next-to-you/
│   └── NTY_EVENTMAP_AI_OAUTH_CLIENT_SECRET
├── oauth-local/
│   ├── signing_key.pem
│   └── clients.json
└── playwright/
    └── PLAYWRIGHT_AUTH_PASSWORD
```

## Obsługa

```bash
make setup
make secrets-status
make secrets-check PROFILE=full-ai
make secrets-set SERVICE=event-ai NAME=LLM_API_KEY
make secrets-remove SERVICE=event-ai NAME=LLM_API_KEY
```

`secrets-list` pokazuje wyłącznie nazwy plików, nigdy wartości.

Slot rozmów w event-ai (obecnie Claude) wymaga `LLM_API_KEY` z konsoli dostawcy.
Użycie jest rozliczane per token z kredytów API organizacji (np. miesięcznych
kredytów planu Max) lub zakupionych środków; limit wydatków ustawia się u
dostawcy. Zapisz klucz przez `make secrets-set SERVICE=event-ai NAME=LLM_API_KEY`.
Po zmianie nazw zmień nazwę istniejących plików w `~/.config/event-map/secrets/event-ai/` (`ANTHROPIC_API_KEY` na `LLM_API_KEY`, `OPENAI_API_KEY` na `IMAGE_API_KEY`); stare nazwy są ignorowane. Dostawcę, adres i model wybierają `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_MODEL`
oraz `AI_EVENT_SEARCH_LLM_PROVIDER` i `AI_EVENT_SEARCH_LLM_MODEL`; slot obrazów
ma `IMAGE_PROVIDER`, `IMAGE_API_KEY`, `IMAGE_BASE_URL` i `IMAGE_MODEL`. Nazwy
zmiennych nie zdradzają dostawcy, więc jego zmiana to zmiana wartości.

Dla logowania Google w lokalnym UI klient OAuth musi mieć w Google Cloud
dokładnie autoryzowany URI przekierowania
`http://localhost:4200/login/oauth2/code/google`. Samo zapisanie identyfikatora
i sekretu klienta nie usuwa błędu `redirect_uri_mismatch`.
Przy pierwszym `secrets-init` helper sam generuje lokalny `APP_AUTH_TOKEN_SECRET`
dla backendu i również nigdy go nie wypisuje.

Źródłem prawdy dla wymaganych nazw jest wersjonowany
`config/secrets-manifest.tsv`. Profile:

- `core` — minimalny start i lokalne logowanie;
- `full-ai` — komunikacja S2S oraz co najmniej jeden provider LLM;
  poświadczenia klientów S2S generuje `make secrets-init`, jeśli ich brak;
- `e2e-auth` — konto dla testów Playwright wymagających logowania;
- `optional` — integracje niewymagane do podstawowego startu.

Na nowym komputerze `make setup` pokazuje komplet brakujących nazw bez tworzenia
pustych plików i bez wyświetlania jakiejkolwiek wartości.

## Profil deterministyczny AI (tylko LOCAL)

Przełącznik `EVENT_MAP_AI_MODE=deterministic` (zmienna procesu, argument `make`
albo linia w `.env` stacku; niepusta zmienna procesu ma pierwszeństwo przed `.env`) czytają wspólnie
`bin/compose`, `bin/secrets`, `bin/local-up` i `make`. Dozwolone wartości: `deterministic`, `off`
(patrz niżej) albo pusta; inna wartość kończy się błędem. Pusta `EVENT_MAP_AI_MODE=` nie wyłącza trybu ustawionego w `.env`;
wartość `live` nie istnieje. Aby wymusić Claude, usuń linię z `.env` (lub zakomentuj ją).

- `make secrets-check PROFILE=full-ai` pomija wymaganie `ai-provider` (brak
  `LLM_API_KEY`) i wypisuje linię `SKIP ai-provider` z powodem. Bez przełącznika
  nadal jest `MISSING ai-provider`. Kontrola rejestru wystawcy OAuth LOCAL profilu `full-ai` zostaje.
- `bin/compose` dokłada `compose.deterministic-ai.yaml`: `event-ai` dostaje
  `LLM_PROVIDER=scripted`, `AI_EVENT_SEARCH_LLM_PROVIDER=scripted`,
  `EVENT_AI_ENVIRONMENT=local`, `LLM_SCRIPT_PATH=/run/llm-scripts/<LLM_SCRIPT_FILE>`
  oraz katalog `LLM_SCRIPTS_DIR` (domyślnie `fixtures/llm-scripts/`) zamontowany
  read-only. `LLM_SCRIPT_FILE` jest wymagane w tym trybie dla każdej komendy Compose (także `make down`, `logs`, `status`). Gdy przełącznik stoi w `.env` stacku, trzymaj tam również `LLM_SCRIPT_FILE`.
- Razem z `compose.oci.yaml` tryb jest odrzucany, bo nakładka OCI zastępuje
  środowisko `event-ai` (`!override`) i mogłaby usunąć wybór `scripted`.
- Ręczne ustawienie `LLM_PROVIDER=scripted` bez przełącznika nie jest wspierane:
  `secrets-check` nadal wymaga klucza.

`EVENT_AI_ENVIRONMENT`, `LLM_SCRIPT_PATH` i wybór providera to parametry, nie
sekrety; nie zapisuj ich w katalogu sekretów. Domyślny `compose.yaml` ustawia
`EVENT_AI_ENVIRONMENT=local` także dla Claude.

`make up` w trybie `deterministic` sprawdza przed startem usług, że `LLM_SCRIPT_FILE`
jest nazwą pliku (bez ścieżki) istniejącego w `LLM_SCRIPTS_DIR`. Brak pliku albo
zmiennej kończy się `BLOCKED` i kodem 2, bez wywołania silnika kontenerów.

Czego tryb nie dowodzi: wynik deterministyczny pokazuje przepływ UI → backend →
`event-ai` dla wykonanych scenariuszy, ale nie jakość modelu, zgodność promptów
z Claude ani integrację live. To pokrywa osobny profil z kluczem. Treść skryptów
(schemat w `event-ai`, scenariusze w `event-map-e2e`) nie należy do tego repo.

## Tryb bez AI (tylko LOCAL)

`EVENT_MAP_AI_MODE=off` uruchamia stack bez `event-ai` i Qdrant: bez klucza LLM,
bez pobierania modelu embeddingów, bez ruchu do dostawcy LLM. Służy do smoke zmian
niezależnych od AI (np. ekrany UI, konta, moderacja).

- `bin/compose` dokłada `compose.no-ai.yaml`: `event-ai` i `qdrant` mają profil
  `ai-off` (nigdzie niewłączany, więc Compose je pomija), `next-to-you` dostaje
  `AI_SEARCH_ENABLED=false` (HTTP 503 `disabled` zamiast połączenia z `event-ai`) i
  `depends_on.event-ai.required: false`. Wymaga Docker Compose z obsługą `required`
  (>= 2.20). Tryb jest sprawdzony tylko na Docker Compose, nie na `podman-compose`.
- Przy zmianie konfiguracji sekretów `make up` w tym trybie nie odtwarza `event-ai` ani Qdrant,
  bo jawnie wskazana usługa wystartowałaby mimo nieaktywnego profilu.
- Tryb zakłada świeży projekt albo projekt zatrzymany przez `make down` bez przełącznika:
  działające kontenery `event-ai` i Qdrant z wcześniejszego uruchomienia `up` nie zatrzymuje.
- `make secrets-check PROFILE=full-ai` wypisuje `SKIP ai-provider`; kontrola rejestru
  wystawcy OAuth LOCAL zostaje.
- `make up` pomija seed syntetycznych wydarzeń z komunikatem. `reference-seed`
  (miasta i role) działa jak zawsze.
- Z `compose.oci.yaml` tryb jest odrzucany (jak `deterministic`).
- Czego tryb nie dowodzi: niczego o AI ani o wyszukiwaniu wektorowym. Nie jest też
  trybem `make test-e2e`, którego runner oczekuje kontenera `event-ai`.

## Pliki OCI

Dla opcjonalnej integracji OCI backend odczytuje profil `LOCAL` i klucz API
z tego samego katalogu tylko do odczytu. W profilu ustaw
`key_file=/run/secrets/oci_api_key.pem`. Zaimportuj dwa dedykowane pliki:

```bash
./bin/secrets set-file next-to-you oci_config /sciezka/do/profilu-local
./bin/secrets set-file next-to-you oci_api_key.pem /sciezka/do/klucza-local.pem
```

Import zachowuje wszystkie wiersze i zapisuje plik z uprawnieniami `0600`.
Opis prywatnego bucketu i sprawdzenia integracji znajduje się w
[runbooku OCI](https://github.com/Adinas92/event-map-docs/blob/main/docs/runbook/oci-zdjecia-wydarzen.md).

## Granica bezpieczeństwa

To rozwiązanie ogranicza przypadkowe ujawnienie w Git, konfiguracji Compose,
historii powłoki i `docker inspect`. Nie stanowi izolacji przed procesem działającym
na tym samym koncie użytkownika z prawem odczytu plików ani przed podmiotem z
dostępem do Docker socketa lub możliwością wykonania komendy w kontenerze.

Agentowi LLM należy udostępniać repozytoria i bezpieczne komendy (`make status`,
`make logs`), ale nie katalog sekretów, nieograniczony Docker socket ani polecenia
odczytujące środowisko procesu. Przy wymaganej twardej izolacji stack powinien być
uruchamiany przez osobne konto systemowe lub zewnętrzny runner bez dostępu agenta
do magazynu sekretów.

## Pobieranie z OCI

`make up` (oraz `make config-sync` i `make test-e2e`) pobiera albo weryfikuje
przypiętą generację LOCAL z OCI Vault i kopiuje do tego katalogu wyłącznie nazwy
z [`config/oci-local-projection.json`](../config/oci-local-projection.json):
`event-ai/LLM_API_KEY`, `event-ai/IMAGE_API_KEY`, `event-ai/VOYAGE_API_KEY`,
`next-to-you/oauth_google_client_id`, `next-to-you/oauth_google_client_secret`,
namespace, bucket i region zdjęć (`next-to-you/NTY_IMAGE_STORAGE_OCI_*`)
i `next-to-you-ui/CARTO_BASEMAPS_API_KEY`. Pozostałe pliki (klienci oauth-local,
`APP_AUTH_TOKEN_SECRET`, profil i klucz OCI zdjęć) zostają lokalne i nie są nadpisywane.

Plik `.oci-projection.json` w katalogu sekretów (`0600`) zapisuje dla każdej nazwy
id generacji i skrót SHA-256 skopiowanej wartości, bez samej wartości. Gdy plik
w katalogu różni się od ostatniej kopii i od nowej wartości, czyli zmieniono go
ręcznie, `make up` zatrzymuje się z nazwą pliku; nadpisanie wymaga
`CONFIG_OVERWRITE=1`. Plik o identycznej wartości jest przejmowany bez zmian.
Wartości istnieją więc w dwóch miejscach: w generacji OCI i w tym katalogu. Usuń je
z obu (`make secrets-remove` i stare generacje według [procedury OCI](oci-configuration.md))
przy wycofaniu poświadczenia.

`CONFIG_SOURCE=local` pomija OCI: wtedy katalog uzupełnia się ręcznie przez
`make secrets-set`. Pełny wariant nakładki `compose.oci.yaml` (`bin/secrets oci compose`)
pozostaje osobnym, jawnym trybem dla celu Compose typu DEV.

## Wystawca OAuth LOCAL

Katalog `oauth-local/` należy do kontenera `oauth-local` (ADR 0025) i jest
montowany tylko do odczytu. `signing_key.pem` to klucz RSA podpisu tokenów
LOCAL, tworzony raz przez `make secrets-init` (OpenSSL). `clients.json` jest
pochodną plików klientów serwisów (`next-to-you/NTY_EVENTMAP_AI_OAUTH_*`,
`next-to-you/NTY_EVENT_IMAGE_GENERATION_OAUTH_*`, `next-to-you/NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_*`, `event-ai/NTY_MCP_OAUTH_*`, `event-ai/NTY_INGESTION_OAUTH_*`): zawiera `client_id`, skrót SHA-256 sekretu,
audience i scope, bez sekretu w jawnej postaci. Klientów można ustawić tak
samo jak w DEV albo zostawić wartości wygenerowane przez `make secrets-init`.

Klient `event-ai/NTY_INGESTION_OAUTH_*` obsługuje ingest `event-ai` → `next-to-you`
(`POST /api/v1/events/ingest`, audience `https://next-to-you/api`, scope `events:ingest`).
Po aktualizacji repo `make secrets-init` generuje jego brakujące poświadczenia i odświeża
`clients.json`; do tego czasu `make secrets-check PROFILE=full-ai` zgłasza `MISSING`
z nazwą pozycji. Zmienne `NTY_INGESTION_OAUTH_TOKEN_URL`, `..._AUDIENCE` i `..._SCOPE`
ustawia `compose.yaml`.

Klient `next-to-you` ma trzy scope: `ai:event-search` (R2), `event-data.search-project`
(R15, `SearchProjectionCommand` z ADR 0008) i `event-data.search-projection-read` (odczyt stanu
projekcji przez rekonsyliację). Serwis prosi o każdy osobno, więc
jeden token niesie jeden scope. Po aktualizacji repo uruchom `make secrets-init`,
żeby odświeżyć `clients.json` o nowy scope.

Klient `next-to-you/NTY_EVENT_IMAGE_GENERATION_OAUTH_*` obsługuje generowanie zdjęcia wydarzenia
(`next-to-you` → `event-ai`, `POST /api/internal/event-images/generations`, audience
`https://event-map-ai/api`, jedyny scope `event-image.generate`; `event-ai` wymaga go przez
`EVENT_AI_AUTH_EVENT_IMAGE_SCOPE`). Jest osobny od klienta `NTY_EVENTMAP_AI_OAUTH_*`, więc token
wyszukiwania nie otwiera generowania i odwrotnie. Zmienne `NTY_EVENT_IMAGE_GENERATION_OAUTH_TOKEN_URL`,
`..._AUDIENCE`, `..._SCOPE` oraz `..._BASE_URL` ustawia `compose.yaml`; flaga
`NTY_EVENT_IMAGE_GENERATION_ENABLED` jest tam zawsze `false`, a `true` ustawia tylko nakładka
`compose.deterministic-ai.yaml` (razem z `IMAGE_PROVIDER=scripted` w `event-ai`). Po aktualizacji repo
uruchom raz `make secrets-init`: bez plików tego klienta `make secrets-check PROFILE=full-ai` zgłasza
`MISSING next-to-you/NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_*`.

Klient `next-to-you/NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_*` obsługuje streszczanie historii czatu (R19:
`next-to-you` → `event-ai`, `POST /api/internal/ai-chat/summaries`, audience `https://event-map-ai/api`,
scope `ai-chat.summarize`; `event-ai` wymaga go przez `EVENT_AI_AUTH_AI_CHAT_SUMMARY_SCOPE`). Ten sam klient ma też scope
`evi.daily-digest` dla dziennego przeglądu Evi (R20, `POST /api/internal/evi/daily-digests`; `event-ai` wymaga go przez
`EVENT_AI_AUTH_EVI_DAILY_DIGEST_SCOPE`); compose podaje każdemu żądaniu tokenu jawny, wąski scope. Jest osobny od
klientów wyszukiwania i generowania obrazu, więc żaden z tych tokenów nie otwiera streszczeń ani przeglądu i odwrotnie. Zmienne
`NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_TOKEN_URL`, `..._AUDIENCE`, `..._SCOPE` oraz `..._BASE_URL` ustawia `compose.yaml`.
Streszczanie jest zawsze włączone w aplikacji (bez flagi). Progi `NTY_AI_CHAT_HISTORY_SUMMARY_THRESHOLD_MESSAGES` i `..._BATCH_MESSAGES`
(domyślnie 100 i 50 jak w aplikacji; do smoke ustaw mniejsze, np. 6 i 4) zmieniasz na LOCAL zmienną procesu albo wpisem w `.env`,
bez edycji `compose.yaml`. Streszczanie wymaga też działającego dostawcy LLM w `event-ai`
(tryb deterministyczny nie ma skryptu dla streszczeń). Po aktualizacji repo uruchom raz `make secrets-init`: bez plików tego klienta
`make secrets-check PROFILE=full-ai` zgłasza `MISSING next-to-you/NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_*`. Na DEV i PROD
te same dwie pozycje (identyfikator i sekret) wpisuje operator do OCI secrets i przekazuje przez katalog sekretów `next-to-you`,
jak pozostałe klienty OAuth; nie ma ich w repozytorium.

- Po zmianie pliku klienta uruchom `make secrets-init` i zrestartuj serwis,
  który go używa (`next-to-you` albo `event-ai` czytają poświadczenia przy
  starcie); `oauth-local` czyta rejestr przy każdym żądaniu.
  `make secrets-check PROFILE=full-ai` nie zmienia plików i zgłasza `MISSING`
  albo `MISMATCH` z nazwą pozycji.
- Po wymianie klucza zrestartuj `event-ai`, bo trzyma JWKS w pamięci.
- Wystawca nie loguje sekretów, tokenów ani treści żądań. Odrzucony sekret
  daje `401 invalid_client` i log z nazwą pliku klienta.
