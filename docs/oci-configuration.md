# Konfiguracja aplikacji z OCI Vault

Integracja deploy/start dla LOCAL i DEV. Nie zmienia hostingu i nie potwierdza
migracji istniejącego środowiska. Na LOCAL `make up` domyślnie pobiera konfigurację
i kopiuje nazwy z listy projekcji do lokalnego katalogu sekretów (sekcja
[LOCAL przy `make up`](#local-przy-make-up)). Pełna nakładka `compose.oci.yaml`
pozostaje jawnym trybem. Pełna procedura IAM, migracji i odbioru jest w
[wiki konfiguracji OCI](https://github.com/Adinas92/event-map-docs/blob/main/docs/runbook/oci-konfiguracja.md).

## LOCAL przy `make up`

`bin/local-up` (cel `make up`) przed startem kontenerów wywołuje
`bin/local_config.py ensure` dla `event-ai`, `next-to-you` i `next-to-you-ui`:

| Ustawienie | Domyślnie |
| --- | --- |
| descriptory LOCAL (`EVENT_MAP_OCI_DESCRIPTORS`) | `~/.config/event-map/oci-descriptors/local-<serwis>.json` |
| generacje (`EVENT_MAP_OCI_ROOT`) | `~/.config/event-map/oci-config/local/<serwis>/` |
| profil OCI CLI (`EVENT_MAP_OCI_PROFILE`, `EVENT_MAP_OCI_AUTH`) | `EVENT-MAP-SETUP`, `security_token` |

`ensure` tylko czyta Vault. Domyślny profil `EVENT-MAP-SETUP` ma jednak dziś także
prawo zapisu, więc nie spełnia zasady najmniejszych uprawnień. Profil tylko do odczytu
ustawisz przez `EVENT_MAP_OCI_PROFILE`.

Bieżąca generacja (`current`) jest używana bez pobierania, gdy: zgadza się dokładnie
z descriptorem (bundle, `version_number`, nazwy, suma katalogu), ma wszystkie
wymagane pliki `0600` w katalogu `0700` i sumę `files_sha256` zapisaną przy
`sync`. Brak pliku, zmieniona zawartość, nowa wersja w descriptorze, generacja bez
sumy (sprzed tej zmiany) albo nieudany poprzedni `sync` powodują ponowne pobranie.

Po walidacji `ensure` kopiuje do lokalnego katalogu sekretów wyłącznie nazwy z
[`config/oci-local-projection.json`](../config/oci-local-projection.json). Adresy
usług, klienci `oauth-local` (ADR 0025), baza i Qdrant pozostają w `compose.yaml`.
Serwisy ze zmienionymi plikami są odtwarzane (`--force-recreate`), bo zmiana pliku
w katalogu sekretów nie zmienia konfiguracji Compose. Opis rejestru kopii i
konfliktu z ręcznie zmienionym plikiem: [docs/secrets.md](secrets.md#pobieranie-z-oci).

### Błąd i tryb awaryjny

Bez przełącznika każdy błąd (brak descriptora, wygasła sesja, odmowa Vault,
niezgodny payload) zatrzymuje `make up` przed Compose. Komunikat ma stały kod,
krok (`oci sync local/<serwis>` albo projekcja) i komendę naprawy, np.:

```text
BLOCKED: OCI_READ_FAILED (krok: oci sync local/event-ai); sesja lub dostęp OCI. Odnów: oci session authenticate --profile-name EVENT-MAP-SETUP --region eu-amsterdam-1 i ponów make up
```

Tryb awaryjny jest zawsze jawny:

- `make up CONFIG_FALLBACK=last-valid` używa ostatniej generacji, która przechodzi
  kontrolę integralności (pliki, uprawnienia, suma), także gdy descriptor wskazuje
  nowszą wersję; wypisuje ostrzeżenie z nazwą serwisu. Brak takiej generacji to
  `NO_VALID_GENERATION`.
- `make up CONFIG_SOURCE=local` pomija OCI i używa wyłącznie lokalnego katalogu
  sekretów (`make secrets-set`).

Zmiana `config/oci-config-catalog.json` w repo unieważnia descriptory i generacje
(`CATALOG_VERSION`; tryb awaryjny też jej nie obejdzie). Naprawa nie zmienia Vault:
ponowne przypięcie każdej klasy przez `provision-local --target-secret-id`
(sekcja niżej). Plik zmieniony ręcznie (`PROJECTION_CONFLICT`) wymaga
`CONFIG_OVERWRITE=1` albo `make secrets-remove`.

Po kroku konfiguracji `make up` wykonuje `bin/secrets check full-ai`. Brak klucza
LLM albo klientów `oauth-local` zatrzymuje start także w trybie
`CONFIG_SOURCE=local`; bez klucza LLM służy `EVENT_MAP_AI_MODE=deterministic`.

`make config-sync` wykonuje sam krok konfiguracji (bez kontroli `full-ai`); `make test-e2e` wykonuje go przed
testami. `bin/test-ui` uruchamiany bezpośrednio go nie wykonuje i używa bieżącego
katalogu sekretów.

### Przygotowanie bundle LOCAL i descriptorów

Bundle LOCAL (`event-map-local-<serwis>-<klasa>`) mogą zawierać także wartości
pełnej nakładki LOCAL; `make up` kopiuje z generacji wyłącznie nazwy z listy
projekcji. Wartości wspólne (klucze LLM i obrazów, klient Google) mają być równe
DEV, tak samo namespace, bucket i region zdjęć (`NTY_IMAGE_STORAGE_OCI_*`),
a `CARTO_BASEMAPS_API_KEY` jest osobnym kluczem ograniczonym do `localhost`.

`provision-local` przygotowuje jedną klasę bundle i zapisuje albo uzupełnia
descriptor LOCAL. Descriptor wymienia wszystkie nazwy bundle, bo pobranie odrzuca
nazwy spoza descriptora.

- `--target-secret-id` bez `--source-secret-id`: tylko przypina bieżącą wersję
  istniejącego bundle (odczyt).
- Nazwa wymagana z listy projekcji (`LLM_API_KEY` dla `event-ai/secret`) musi być
  w bundle; jej brak to `REQUIRED_MISSING` przed jakimkolwiek zapisem.
- `--source-secret-id` (bundle DEV) z `--target-secret-id`: dopisuje do bundle LOCAL
  wspólne nazwy z listy projekcji jako nową wersję (`ifMatch`), zachowując pozostałe
  wartości LOCAL. Gdy wartości są już równe, nie tworzy wersji.
- `--source-secret-id` z `--compartment-id`, `--vault-id`, `--key-id`: zakłada nowy
  bundle wyłącznie ze wspólnymi wartościami.

Wartości trafiają do OCI wyłącznie przez prywatny plik `--from-json`; wynik zawiera
nazwy skopiowane, OCID i numer wersji. Przypięcie jest odczytem i działa profilem
`make up`. Dopisanie albo założenie bundle to mutacja Vault: wykonuje ją operator
profilem z prawem zapisu w compartmencie LOCAL (`use secrets`, `use keys`, przy
zakładaniu `manage secret-family`).

```sh
./bin/secrets local provision-local --service event-ai --class secret \
  --source-secret-id <OCID event-map-dev-event-ai-secret> \
  --target-secret-id <OCID event-map-local-event-ai-secret> \
  --profile <profil z prawem zapisu> --descriptors ~/.config/event-map/oci-descriptors
./bin/secrets local provision-local --service next-to-you --class parameter \
  --target-secret-id <OCID event-map-local-next-to-you-parameter> \
  --profile EVENT-MAP-SETUP --descriptors ~/.config/event-map/oci-descriptors
```

Przypnij każdą istniejącą klasę: `event-ai` (`secret`, `parameter`), `next-to-you`
(`secret`, `parameter`), `next-to-you-ui` (`public`). Nowa wersja trafia do
descriptora, a następny `make up` pobiera ją automatycznie. Rotacja wartości
wspólnej: nowa wersja bundle DEV, potem `provision-local` ze źródłem DEV dla LOCAL.

## Katalog i przypięcie

[`config/oci-config-catalog.json`](../config/oci-config-catalog.json) zawiera
dozwolone klucze migracji LOCAL i DEV z nazwą serwisu i klasą wartości.
Nazwa pliku domyślnie odpowiada nazwie klucza. Pole `target` podaje wyjątki
wymagane przez Spring configtree. Każdy descriptor wybiera zestaw `names`
i jego podzbiór `required`.
Włącz nazwy rzeczywiście potrzebne wybranym integracjom. Brakujące opcjonalne
wartości nie tworzą pustych plików. Wartość pusta, nieznana nazwa lub zła klasa
zatrzymuje import. Parametry wymagające pustej wartości reprezentuj pominięciem
opcjonalnej nazwy; nie rób jej `required`.

Descriptor zawiera `schema_version: 1`, `environment: local|dev`, `service`,
`region`, SHA-256 dokładnych bajtów katalogu `catalog_sha256` oraz `bundles`.
Każdy bundle ma `class`, `secret_id`, dodatni `version_number`, `names`, `required`.
Przykłady w [`config/oci`](../config/oci) mają syntetyczne referencje i są
szablonami, nie gotowym ustawieniem środowiska. Przypnij również commit narzędzia.
Po zmianie katalogu zaktualizuj sumę kontrolną w deskryptorach i ponownie
wykonaj `sync` z tymi samymi wersjami OCI. Starsze generacje pozostają
przypięte do poprzedniego katalogu i odpowiadającej mu wersji narzędzia.
Zastąp `REPLACE_WITH_SHA256_OF_CATALOG` wynikiem
`shasum -a 256 config/oci-config-catalog.json` oraz syntetyczne OCID prawdziwymi
referencjami właściwych bundle. Szablon przed uzupełnieniem jest odrzucany.

Vault przechowuje JSON osobno per środowisko, serwis i klasę (`secret`,
`parameter`; UI wyłącznie `public`). Payload ma dokładnie pola `environment`,
`service`, `class`, `values`; `values` mapuje dozwolone nazwy na niepuste stringi.
Maksymalny rozmiar dekodowanego dokumentu to konserwatywnie 25 000 bajtów.
Nie publikuj payloadów z rzeczywistymi wartościami w repo ani argumentach CLI.
Operator importuje je prywatnym, zatwierdzonym kanałem do Vault.

## Pobranie

Wymagane Python3.10+, OCI CLI, dostęp do Vault i prywatny katalog poza repo.
Profil CLI wybiera się jawnie; nazwa profilu nie dowodzi uprawnień IAM.

```sh
./bin/secrets oci sync \
  --deployment /prywatna-konfiguracja/local/event-ai.json \
  --root /prywatny-katalog/oci-config \
  --environment local --service event-ai \
  --profile EVENT-MAP-INSPECT --auth security_token
```

Powtórz osobno dla `next-to-you` i `next-to-you-ui` z ich descriptorami i
odpowiednimi profilami. Do stałego deployu użyj zatwierdzonej tożsamości:
`api_key` lub `instance_principal` tylko tam, gdzie rzeczywiście działa.
Fetcher nie przekazuje swoich poświadczeń dostępu do Vault do kontenerów.
Osobny profil i klucz backendu do Object Storage (`oci_config`,
`oci_api_key.pem`) pozostają jawnymi pozycjami katalogu konfiguracji backendu.

Sukces zwraca tylko `READY`, środowisko, serwis i bezwzględną ścieżkę generacji.
Katalogi mają `0700`, pliki konfiguracji `0600`; wyłącznie publiczny JS UI ma
`0644`, aby worker nginx mógł go czytać po montażu pojedynczego pliku. Katalog
bazowy musi należeć do operatora i mieć `0700`. Nie wskazuj repo ani symlinka.
Root twórz pod prywatnym, kontrolowanym katalogiem operatora, nie w publicznym
katalogu współdzielonym. Zawartości plików nie wyświetlaj.

## Dodanie lub zmiana jednej wartości

`set-value` dopisuje albo podmienia jedną dozwoloną nazwę w bieżącej wersji
bundle i zapisuje wynik jako nową wersję w Vault. Wartość wpisujesz dwa razy
w ukrytym prompcie. Do OCI trafia ona wyłącznie przez prywatny plik
`--from-json`, który narzędzie usuwa po wywołaniu. Pozostałe wartości bundle
nie są wyświetlane. Zapis używa etagu odczytanej wersji (`ifMatch`), więc
równoległa zmiana bundle kończy się błędem zamiast utraty tej zmiany. Bundle
z nazwą spoza katalogu jest odrzucany przed zapisem.

```sh
./bin/secrets oci set-value --environment dev --service event-ai --class secret \
  --secret-id <OCID bundle event-map-dev-event-ai-secret> \
  --name LLM_API_KEY --region eu-amsterdam-1 \
  --profile EVENT-MAP-WRITE --auth security_token
```

Gdy katalog zmienia nazwę wartości, `migrate-names` przenosi zapisane wartości
bez wyświetlania ich i usuwa zbędne nazwy:

```sh
./bin/secrets oci migrate-names --environment dev --service event-ai --class secret \
  --secret-id <OCID bundle> --region eu-amsterdam-1 \
  --rename ANTHROPIC_API_KEY=LLM_API_KEY --rename OPENAI_API_KEY=IMAGE_API_KEY \
  --profile EVENT-MAP-WRITE --auth security_token
```

Polecenie zwraca `READY` z listą przeniesionych nazw i nowym `version_number`.
Odrzuca przeniesienie na nazwę, która już ma wartość (`TARGET_EXISTS`) i nazwy
poza katalogiem po migracji.

Sukces `set-value` zwraca `READY` z nazwą i nowym `version_number`. Wpisz ten numer do
deskryptora (`version_number` bundle), dodaj nazwę do `names`, a potem wykonaj
`sync` i odtworzenie kontenerów. `BLOCKED: OCI_WRITE_UNCONFIRMED` oznacza, że
zapis mógł się udać, ale nie doczekał stanu `ACTIVE`; przed ponowieniem sprawdź
w konsoli OCI bieżącą wersję sekretu. `OCI_WRITE_FAILED` obejmuje też konflikt etagu po równoległej zmianie; wtedy uruchom polecenie ponownie. Profil zapisu potrzebuje w compartmencie
bundle co najmniej `read secret-bundles` i `use secrets` oraz `use keys` dla
klucza szyfrującego Vault. Profil odczytu fetchera tych praw zapisu nie ma.

## Odtworzenie kontenerów

```sh
./bin/secrets oci compose --environment local \
  --release /prywatny-katalog/oci-config/local/event-ai/releases/GEN_AI \
  --release /prywatny-katalog/oci-config/local/next-to-you/releases/GEN_BE \
  --release /prywatny-katalog/oci-config/local/next-to-you-ui/releases/GEN_UI \
  -- up -d --force-recreate --no-build event-ai next-to-you next-to-you-ui
```

Wymagany Docker Compose >=2.24.4 (`!override`); inne providery wymagają osobnej
walidacji. Wrapper korzysta z istniejącego `bin/compose` i blokady stacku. Nie
uruchamiaj go podczas cudzych testów. Obrazy zbuduj wcześniej przez właściwy
workflow; `--no-build` nie produkuje nowych obrazów. Adresy i credentials lokalnych
dependencji muszą występować w odpowiednich bundle, bo overlay usuwa environment
z podstawowego Compose. Pozostają wyłącznie kontrolowane ścieżki bootstrapu.
Dotyczy to też OAuth S2S LOCAL (ADR 0025): bundle LOCAL `event-ai` musi wtedy
zawierać `EVENT_AI_AUTH_ISSUER`, `EVENT_AI_AUTH_JWKS_URL`, `NTY_MCP_OAUTH_TOKEN_URL`
i `NTY_MCP_OAUTH_AUDIENCE`, a bundle LOCAL `next-to-you` `NTY_EVENTMAP_AI_OAUTH_TOKEN_URL`
oraz `NTY_S2S_ISSUER`, `NTY_S2S_JWK_SET_URI`, `NTY_S2S_AUDIENCE` i `NTY_S2S_SCOPE`,
z wartościami jak w `compose.yaml`. Kontener `oauth-local` czyta klucz i rejestr
z lokalnego katalogu sekretów niezależnie od nakładki, więc pliki klientów
(`next-to-you/NTY_EVENTMAP_AI_OAUTH_*`, `event-ai/NTY_MCP_OAUTH_*`) muszą tam
mieć te same wartości co w bundle LOCAL; inaczej token kończy się `401 invalid_client`.
Nie przekazuj dodatkowego overlayu przywracającego stare env. Runner Playwright
pozostaje poza migracją aplikacji; jego osobne dane nie są pobierane przez importer.

Podaj konkretne ścieżki `releases/<id>`, nie `current`. Hostowy symlink jest tylko
lokalnym wskaźnikiem; nie przełącza bind mountu istniejącego kontenera. Montaże
nie tworzą automatycznie brakujących źródeł. Backend ma wymagany `configtree`,
AI istniejące `secrets_dir`. UI dostaje tylko publiczny JS, a entrypoint uruchamia
nginx bez skryptu generującego stary config z environment. Nie ma hot reload.
DEV może użyć tego wariantu wyłącznie na potwierdzonym celu Compose; nie oznacza
to istnienia ani provisioningu takiego celu.

## Awaria, rotacja i rollback

Błąd OCI, nieprawidłowy JSON, wersja, środowisko, serwis, klasa lub wymagane nazwy
zwraca stały kod `BLOCKED` i nie przełącza `current`. Nie odtwarzaj kontenerów po
nieudanym `sync`. Wrapper nie wybiera automatycznie poprzedniej konfiguracji.
Działający wcześniej proces może pozostać na swojej generacji.

Rotacja: nowa wersja Vault → nowy descriptor → `sync` → recreate → smoke.
Rollback: poprzedni descriptor z dokładnymi wersjami → ponowny `sync` → recreate
ze zwróconymi generacjami → smoke. Stare prywatne generacje nie są automatycznie
usuwane; operator wyznacza okno retencji i usuwa nieużywane generacje po odbiorze.
Cofnięcie wersji Vault nie przywraca odwołanego klucza u zewnętrznego dostawcy.

Testy offline: `python3 -m unittest discover -s tests -p test_oci_config.py -v`.
Nie zastępują live IAM ani startu aplikacji. Nie usuwaj starych wartości CI przed
odbiorem działającego środowiska i rozwiązaniem bootstrapu dostępu do OCI.
