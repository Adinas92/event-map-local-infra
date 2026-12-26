# Jedno źródło przełącznika profilu deterministycznego AI (ADR 0024, pkt 22).
# Wczytywane (source) przez bin/compose i bin/secrets; nie uruchamiać wprost.
#
# Przełącznik EVENT_MAP_AI_MODE: deterministic (event-ai ze skryptu), off (stack bez event-ai i Qdrant)
# albo pusty (tryb live, Claude). Zmienna procesu (też z `make ... EVENT_MAP_AI_MODE=...`)
# ma pierwszeństwo przed linią w .env stacku.
# Plik .env jest czytany tylko jako tekst (jedna linia), bez source i bez eval.

ai_mode_repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Plik .env stacku; EVENT_MAP_ENV_FILE służy testom (izolacja od lokalnego .env).
ai_mode_env_file="${EVENT_MAP_ENV_FILE:-${ai_mode_repo_dir}/.env}"

# Wypisuje wartość ustawienia NAME (strip, bez cudzysłowów) albo nic: niepusta zmienna procesu
# ma pierwszeństwo przed linią w .env stacku.
ai_mode_setting() {
  local name="$1" value
  if [[ -n "${!name+x}" && -n "${!name//[[:space:]]/}" ]]; then
    value="${!name}"
  elif [[ -r "${ai_mode_env_file}" ]]; then
    value="$(sed -n "s/^[[:space:]]*${name}[[:space:]]*=//p" "${ai_mode_env_file}" | tail -n 1)"
    value="${value%%#*}"
    value="${value//\"/}"
    value="${value//\'/}"
  else
    value=""
  fi
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  printf '%s' "${value}"
}

# Wypisuje znormalizowaną wartość trybu (strip, lower) albo nic.
ai_mode_raw() {
  ai_mode_setting EVENT_MAP_AI_MODE | tr '[:upper:]' '[:lower:]'
}

# Wypisuje tryb stacku: deterministic, off (bez event-ai i Qdrant) albo live (Claude, wartość pusta).
# Kod wyjścia: 0 = rozpoznany tryb, 2 = nieznana wartość (komunikat na stderr, nic na stdout).
ai_mode_kind() {
  local mode
  mode="$(ai_mode_raw)"
  case "${mode}" in
    deterministic|off) printf '%s' "${mode}" ;;
    "") printf 'live' ;;
    *)
      echo "BLOCKED: nieznana wartość EVENT_MAP_AI_MODE; dozwolone: deterministic, off albo puste." >&2
      return 2
      ;;
  esac
}

# Kod wyjścia: 0 = deterministic, 1 = inny rozpoznany tryb (live albo off), 2 = nieznana wartość.
ai_mode_is_deterministic() {
  local kind
  kind="$(ai_mode_kind)" || return 2
  [[ "${kind}" == deterministic ]]
}

# Kod wyjścia: 0 = off, 1 = inny rozpoznany tryb, 2 = nieznana wartość.
ai_mode_is_off() {
  local kind
  kind="$(ai_mode_kind)" || return 2
  [[ "${kind}" == off ]]
}

# Tryb embeddingów (EM-433): `off` (domyślnie, Voyage i klucz jak dotąd) albo `cache-only` (wektory wyłącznie z
# fixtures/embeddings-cache, bez klucza i bez sieci). Zmienna EVENT_MAP_EMBEDDINGS_CACHE_MODE (proces ma pierwszeństwo
# przed .env). Działa tylko z EVENT_MAP_AI_MODE=deterministic: nakładka compose.deterministic-ai.yaml przekazuje ją
# do event-ai jako EMBEDDINGS_CACHE_MODE. Kod wyjścia: 0 = rozpoznany tryb, 2 = nieznana wartość.
ai_mode_embeddings_cache() {
  local mode
  mode="$(ai_mode_setting EVENT_MAP_EMBEDDINGS_CACHE_MODE)"
  case "${mode}" in
    cache-only|off) printf '%s' "${mode}" ;;
    "") printf 'off' ;;
    *)
      echo "BLOCKED: nieznana wartość EVENT_MAP_EMBEDDINGS_CACHE_MODE; dozwolone: off albo cache-only." >&2
      return 2
      ;;
  esac
}

# Kod wyjścia: 0 = klucz VOYAGE_API_KEY niewymagany (deterministic + cache-only), 1 = wymagany, 2 = nieznana wartość.
ai_mode_voyage_key_optional() {
  local kind cache
  kind="$(ai_mode_kind)" || return 2
  cache="$(ai_mode_embeddings_cache)" || return 2
  [[ "${kind}" == deterministic && "${cache}" == cache-only ]]
}

# Stack jak DEV: EVENT_MAP_DEV_LIKE=1 (proces ma pierwszeństwo przed .env); puste albo 0 = wyłączony.
# Kod wyjścia: 0 = rozpoznana wartość (wypisuje 1 albo 0), 2 = nieznana.
ai_mode_dev_like() {
  local value
  value="$(ai_mode_setting EVENT_MAP_DEV_LIKE)"
  case "${value}" in
    1) printf '1' ;;
    ""|0) printf '0' ;;
    *)
      echo "BLOCKED: nieznana wartość EVENT_MAP_DEV_LIKE; dozwolone: 1, 0 albo puste." >&2
      return 2
      ;;
  esac
}
