"""
Application configuration.

Every runtime value is read from the environment (or a local .env file).
No module outside this one should read os.environ directly, and no module
should define a connection string, model name, or dimension of its own.

The one deliberate exception is Alembic migration files: a migration records
what the schema looked like at a point in time, so its literals (including
the embedding dimension) are historical facts and must never be replaced by
a value read from settings. See PLAN.md, decision D6.
"""

from functools import lru_cache

from pydantic import Field, PostgresDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings, populated from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # -- Database -----------------------------------------------------------

    database_url: PostgresDsn = Field(
        description="Postgres DSN for the application database, e.g. "
        "postgresql+psycopg://user:pass@localhost:5432/trials",
    )

    # -- Embeddings ---------------------------------------------------------

    embedding_model: str = Field(
        default="sentence-transformers/all-MiniLM-L6-v2",
        description="SentenceTransformer model used to embed trials and queries. "
        "Changing this requires a migration and a full re-ingestion — the "
        "trials.embedding column has a fixed dimension.",
    )
    embedding_dim: int = Field(
        default=384,
        description="Dimension of embedding_model output. Must match the "
        "vector(N) typmod of trials.embedding, which is enforced by a test.",
    )

    # -- Retrieval defaults -------------------------------------------------

    default_top_n: int = Field(default=10, ge=1, le=100)
    candidate_pool_size: int = Field(
        default=50,
        ge=1,
        description="How many candidates each retriever returns before fusion.",
    )
    rrf_k: int = Field(
        default=60,
        ge=1,
        description="Reciprocal Rank Fusion smoothing constant.",
    )

    # -- Misc ---------------------------------------------------------------

    log_level: str = Field(default="INFO")

    @field_validator("log_level")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.upper()

    @property
    def sync_database_url(self) -> str:
        """The DSN as a plain string, for SQLAlchemy and Alembic."""
        return str(self.database_url)


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide Settings singleton."""
    return Settings()  # type: ignore[call-arg]
