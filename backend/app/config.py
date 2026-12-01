import os

from dotenv import load_dotenv

load_dotenv()

# --- Postgres ---
POSTGRES_HOST = os.getenv("POSTGRES_HOST")
POSTGRES_PORT = os.getenv("POSTGRES_PORT")
POSTGRES_DB = os.getenv("POSTGRES_DB")
POSTGRES_USER = os.getenv("POSTGRES_USER")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD")
POSTGRES_POOL_MIN_SIZE = os.getenv("POSTGRES_POOL_MIN_SIZE", "2")   # готовые соединения в памяти
POSTGRES_POOL_MAX_SIZE = os.getenv("POSTGRES_POOL_MAX_SIZE", "10")  # пиковый лимит соединений под нагрузкой

# --- Ollama ---
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://ollama:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5-coder:7b")
OLLAMA_TIMEOUT_SECONDS = os.getenv("OLLAMA_TIMEOUT_SECONDS", "60")
OLLAMA_MAX_TOKENS = os.getenv("OLLAMA_MAX_TOKENS", "500")
OLLAMA_NUM_CTX = os.getenv("OLLAMA_NUM_CTX", "8192")

# --- Guardrails ---
MAX_ROWS = os.getenv("MAX_ROWS", "500")
QUERY_TIMEOUT_SECONDS = os.getenv("QUERY_TIMEOUT_SECONDS", "15")
SQL_MAX_ATTEMPTS = os.getenv("SQL_MAX_ATTEMPTS", "2")

# --- Chart rendering ---
CHART_RENDERER_URL = os.getenv("CHART_RENDERER_URL", "http://chart_renderer:3000")

# --- Wren ---
WREN_PROJECT_DIR = os.getenv("WREN_PROJECT_DIR", "/app/wren")
WREN_TIMEOUT_SECONDS = os.getenv("WREN_TIMEOUT_SECONDS", "20")
WREN_CONNECTION_INFO = os.getenv("WREN_CONNECTION_INFO")    # не обязателен, см. wren_client.py
WREN_SEARCH_LIMIT = os.getenv("WREN_SEARCH_LIMIT", "200")
WREN_SEARCH_MAX_DISTANCE = os.getenv("WREN_SEARCH_MAX_DISTANCE", "")
WREN_SEARCH_MAX_MODELS = os.getenv("WREN_SEARCH_MAX_MODELS", "4")       # сколько лучших таблиц отдаём в LLM (защита контекста от переполнения)
WREN_LEXICAL_WEIGHT = os.getenv("WREN_LEXICAL_WEIGHT", "3")             # вес поиска по словам в гибриде
CATEGORY_CACHE_TOP_N = os.getenv("CATEGORY_CACHE_TOP_N", "30").strip()
CATEGORY_CACHE_DAYS = os.getenv("CATEGORY_CACHE_DAYS", "1").strip()
SEMANTIC_MODE = os.getenv("SEMANTIC_MODE", "primary").strip().lower()

# --- Аутентификация ---
TOKENS_FILE = os.getenv("TOKENS_FILE", "/app/tokens.txt")
RATE_LIMIT_PER_MINUTE = os.getenv("RATE_LIMIT_PER_MINUTE", "20")

# --- Часовой пояс БД ---
CHART_TIMEZONE_OFFSET_HOURS = os.getenv("CHART_TIMEZONE_OFFSET_HOURS", "3")

# --- Логи ---
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

# --- Настройка порога для словарей ---
DICTIONARY_MATCH_THRESHOLD = os.getenv("DICTIONARY_MATCH_THRESHOLD", "75")

# --- Настройка sample rows ---
SAMPLE_ROWS_ENABLED = os.getenv("SAMPLE_ROWS_ENABLED", "false").strip().lower() in ("true", "1", "yes")
SAMPLE_ROWS_COUNT = os.getenv("SAMPLE_ROWS_COUNT", "1")

