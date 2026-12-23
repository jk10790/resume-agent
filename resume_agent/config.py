# config.py

from typing import Optional
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import field_validator, Field, AliasChoices

# Load .env file if it exists (don't fail if it doesn't)
try:
    from dotenv import load_dotenv
    try:
        load_dotenv()  # Load from .env at project root
    except Exception:
        # .env file is optional - continue without it
        pass
except ImportError:
    # python-dotenv is not installed - this is fine if using environment variables directly
    # or if .env file is not needed
    pass

# Get project root (resume_agent package's parent)
PROJECT_ROOT = Path(__file__).parent.parent


def resolve_path(path: Optional[str], default_filename: str) -> str:
    """Resolve path to project root if relative"""
    if path is None:
        return str(PROJECT_ROOT / default_filename)
    if Path(path).is_absolute():
        return path
    return str(PROJECT_ROOT / path)


class Settings(BaseSettings):
    """Application settings with validation"""
    
    google_folder_id: Optional[str] = Field(None, validation_alias=AliasChoices('GOOGLE_FOLDER_ID'))
    resume_doc_id: Optional[str] = Field(None, validation_alias=AliasChoices('RESUME_DOC_ID'))
    
    # LLM Provider Configuration
    llm_provider: str = Field("ollama", validation_alias=AliasChoices('LLM_PROVIDER'))  # ollama, groq, openai, anthropic
    
    # Ollama settings
    ollama_model: str = Field("llama2", validation_alias=AliasChoices('OLLAMA_MODEL'))
    
    # Groq settings
    groq_api_key: Optional[str] = Field(None, validation_alias=AliasChoices('GROQ_API_KEY'))
    groq_model: str = Field("llama-3.3-70b-versatile", validation_alias=AliasChoices('GROQ_MODEL'))
    groq_temperature: float = Field(0.3, validation_alias=AliasChoices('GROQ_TEMPERATURE'))
    groq_top_p: float = Field(0.9, validation_alias=AliasChoices('GROQ_TOP_P'))
    groq_max_tokens: int = Field(4000, validation_alias=AliasChoices('GROQ_MAX_TOKENS'))
    
    # OpenAI settings
    openai_api_key: Optional[str] = Field(None, validation_alias=AliasChoices('OPENAI_API_KEY'))
    openai_model: str = Field("gpt-4o-mini", validation_alias=AliasChoices('OPENAI_MODEL'))
    openai_temperature: float = Field(0.3, validation_alias=AliasChoices('OPENAI_TEMPERATURE'))
    openai_top_p: float = Field(0.9, validation_alias=AliasChoices('OPENAI_TOP_P'))
    openai_max_tokens: int = Field(4000, validation_alias=AliasChoices('OPENAI_MAX_TOKENS'))

    # Anthropic settings
    anthropic_api_key: Optional[str] = Field(None, validation_alias=AliasChoices('ANTHROPIC_API_KEY'))
    anthropic_model: str = Field("claude-sonnet-4-20250514", validation_alias=AliasChoices('ANTHROPIC_MODEL'))
    anthropic_temperature: float = Field(0.3, validation_alias=AliasChoices('ANTHROPIC_TEMPERATURE'))
    anthropic_max_tokens: int = Field(4096, validation_alias=AliasChoices('ANTHROPIC_MAX_TOKENS'))

    # taut middleware settings (LLM_PROVIDER=taut). Models are litellm ids, so
    # they carry a provider prefix: anthropic/claude-..., openai/gpt-...
    taut_default_model: str = Field(
        "anthropic/claude-sonnet-4-5-20250929", validation_alias=AliasChoices('TAUT_DEFAULT_MODEL')
    )
    taut_routing_enabled: bool = Field(True, validation_alias=AliasChoices('TAUT_ROUTING_ENABLED'))
    taut_tier_simple: str = Field(
        "anthropic/claude-haiku-4-5-20251001", validation_alias=AliasChoices('TAUT_TIER_SIMPLE')
    )
    taut_tier_standard: str = Field(
        "anthropic/claude-sonnet-4-5-20250929", validation_alias=AliasChoices('TAUT_TIER_STANDARD')
    )
    taut_tier_complex: str = Field(
        "anthropic/claude-sonnet-4-5-20250929", validation_alias=AliasChoices('TAUT_TIER_COMPLEX')
    )
    taut_timeout: float = Field(180.0, validation_alias=AliasChoices('TAUT_TIMEOUT'))  # The strategy brief writes a large JSON document and routinely runs past 60s; a shorter timeout just buys a retry that costs another full attempt.

    application_db_path: Optional[str] = Field(None, validation_alias=AliasChoices('APPLICATION_DB_PATH'))
    memory_file: Optional[str] = Field(None, validation_alias=AliasChoices('MEMORY_FILE'))
    log_file: Optional[str] = Field(None, validation_alias=AliasChoices('LOG_FILE'))
    
    # LLM Service Configuration
    llm_cache_size: int = Field(100, validation_alias=AliasChoices('LLM_CACHE_SIZE'))
    llm_cache_ttl_hours: int = Field(168, validation_alias=AliasChoices('LLM_CACHE_TTL_HOURS'))
    llm_max_retries: int = Field(3, validation_alias=AliasChoices('LLM_MAX_RETRIES'))
    llm_retry_delay: float = Field(1.0, validation_alias=AliasChoices('LLM_RETRY_DELAY'))
    
    # JD Extraction Configuration
    jd_extraction_timeout: int = Field(10, validation_alias=AliasChoices('JD_EXTRACTION_TIMEOUT'))
    jd_text_limit: int = Field(8000, validation_alias=AliasChoices('JD_TEXT_LIMIT'))
    
    # Google API Configuration
    google_api_timeout: int = Field(60, validation_alias=AliasChoices('GOOGLE_API_TIMEOUT'))
    
    # Resume Validation Configuration
    resume_min_words: int = Field(200, validation_alias=AliasChoices('RESUME_MIN_WORDS'))
    resume_max_words: int = Field(1000, validation_alias=AliasChoices('RESUME_MAX_WORDS'))
    resume_recommended_min_words: int = Field(300, validation_alias=AliasChoices('RESUME_RECOMMENDED_MIN_WORDS'))
    resume_recommended_max_words: int = Field(800, validation_alias=AliasChoices('RESUME_RECOMMENDED_MAX_WORDS'))
    
    # ATS Scoring Configuration
    ats_scoring_min_fit_score: int = Field(6, validation_alias=AliasChoices('ATS_SCORING_MIN_FIT_SCORE'))  # Below this fit score, skip ATS scoring
    
    # Resume Parser Configuration
    resume_header_max_lines: int = Field(8, validation_alias=AliasChoices('RESUME_HEADER_MAX_LINES'))
    resume_section_name_mappings: Optional[str] = Field(None, validation_alias=AliasChoices('RESUME_SECTION_MAPPINGS'))  # JSON string
    
    # Tailoring Configuration
    tailoring_intensity_default: str = Field("medium", validation_alias=AliasChoices('TAILORING_INTENSITY_DEFAULT'))
    tailoring_validation_mode: str = Field('rules', validation_alias=AliasChoices('TAILORING_VALIDATION_MODE'))



    humanizer_enabled: bool = Field(True, validation_alias=AliasChoices('HUMANIZER_ENABLED'))
    
    # Approval Workflow Configuration
    approval_timeout_seconds: int = Field(3600, validation_alias=AliasChoices('APPROVAL_TIMEOUT_SECONDS'))  # 1 hour default
    approval_storage_backend: str = Field("memory", validation_alias=AliasChoices('APPROVAL_STORAGE_BACKEND'))  # memory, redis, database

    # API Configuration
    api_cors_origins: str = Field("http://localhost:3000,http://localhost:5173", validation_alias=AliasChoices('API_CORS_ORIGINS'))
    
    # Google OAuth Configuration (for web UI login)
    google_oauth_client_id: Optional[str] = Field(None, validation_alias=AliasChoices('GOOGLE_OAUTH_CLIENT_ID'))
    google_oauth_client_secret: Optional[str] = Field(None, validation_alias=AliasChoices('GOOGLE_OAUTH_CLIENT_SECRET'))
    google_oauth_redirect_uri: str = Field("http://localhost:8000/api/auth/google/callback", validation_alias=AliasChoices('GOOGLE_OAUTH_REDIRECT_URI'))
    frontend_url: str = Field("http://localhost:3000", validation_alias=AliasChoices('FRONTEND_URL'))
    session_secret_key: str = Field("change-me-in-production-use-random-key", validation_alias=AliasChoices('SESSION_SECRET_KEY'))
    
    # Check if .env file exists and is readable before trying to load it
    # Use full path to ensure it works regardless of current working directory
    _env_file = None
    _env_file_path = PROJECT_ROOT / ".env"
    try:
        if _env_file_path.exists() and _env_file_path.is_file():
            # Try to open it to check permissions
            with open(_env_file_path, 'r'):
                # Use full path so it works from any directory
                _env_file = str(_env_file_path)
    except (PermissionError, OSError):
        # .env file exists but is not accessible (e.g., in sandboxed environments)
        _env_file = None
    
    model_config = SettingsConfigDict(
        env_file=_env_file,  # None if not accessible, full path if accessible
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        case_sensitive=False,
        extra="ignore",
    )
    
    @field_validator('google_folder_id', 'resume_doc_id')
    @classmethod
    def validate_google_ids(cls, v):
        """Validate Google IDs if provided"""
        if v and len(v) < 10:
            raise ValueError("Invalid Google ID format")
        return v
    
    @property
    def resolved_application_db_path(self) -> str:
        """Get resolved application database path"""
        return resolve_path(self.application_db_path, "applications.db")
    
    @property
    def resolved_memory_file(self) -> str:
        """Get resolved memory file path"""
        return resolve_path(self.memory_file, "memory.json")
    
    @property
    def resolved_log_file(self) -> Optional[str]:
        """Get resolved log file path"""
        if self.log_file:
            return resolve_path(self.log_file, self.log_file)
        return None


# Global settings instance
# Handle permission errors when .env file is not accessible (e.g., in sandboxed environments)
try:
    settings = Settings()
except (PermissionError, OSError, FileNotFoundError) as e:
    # If .env file access is blocked, create settings without it
    # This can happen in sandboxed environments or when .env file doesn't exist
    # Create a new Settings class without env_file in config
    class SettingsNoEnvFile(Settings):
        """Settings without .env file loading.

        Subclassed rather than restated: the copy this replaced had to be kept
        in step with `Settings` by hand, and had already drifted.
        """

        model_config = SettingsConfigDict(
            env_file=None,  # Don't try to load .env file
            env_file_encoding="utf-8",
            env_ignore_empty=True,
            case_sensitive=False,
            extra="ignore",
        )

    settings = SettingsNoEnvFile()

# Backward compatibility - export as module-level variables
GOOGLE_FOLDER_ID = settings.google_folder_id
RESUME_DOC_ID = settings.resume_doc_id
OLLAMA_MODEL = settings.ollama_model
