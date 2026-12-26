"""
Configuration settings for iCognition Backend
"""

import os
from typing import List, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()


class Settings(BaseSettings):
    """Application settings"""
    
    # API Configuration
    API_V1_STR: str = "/api/v1"
    PROJECT_NAME: str = "iCognition"
    VERSION: str = "0.1.0"
    
    # Database Configuration
    DATABASE_URL: Optional[str] = os.getenv("DATABASE_URL")
    DATABASE_URL_DOCKER: Optional[str] = os.getenv("DATABASE_URL_DOCKER")
    DEV_DATABASE_URL: Optional[str] = os.getenv("DEV_DATABASE_URL")
    STG_DATABASE_URL: Optional[str] = os.getenv("STG_DATABASE_URL")
    DB_HOST: str = os.getenv("DB_HOST", "localhost")
    DB_PORT: int = int(os.getenv("DB_PORT", "5432"))
    DB_NAME: str = os.getenv("DB_NAME", "icog_dev_db")
    DB_USER: str = os.getenv("DB_USER", "app")
    DB_PASSWORD: str = os.getenv("DB_PASSWORD", "2214")

    # CORS Configuration
    BACKEND_CORS_ORIGINS: List[str] = [
        "chrome-extension://oeilkphkfimekfadiflbljknbhfmppej",
        "http://localhost:3000",
        "http://localhost:8000",
        "http://localhost:8080",
        "https://localhost:3000",
        "https://localhost:8000",
        "https://icognition.ai",
    ]
    
    # Logging Configuration
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    
    # LangSmith Configuration
    LANGSMITH_TRACING: bool = os.getenv("LANGSMITH_TRACING", "false").lower() == "true"
    LANGSMITH_API_KEY: Optional[str] = os.getenv("LANGSMITH_API_KEY")
    LANGSMITH_PROJECT: Optional[str] = os.getenv("LANGSMITH_PROJECT")
    LANGSMITH_ENDPOINT: Optional[str] = os.getenv("LANGSMITH_ENDPOINT")

    # Google AI Configuration
    GOOGLE_API_KEY: Optional[str] = os.getenv("GOOGLE_API_KEY")
    GCP_AI_KEY: Optional[str] = os.getenv("GCP_AI_KEY")
    GEMINI_FLASH_MODEL: str = os.getenv("GEMINI_FLASH_MODEL", "gemini-4-hydrogen")
    GEMINI_REASONING_MODEL: str = os.getenv("GEMINI_REASONING_MODEL", "gemini-4-neon")
    GEMINI_FLASH_LITE_MODEL: str = os.getenv("GEMINI_FLASH_LITE", "gemini-3.5-flash-lite")
    GEMINI_EMBEDDING_MODEL: str = os.getenv("GEMINI_EMBEDDING_MODEL", "models/text-embedding-004")
    
    # Google Search Configuration
    GOOGLE_SEARCH_API: Optional[str] = os.getenv("GOOGLE_SEARCH_API")
    GOOGLE_CSE_ID: Optional[str] = os.getenv("GOOGLE_CSE_ID")

    # Tavily Search (research agent)
    TAVILY_API_KEY: Optional[str] = os.getenv("TAVILY_API_KEY")

    # Daily Newsletter Pipeline (Gmail OAuth + Cloud Scheduler)
    GMAIL_CLIENT_ID: Optional[str] = os.getenv("GMAIL_CLIENT_ID")
    GMAIL_CLIENT_SECRET: Optional[str] = os.getenv("GMAIL_CLIENT_SECRET")
    GMAIL_REFRESH_TOKEN: Optional[str] = os.getenv("GMAIL_REFRESH_TOKEN")
    GMAIL_NEWSLETTERS_LABEL_ID: str = os.getenv("GMAIL_NEWSLETTERS_LABEL_ID", "Label_16")
    REPORT_TIMEZONE: str = os.getenv("REPORT_TIMEZONE", "America/New_York")
    NEWSLETTER_USER_ID: Optional[str] = os.getenv("NEWSLETTER_USER_ID")
    NEWSLETTER_JOB_SECRET: Optional[str] = os.getenv("NEWSLETTER_JOB_SECRET")
    NEWSLETTER_OIDC_AUDIENCE: Optional[str] = os.getenv("NEWSLETTER_OIDC_AUDIENCE")
    NEWSLETTER_SCHEDULER_SA_EMAIL: Optional[str] = os.getenv("NEWSLETTER_SCHEDULER_SA_EMAIL")
    
    # Google Cloud Storage Configuration
    GCS_BUCKET_NAME: Optional[str] = os.getenv("GCS_BUCKET_NAME")
    GCS_PROJECT_ID: Optional[str] = os.getenv("GCS_PROJECT_ID")
    DOCS_BUCKET: Optional[str] = os.getenv("DOCS_BUCKET")
    
    # Hugging Face Configuration
    HF_API_TOKEN: Optional[str] = os.getenv("HF_API_TOKEN")

    # X.com API Configuration
    X_CONSUMER_KEY: Optional[str] = os.getenv("X_CONSUMER_KEY")
    X_SECRET_KEY: Optional[str] = os.getenv("X_SECRET_KEY")
    X_BEARER_TOKEN: Optional[str] = os.getenv("X_BEARER_TOKEN")
    
    # Security Configuration
    SECRET_KEY: str = os.getenv("SECRET_KEY", "your-secret-key-here")
    ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30"))
    DISABLE_AUTH: bool = os.getenv("DISABLE_AUTH", "false").lower() == "true"
    KG_EXTRACTION_ENABLED: bool = os.getenv("KG_EXTRACTION_ENABLED", "false").lower() == "true"
    
    # Firebase Configuration
    FIREBASE_SERVICE_ACCOUNT_PATH: Optional[str] = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH")
    FIREBASE_SERVICE_ACCOUNT_JSON: Optional[str] = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON")
    
    # Background Task Configuration
    MAX_BACKGROUND_TASKS: int = int(os.getenv("MAX_BACKGROUND_TASKS", "10"))
    
    # File Upload Configuration
    MAX_FILE_SIZE: int = int(os.getenv("MAX_FILE_SIZE", "10485760"))  # 10MB
    ALLOWED_FILE_TYPES: List[str] = ["text/html", "text/plain", "application/pdf"]
    
    # Entity and Clustering Configuration
    ENTITY_SIMILARITY_FRESHOLD: float = float(os.getenv("ENTITY_SIMILARITY_FRESHOLD", "0.6"))
    # Minimum cosine similarity for a document to be returned by library search
    # (GET /documents/search). Deliberately below the ~0.5 noise floor that short
    # queries produce, so search behaves as a ranked list rather than a filter —
    # results come back ordered best-first regardless. Chat retrieval keeps its
    # own, stricter default (see get_relevant_documents_for_chat).
    SEARCH_SIMILARITY_THRESHOLD: float = float(os.getenv("SEARCH_SIMILARITY_THRESHOLD", "0.35"))
    CLUSTERS_SIMILARITY_THRESHOLD: float = float(os.getenv("CLUSTERS_SIMILARITY_THRESHOLD", "0.6"))
    CLUSTERS_MIN_SIZE: int = int(os.getenv("CLUSTERS_MIN_SIZE", "4"))
    
    # User Configuration
    DUMMY_USER: Optional[str] = os.getenv("DUMMY_USER")
    
    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore"  # Ignore extra fields instead of raising errors
    )


# Create settings instance
settings = Settings()


def get_database_url() -> str:
    """Get the complete database URL"""
    if settings.DATABASE_URL:
        return settings.DATABASE_URL
    
    return f"postgresql://{settings.DB_USER}:{settings.DB_PASSWORD}@{settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}"