# --- Настройка обратной связи ---
QUERY_CACHE_MAX_SIZE = os.getenv("QUERY_CACHE_MAX_SIZE", "500")
RECALL_EXAMPLES_LIMIT = os.getenv("RECALL_EXAMPLES_LIMIT", "3")
RECALL_MAX_DISTANCE = os.getenv("RECALL_MAX_DISTANCE", "")

def _validate() -> None:
    errors: list[str] = []

    # Проверка что обязательные строки не пустые
    required_strings = {
        "POSTGRES_HOST": POSTGRES_HOST,
        "POSTGRES_DB": POSTGRES_DB,
        "POSTGRES_USER": POSTGRES_USER,
        "POSTGRES_PASSWORD": POSTGRES_PASSWORD,
    }
    for name, value in required_strings.items():
        if not value or not value.strip():
            errors.append(f"{name} не задан или пустой")

    # Проверка что числа это действительно числа
    required_ints = {
        "POSTGRES_PORT": POSTGRES_PORT,
        "POSTGRES_POOL_MIN_SIZE": POSTGRES_POOL_MIN_SIZE,
        "POSTGRES_POOL_MAX_SIZE": POSTGRES_POOL_MAX_SIZE,
        "OLLAMA_TIMEOUT_SECONDS": OLLAMA_TIMEOUT_SECONDS,
        "OLLAMA_MAX_TOKENS": OLLAMA_MAX_TOKENS,
        "OLLAMA_NUM_CTX": OLLAMA_NUM_CTX,
        "MAX_ROWS": MAX_ROWS,
        "QUERY_TIMEOUT_SECONDS": QUERY_TIMEOUT_SECONDS,
        "WREN_TIMEOUT_SECONDS": WREN_TIMEOUT_SECONDS,
        "RATE_LIMIT_PER_MINUTE": RATE_LIMIT_PER_MINUTE,
        "DICTIONARY_MATCH_THRESHOLD": DICTIONARY_MATCH_THRESHOLD,
        "WREN_SEARCH_LIMIT": WREN_SEARCH_LIMIT,
        "WREN_SEARCH_MAX_MODELS": WREN_SEARCH_MAX_MODELS,
        "SQL_MAX_ATTEMPTS": SQL_MAX_ATTEMPTS,
        "SAMPLE_ROWS_COUNT": SAMPLE_ROWS_COUNT,
        "QUERY_CACHE_MAX_SIZE": QUERY_CACHE_MAX_SIZE,
        "RECALL_EXAMPLES_LIMIT": RECALL_EXAMPLES_LIMIT,
    }
    for name, value in required_ints.items():
        if not value or not str(value).strip():
            errors.append(f"{name} не задан или пустой")
            continue
        if not str(value).strip().isdigit():
            errors.append(f"{name} должен быть числом, получили: '{value}'")

    for key, value in (("CATEGORY_CACHE_TOP_N", CATEGORY_CACHE_TOP_N),
                       ("CATEGORY_CACHE_DAYS", CATEGORY_CACHE_DAYS)):
        if not value.isascii() or not value.isdecimal() or int(value) < 1:
            errors.append(f"{key} должен быть положительным целым числом")            

    if WREN_SEARCH_MAX_DISTANCE.strip():
        try:
            float(WREN_SEARCH_MAX_DISTANCE)
        except ValueError:
            errors.append(
                f"WREN_SEARCH_MAX_DISTANCE должен быть числом или пустым, получили: '{WREN_SEARCH_MAX_DISTANCE}'"
            )            

    try:
        if float(WREN_LEXICAL_WEIGHT) <= 0:
            errors.append(f"WREN_LEXICAL_WEIGHT должен быть больше 0, получили: '{WREN_LEXICAL_WEIGHT}'")
    except ValueError:
        errors.append(f"WREN_LEXICAL_WEIGHT должен быть числом, получили: '{WREN_LEXICAL_WEIGHT}'")
    if RECALL_MAX_DISTANCE.strip():
        try:
            float(RECALL_MAX_DISTANCE)
        except ValueError:
            errors.append(f"RECALL_MAX_DISTANCE должен быть числом или пустым, получили: '{RECALL_MAX_DISTANCE}'")            

    if not CHART_TIMEZONE_OFFSET_HOURS.strip().lstrip("-").isdigit():
        errors.append(
            f"CHART_TIMEZONE_OFFSET_HOURS должен быть целым числом (можно "
            f"отрицательным), получили: '{CHART_TIMEZONE_OFFSET_HOURS}'"
        )

    if LOG_LEVEL.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        errors.append(f"LOG_LEVEL должен быть одним из DEBUG/INFO/WARNING/ERROR, получили: '{LOG_LEVEL}'")            

    # Проверка формата URL-полей
    if not OLLAMA_URL.startswith("http"):
        errors.append(f"OLLAMA_URL должен начинаться с http, получили: '{OLLAMA_URL}'")
    if not CHART_RENDERER_URL.startswith("http"):
        errors.append(f"CHART_RENDERER_URL должен начинаться с http, получили: '{CHART_RENDERER_URL}'")

    if errors:
        validate_msg = "\n".join(f"  - {e}" for e in errors)
        raise EnvironmentError(
            f"\n\nОшибка конфигурации, backend не может запуститься!\n"
            f"Проверь файл .env:\n\n{validate_msg}\n"
        )


