-- Dane referencyjne lokalnego stacku: miasta z tłumaczeniami i role kont.
-- Uruchamia go serwis Compose reference-seed przy każdym starcie stacku, po gotowości
-- next-to-you (schemat Liquibase), także na izolowanych projektach i przy SEED=0.
-- Źródło miast: sekcja `cities` syntetycznego zestawu (jedna lista dla obu seedów).
-- Tylko wstawia brakujące wiersze; nie zmienia istniejących miast, tłumaczeń ani ról.
-- Konta nie powstają tutaj: konto zakłada UI albo API, rolę ADMIN nadaje make grant-admin.
\set ON_ERROR_STOP 1
\set dataset `cat /reference/synthetic-events.json`
BEGIN;
SET LOCAL lock_timeout = '10s';

DO $$
BEGIN
    IF current_database() <> 'next_to_you' THEN
        RAISE EXCEPTION 'REFERENCE_SEED_UNEXPECTED_DATABASE';
    END IF;
    IF to_regclass('public.cities') IS NULL OR to_regclass('public.city_translations') IS NULL
            OR to_regclass('public.role') IS NULL OR to_regclass('public.role_id_sequence') IS NULL THEN
        RAISE EXCEPTION 'REFERENCE_SEED_SCHEMA_MISSING';
    END IF;
END $$;

CREATE TEMP TABLE reference_cities ON COMMIT DROP AS
SELECT city.key AS slug, city.value ->> 'pl' AS name_pl, city.value ->> 'en' AS name_en
FROM jsonb_each((:'dataset')::jsonb -> 'cities') AS city;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM reference_cities)
            OR EXISTS (SELECT 1 FROM reference_cities
                       WHERE slug !~ '^[a-z]+$' OR coalesce(name_pl, '') = '' OR coalesce(name_en, '') = '') THEN
        RAISE EXCEPTION 'REFERENCE_SEED_DATASET_INVALID';
    END IF;
END $$;

-- Blokady chronią przed równoległym zapisem tych samych słowników (seed wydarzeń, backend).
LOCK TABLE cities, city_translations, role IN SHARE ROW EXCLUSIVE MODE;

INSERT INTO cities (slug, created_at)
SELECT r.slug, CURRENT_TIMESTAMP
FROM reference_cities r
WHERE NOT EXISTS (SELECT 1 FROM cities c WHERE lower(c.slug) = r.slug);

INSERT INTO city_translations (city_id, language_code, name)
SELECT c.id, t.language_code, t.name
FROM reference_cities r
CROSS JOIN LATERAL (VALUES ('pl', r.name_pl), ('en', r.name_en)) AS t(language_code, name)
JOIN cities c ON lower(c.slug) = r.slug
WHERE NOT EXISTS (SELECT 1 FROM city_translations x WHERE x.city_id = c.id AND x.language_code = t.language_code);

-- Backend nadaje role.id z sekwencji; baza po ręcznym przepisie MAX(id)+1 może mieć
-- sekwencję za tabelą, więc najpierw ją wyrównaj, potem wstawiaj tylko przez nextval.
DO $$
BEGIN
    IF (SELECT max(id) FROM role) >= (SELECT CASE WHEN is_called THEN last_value + 1 ELSE last_value END
                                      FROM role_id_sequence) THEN
        PERFORM setval('role_id_sequence', (SELECT max(id) FROM role));
    END IF;
END $$;

INSERT INTO role (id, name)
SELECT nextval('role_id_sequence'), wanted.name
FROM (VALUES ('ROLE_USER'), ('ROLE_ADMIN')) AS wanted(name)
WHERE NOT EXISTS (SELECT 1 FROM role r WHERE r.name = wanted.name);

SELECT format('REFERENCE_SEED_OK cities=%s translations=%s roles=%s',
              (SELECT count(*) FROM cities c JOIN reference_cities r ON lower(c.slug) = r.slug),
              (SELECT count(*) FROM city_translations x JOIN cities c ON c.id = x.city_id
                                                       JOIN reference_cities r ON lower(c.slug) = r.slug),
              (SELECT count(*) FROM role WHERE name IN ('ROLE_USER', 'ROLE_ADMIN')));
COMMIT;
