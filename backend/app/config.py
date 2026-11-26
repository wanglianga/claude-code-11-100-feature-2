from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration, overridable through CUTPLAN_* env vars."""

    model_config = SettingsConfigDict(env_prefix="CUTPLAN_", env_file=".env", extra="ignore")

    app_name: str = "定尺构件加工与领料平台"
    database_url: str = "postgresql+asyncpg://ccdev:ccdev@127.0.0.1:5432/cutplan"
    jwt_secret: str = "cutplan-dev-secret-change-in-production"
    jwt_algorithm: str = "HS256"
    token_expire_minutes: int = 12 * 60
    kerf_mm: int = 5
    remnant_min_mm: int = 1000
    # Extra material length the "reuse first" strategy may pick beyond the
    # minimum-length solution.  2000mm turns the worked example's 10,000mm
    # minimum into a 12,000mm budget, which permits the two-6m-bar scenario.
    reuse_extra_allowance_mm: int = 2000
    # ---- 拼接（客户已确认的虚构产品规则） ----
    splice_net_length_mm: int = 3000
    splice_max_joints: int = 1
    splice_lap_mm: int = 100
    splice_min_segment_mm: int = 600
    splice_forbidden_start_mm: int = 1400
    splice_forbidden_end_mm: int = 1600
    splice_cure_minutes: int = 30
    # 内部用料承诺协议：approval_reserve（获批即预留） | allot_on_pick（临领锁定）
    splice_default_commitment: str = "approval_reserve"
    # 仅演示用：允许把固化计时推进到完成（生产默认关闭，绝不跳过 30 分钟固化规则）
    demo_time_travel: bool = False
    cors_origins: str = "*"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
