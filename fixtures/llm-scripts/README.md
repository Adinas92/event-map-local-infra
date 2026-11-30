# Skrypty odpowiedzi LLM (profil deterministyczny)

Domyślny katalog skryptów dla `EVENT_MAP_AI_MODE=deterministic`. Compose montuje
go read-only do kontenera `event-ai` jako `/run/llm-scripts`. Katalog na hoście
zmienia `LLM_SCRIPTS_DIR`, a plik wskazuje `LLM_SCRIPT_FILE`.

To repo nie przechowuje treści skryptów: format i scenariusze należą do
`event-ai` (schemat) i `event-map-e2e` (fixture). Pliki wrzucone tutaj lokalnie
mają zawierać wyłącznie dane syntetyczne. Opis trybu: [docs/secrets.md](../../docs/secrets.md).
