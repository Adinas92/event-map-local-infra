# Jedno źródło przełącznika profilu deterministycznego AI (ADR 0024, pkt 22).
# Wczytywane (source) przez bin/compose i bin/secrets; nie uruchamiać wprost.
#
# Przełącznik EVENT_MAP_AI_MODE: zmienna procesu (też z `make ... EVENT_MAP_AI_MODE=...`)
# ma pierwszeństwo przed linią w .env stacku. Pusta wartość lub brak = tryb live (Claude).
# Plik .env jest czytany tylko jako tekst (jedna linia), bez source i bez eval.

ai_mode_repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Plik .env stacku; EVENT_MAP_ENV_FILE służy testom (izolacja od lokalnego .env).
ai_mode_env_file="${EVENT_MAP_ENV_FILE:-${ai_mode_repo_dir}/.env}"

# Wypisuje znormalizowaną wartość (strip, lower) albo nic.
ai_mode_raw() {
  local value
  if [[ -n "${EVENT_MAP_AI_MODE+x}" && -n "${EVENT_MAP_AI_MODE//[[:space:]]/}" ]]; then
    value="${EVENT_MAP_AI_MODE}"
  elif [[ -r "${ai_mode_env_file}" ]]; then
    value="$(sed -n 's/^[[:space:]]*EVENT_MAP_AI_MODE[[:space:]]*=//p' "${ai_mode_env_file}" | tail -n 1)"
    value="${value%%#*}"
    value="${value//\"/}"
    value="${value//\'/}"
  else
    value=""
  fi
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  printf '%s' "${value}" | tr '[:upper:]' '[:lower:]'
}

# Kod wyjścia: 0 = deterministic, 1 = wyłączony, 2 = nieznana wartość (komunikat na stderr).
ai_mode_is_deterministic() {
  local mode
  mode="$(ai_mode_raw)"
  case "${mode}" in
    deterministic) return 0 ;;
    "") return 1 ;;
    *)
      echo "BLOCKED: nieznana wartość EVENT_MAP_AI_MODE; dozwolone: deterministic albo puste." >&2
      return 2
      ;;
  esac
}