_validate()

CATEGORY_CACHE_TOP_N = int(CATEGORY_CACHE_TOP_N)
CATEGORY_CACHE_DAYS = int(CATEGORY_CACHE_DAYS)
POSTGRES_PORT = int(POSTGRES_PORT)
POSTGRES_POOL_MIN_SIZE = int(POSTGRES_POOL_MIN_SIZE)
POSTGRES_POOL_MAX_SIZE = int(POSTGRES_POOL_MAX_SIZE)
OLLAMA_TIMEOUT_SECONDS = int(OLLAMA_TIMEOUT_SECONDS)
OLLAMA_MAX_TOKENS = int(OLLAMA_MAX_TOKENS)
OLLAMA_NUM_CTX = int(OLLAMA_NUM_CTX)
MAX_ROWS = int(MAX_ROWS)
QUERY_TIMEOUT_SECONDS = int(QUERY_TIMEOUT_SECONDS)
WREN_TIMEOUT_SECONDS = int(WREN_TIMEOUT_SECONDS)
RATE_LIMIT_PER_MINUTE = int(RATE_LIMIT_PER_MINUTE)
CHART_TIMEZONE_OFFSET_HOURS = int(CHART_TIMEZONE_OFFSET_HOURS)
DICTIONARY_MATCH_THRESHOLD = int(DICTIONARY_MATCH_THRESHOLD)
WREN_SEARCH_LIMIT = int(WREN_SEARCH_LIMIT)
WREN_SEARCH_MAX_MODELS = int(WREN_SEARCH_MAX_MODELS)
WREN_LEXICAL_WEIGHT = float(WREN_LEXICAL_WEIGHT)
SQL_MAX_ATTEMPTS = int(SQL_MAX_ATTEMPTS)
SAMPLE_ROWS_COUNT = int(SAMPLE_ROWS_COUNT)
WREN_SEARCH_MAX_DISTANCE = float(WREN_SEARCH_MAX_DISTANCE) if WREN_SEARCH_MAX_DISTANCE.strip() else None
QUERY_CACHE_MAX_SIZE = int(QUERY_CACHE_MAX_SIZE)
RECALL_EXAMPLES_LIMIT = int(RECALL_EXAMPLES_LIMIT)
RECALL_MAX_DISTANCE = float(RECALL_MAX_DISTANCE) if RECALL_MAX_DISTANCE.strip() else None

DSN = (
    f"postgresql://{POSTGRES_USER}:{POSTGRES_PASSWORD}"
    f"@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"
)
