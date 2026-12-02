# Dane referencyjne stacku: miasta i role

Świeża baza `next_to_you` po migracjach Liquibase nie ma miast ani ról. Bez miasta
lista wydarzeń z `?city=<slug>` zwraca 400, a wydarzenie utworzone przez UI nie trafia
na listę miasta. Bez roli `ROLE_ADMIN` nie ma jak sprawdzić tras moderacji.

## Seed przy każdym starcie

Serwis Compose `reference-seed` uruchamia się raz przy każdym `up`, gdy `next-to-you`
jest healthy, czyli po migracjach schematu. Wykonuje
[`docker/reference-seed/reference-data.sql`](../docker/reference-seed/reference-data.sql)
w jednej transakcji:

- miasta z sekcji `cities` w [`fixtures/synthetic-events.json`](../fixtures/synthetic-events.json)
  (dziś `gdansk`, `krakow`, `warsaw`, `wroclaw`) z nazwami `pl` i `en`; to ta sama lista,
  której używa [syntetyczny zestaw wydarzeń](synthetic-events.md),
- role `ROLE_USER` i `ROLE_ADMIN` z id z sekwencji `role_id_sequence`, tej samej, której
  używa backend. Gdy sekwencja jest za najwyższym `role.id` (np. po ręcznym
  `MAX(id)+1`), seed najpierw ją wyrównuje.

Seed wstawia tylko brakujące wiersze. Nie zmienia istniejących miast, tłumaczeń ani
ról i nie tworzy kont. Działa także przy `make up SEED=0`, na izolowanym projekcie
uruchomionym przez `bin/compose up` i bez `event-ai` i Qdrant (np. nakładka `ai-gated`
z `event-map-e2e`). Wynik jest w logu serwisu:

```bash
make logs SERVICE=reference-seed   # REFERENCE_SEED_OK cities=4 translations=8 roles=2
```

`next-to-you-ui` czeka na zakończenie seedu z kodem 0. Dzięki tej zależności
`up --wait` przyjmuje zakończony serwis, a błąd seedu (np. `REFERENCE_SEED_SCHEMA_MISSING`)
zatrzymuje start z niezerowym kodem. Seed nie uruchamia się, gdy startujesz tylko
wybrane serwisy, np. `up -d next-to-you`; dodaj wtedy `reference-seed` do listy.

Ponowne uruchomienie na działającym projekcie (bez zmian, gdy dane już są):

```bash
make seed-reference                       # projekt z .env albo event-map-local
make seed-reference PROJECT=event-map-<x> # izolowany projekt
```

Uruchamiaj go z tymi samymi zmiennymi co start projektu (`EVENT_MAP_SECRETS_DIR`,
ścieżki `*_PATH`), bo Compose sprawdza konfigurację wszystkich serwisów.

## Konto ADMIN

Konto nie powstaje w seedzie, bo wymagałoby hasła w repo. Załóż syntetyczne konto
(`@example.com`) przez UI albo `POST /ui/auth/signup`, potwierdź je linkiem z MailHog
tego stacku, a potem nadaj rolę:

```bash
make grant-admin EMAIL=<adres> PROJECT=event-map-<x>
```

Komenda działa tylko na projekcie `event-map-*`, na kontenerze `postgres` tego
projektu. Brak konta (`USER_NOT_FOUND`) albo kilka kont z tym adresem
(`USER_AMBIGUOUS`) kończy ją kodem 2 bez zmian. Ponowne wywołanie nie zmienia
stanu. Zaloguj się ponownie po nadaniu roli, bo sesja zawiera role z chwili logowania.

## Ograniczenia

- Podman: warunek `service_completed_successfully` w `podman-compose` nie był
  sprawdzony; silnik pozostaje opcjonalny i wymaga osobnej walidacji.
- Miasto `emptyCity` zestawu (Berlin) nie jest seedowane, tak jak w seedzie wydarzeń.
- Seed nie rozpoznaje środowiska. Działa tylko w sieci Compose lokalnego stacku;
  nie uruchamiaj go na TEST ani PROD.
