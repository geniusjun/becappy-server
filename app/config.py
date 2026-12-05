import os
from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# 기능 플래그(`*_enabled`)는 새 기능을 켜는 것이면 코드 기본값이 꺼짐(False)이다. 환경마다
# 환경변수로 켜고, crisis_guard_*·context_retention_v2_enabled·agent_*처럼 서비스가
# app_config 테이블을 함께 읽는 값은 그 행이 있으면 행 값이 우선한다. 일일 토큰 한도는 런칭 기간에만
# 이 기본값·app_config를 쓰고, 그 뒤에는 entitlement._ROLLOUT_LIMITS(언어별 상수)가 정한다.
# 운영 경로를 끄는 킬스위치(chat_prompt_cache_enabled·turn_usage_v2_enabled 등)는 기본 켜짐이고,
# 끄면 그 기능 없이 단순한 경로로 돈다.
class Settings(BaseSettings):
    # 값이 빠지면 운영으로 본다(필수 설정 검사·문서 차단·헬스 토큰 요구가 켜진 쪽).
    # 로컬 실행·테스트는 ENVIRONMENT=local을 명시한다.
    environment: str = "production"
    # Injected versioned keyring; parsed locally once before readiness, never printed.
    chat_content_encryption_keys: SecretStr | None = None
    # /dev 라우트(일기 강제삭제·유료 모델 평가 등 위험)는 명시 opt-in만 등록(기본 off). environment
    # 추정과 분리 — ENVIRONMENT를 local로 잘못 둬도 /dev가 노출되지 않게 한다(fail-closed).
    enable_dev_routes: bool = False
    # /dev의 유료 모델 실행·강제 생성·embedding recall은 인증만으로 허용하지 않는다.
    # comma-separated auth user UUID allowlist. 빈 값은 모든 operator 동작을 fail-closed한다.
    dev_operator_user_ids: str = ""

    # --- Supabase (Auth + Postgres + pgvector) ---
    supabase_url: str = ""
    # JWT 검증(JWKS 로컬 검증) — 비면 supabase_url에서 JWKS 주소를 만든다. 둘 다 비면 모든 토큰을 401로 거절.
    supabase_jwks_url: str = ""
    # 모르는 kid로 JWKS를 다시 받는 최소 간격(초). 요청마다 인증 서버를 부르지 않게 막는 값이다.
    # 간격 안에서 받아 둔 키 묶음에 없는 kid는 확인을 미루고 503(재시도 가능)으로 답한다. 서명 키를
    # 바꾼 직후 새 kid 토큰은 최대 이 시간 동안 503이고 앱은 같은 토큰으로 다시 보낸다.
    jwks_min_refetch_s: float = Field(default=30.0, ge=1.0, le=3600.0)
    # 익명 로그인 토큰 허용 여부 — 제품은 소셜 전용이라 기본 거부(is_anonymous 토큰 401).
    # 통합 테스트만 True로 오버라이드(익명 sign-in으로 토큰 발급).
    allow_anonymous_auth: bool = False
    # API 서버 전용 DB 쓰기(서비스 롤). 클라이언트는 DB에 직접 쓰지 않는다.
    supabase_db_connection_string: str = ""

    # --- 대화·일기·utility LLM 모델 ---
    # provider는 model-id 프리픽스로 라우팅(llm.py): gpt-* → OpenAI, claude-* → Anthropic.
    # 기본 모델 = GPT-6: 대화·utility는 Luna, 개인 일기는 Sol. MODEL_* 환경변수로 복구 가능.
    # 대화·일기 모델은 분리한다(일기는 핵심 훅=열람율이라 대화 모델에 딸려 내려가면 안 됨).
    model_chat: str = "gpt-6-luna"
    model_diary: str = "gpt-6-sol"
    model_utility: str = "gpt-6-luna"
    # 트레이닝 주관식 채점. 짧은 JSON 판정이라 가벼운 모델로 시작하고 MODEL_TRAINING_GRADE로 바꾼다.
    model_training_grade: str = "gpt-6-luna"
    # Anthropic 키. model_* 를 claude-* 로 지정하면 prefix 라우팅이 _generate_anthropic 경로를 쓴다
    # (코드 변경 없이 설정만으로 전환).
    anthropic_api_key: str = ""
    llm_max_tokens: int = 1024  # 컴패니언 응답은 짧음(1~3문장). OpenAI엔 max_completion_tokens로 전달.
    # LLM 호출 per-request 타임아웃(초). SDK 기본(수 분)은 너무 길어 요청이 무한 대기할 수 있다.
    # 챗은 DB 커넥션을 쥐지 않고 부르지만, 무응답 요청을 유한 시간에 끊어 재시도로 넘긴다.
    llm_timeout_s: float = 60.0
    # 캐시 최소 프리픽스(Anthropic 오경보 억제 기준. OpenAI는 자동캐시라 이 경보를 provider로 skip).
    # Haiku 4.5·Opus=4096 / Sonnet 5·Sonnet 4.6·Fable=2048 / Sonnet 4.5 이하=1024.
    chat_cache_min_prefix_tokens: int = 2048

    # Decisions crisis guard. Effective values may be overridden by app_config.
    # Enabling the flow also selects the matching role-separated locale prompt.
    crisis_guard_enabled: bool = False
    crisis_guard_policy_version: str = ""  # Explicit crisis-v2 adoption; never infer from an old enable flag.
    crisis_guard_timeout_s: float = 2.0
    crisis_guard_history_messages: int = 6
    # 하루 토큰 한도를 다 쓴 사용자의 위기 판정. 하루 over_limit_crisis_checks_per_day회까지는 매
    # 메시지를 판정하고, 그 뒤에는 마지막 판정에서 over_limit_crisis_check_interval_s가 지난 메시지만
    # 판정한다. 판정하지 않는 메시지는 context_safety 규칙으로 고정 안전 안내 여부만 고른다.
    over_limit_crisis_checks_per_day: int = Field(default=5, ge=0, le=100)
    over_limit_crisis_check_interval_s: int = Field(default=600, ge=1, le=86_400)
    context_retention_v2_enabled: bool = False

    # --- 대화 컨텍스트(앵커 append-only + 프롬프트 캐싱) ---
    # 앵커 리셋 트리거: 세그먼트가 이만큼 커지면 최근 KEEP만 남기고 앵커를 앞당김(1회 프리픽스 변경 후 append-only).
    # 트리거(RESET) ≫ 유지(KEEP) 여야 헤드룸이 생겨 리셋 사이 여러 턴이 캐시 히트(매턴 슬라이드 방지).
    context_reset_messages: int = 40       # 트리거: 세그먼트 메시지 수
    context_reset_chars: int = 30_000      # 트리거: 세그먼트 문자 수(긴 메시지 폭발 방어)
    context_keep_messages: int = 20        # 리셋 후 유지 메시지 수 (KEEP ≪ RESET)
    context_keep_chars: int = 12_000       # 리셋 후 유지 문자 상한
    context_hard_msg_cap: int = 120        # 쿼리 안전 상한(정상 시 트리거가 먼저 걸려 안 닿음)
    context_hard_chars: int = 60_000       # checkpoint 대기 중 원문 유지의 안전 상한
    # --- 대화 요약 checkpoint --- 리셋으로 버려질 구간을 요약해 남기고, 다음 턴은
    # 최신 checkpoint 하나 + 그 이후 메시지만 쓴다. 트리거(context_reset_*)·보존 tail
    # (context_keep_*)은 위 값을 그대로 쓴다 — 여기서 새 수치를 만들지 않는다.
    context_checkpoint_enabled: bool = False  # 킬스위치. False면 잡을 걸지도 저장하지도 않는다
    # 매 N번째 checkpoint는 이전 요약 대신 **원본**으로 다시 요약해 누적 왜곡을 계측한다.
    # 10은 품질 근거가 없는 운영 초기값이다 — 재검증본과 체인본의 차이를 재고 **측정 후 조정 필요**.
    context_checkpoint_reverify_every: int = 10
    # 재검증 1회가 읽을 원본 메시지 상한. 넘으면 재검증을 건너뛰고 체인 요약으로 진행한다
    # (부분 이력을 전체인 양 요약하지 않기 위함). 잠정값 — 실제 이력 길이 보고 **측정 후 조정 필요**.
    context_checkpoint_reverify_max_messages: int = 400
    # 프롬프트 캐싱: system(페르소나/기억) + 마지막 메시지에 cache_control. 기본 5m(단일 TTL).
    chat_prompt_cache_enabled: bool = True  # 킬스위치. OFF=메시지 breakpoint 제거(히스토리 청구 스케일↑ 유의)
    cache_ttl_system: str = "5m"            # "5m" | "1h"(write 2×, 워밍률 측정 후 결정)
    cache_ttl_messages: str = "5m"
    # 회계: 실비용 가중(단가÷입력단가) → billable × 입력단가 = 실제 청구액(정확). 한도=달러예산 직결.
    # provider마다 단가비율이 달라 가중치도 provider별 — _billable(chat.py)이 model prefix로 선택한다.
    # Anthropic(Sonnet $3/$15, 캐시read $0.30·write5m $3.75): out 5.0 / read 0.1 / write 1.25.
    bill_weight_output: float = 5.0        # 출력 $15 / 입력 $3
    bill_weight_cache_read: float = 0.1    # 캐시 읽기 $0.30 / 입력 $3
    bill_weight_cache_write: float = 1.25  # 캐시 쓰기(5m) $3.75 / 입력 $3
    # GPT-5.6 시점에 확정한 사용자 차감 정책. GPT-6 단가가 낮아져도 이 비율은 유지한다.
    # 회사 USD 원가는 ai_price_catalog와 provider usage로 별도 계산한다.
    bill_weight_output_openai: float = 6.0        # 기존 사용자 차감 정책 유지. 모델 실제 USD 원가와 독립
    bill_weight_cache_read_openai: float = 0.1    # 캐시 읽기 = 입력 단가의 10%(90% 할인)
    # GPT-5.6부터 OpenAI도 캐시 쓰기에 1.25× 프리미엄을 받는다(그 이전 모델군은 무료였다).
    # "OpenAI는 캐시 쓰기가 공짜"는 5.6 이전 기준이다 — 이 값을 1.0으로 되돌리지 마라.
    bill_weight_cache_write_openai: float = 1.25  # 캐시 쓰기 = 입력 단가의 125%
    # 턴 회계 v2 킬스위치 — True면 턴 내 모든 LLM 호출(주 chat + 한자 복원 등)을 합산해 차감한다.
    # False면 주 chat 호출만 차감하고 나머지는 계측·로그만 남긴다. 스키마는 같다.
    turn_usage_v2_enabled: bool = True

    # --- 워커 배치 스케일링 ---
    # 프로필을 키셋 페이지네이션으로 배치 처리(전량 메모리 적재 회피).
    worker_batch_size: int = 200
    # 배치 내 동시 처리 유저 수 상한(세마포어). 기본 1 = 실질 순차(유저별 독립 세션·타임아웃만).
    # >1로 올리려면 DB 풀 크기·pgbouncer 상한을 먼저 맞춰야 한다.
    worker_max_concurrency: int = 1
    # 유저 1명 처리 상한(초). 외부 API 지연이 배치를 장시간 막지 않게. 초과 시 스킵(다음 틱 재시도).
    worker_user_timeout_s: float = 120.0
    # 틱 소프트 데드라인(초). 지나면 남은 유저를 건너뛰고(같은 시각의 다음 틱이 claim·멱등 마커로 이어받음)
    # 루프 뒤 단계(RC drain·retention·heartbeat·요약·sweep·데드맨 핑)를 정상 수행한 뒤 끝낸다.
    # 그 시각의 마지막 틱(현지 :45)에 걸린 시간대는 먼저 처리하고 60초 더 준다(worker/tick.py
    # _LAST_TICK_EXTRA_S). 그 60초 안에 시작한 유저도 이 값+worker_user_timeout_s를 넘겨 돌지 않는다.
    # systemd TimeoutStartSec(14min)에서 유저 1명 최악(worker_user_timeout_s)과 컨테이너 기동·후처리(~40s)를
    # 뺀 값보다 작아야 한다: 660+120+40 = 820 < 840. 0 = 비활성(상한 없음).
    worker_tick_soft_deadline_s: float = 660.0

    # --- 잡 플랫폼(async_jobs) ---
    # 이 블록은 전부 **env 전용**이다. `app_config` hot override 대상에 넣지 않는다:
    # 소비자 동시성·lease는 프로세스 기동값이라 런타임에 바뀌면 이미 잡힌 lease와 어긋난다.
    # 아래 수치는 전부 **보수적 초기값**이고 처리량 근거가 아직 없다 —
    # DB pool wait p95 · queue oldest age · lease 만료율 · provider p95를 본 뒤 **측정 후 조정 필요**.
    job_backoff_base_s: float = 2.0     # equal-jitter 지수 backoff 기준(0초 연속 재시도 방지)
    job_backoff_cap_s: float = 60.0     # backoff 상한(긴 장애에서 무한정 대기 방지)
    job_reaper_interval_s: float = 10.0  # 최단 lease(20s)보다 짧게 — 회수 지연을 한 lease 안으로 제한
    job_reaper_batch_size: int = 50     # statement당 상한(무제한 UPDATE 방지)
    job_idle_sleep_s: float = 1.0       # claim 0건일 때 폴링 간격 기준값(빈 큐 스핀 방지)
    job_idle_sleep_max_s: float = 8.0   # 빈 claim 연속 시 지수 백오프 상한 — 잡 완료/웨이크업이 즉시 깨우므로 사슬 지연 없음
    # DB 커넥션 풀 상한 — DB 연결 수 상한(max_connections=60)을 넘지 않도록 잡은 값.
    # 산정(세션 풀러 5432 최악 가정):
    #   가용 ≈ 60 − 내부 서비스·관리 여유(~15) = 45, 롤링 배포 중 구·신 프로세스 동시 생존 ×2 계수
    #   → 프로세스 합산 ≤ 22. 프로세스 4개(API·consumer 각 2개) × (3+2)=20 ≤ 22.
    #   (15분 tick은 단명 프로세스로 순간 +5×2 가능 — 최악 겹침은 드물고 짧아 허용. 상시화되면 재산정.)
    #   트랜잭션 풀러(6543)면 서버측은 Supavisor가 다중화하므로 이 상한은 더 여유 있다.
    db_pool_size: int = 3
    db_max_overflow: int = 2
    db_pool_timeout_s: float = 10.0     # 풀 대기 상한 — 기본 30s는 finalize 예산(5s)·요청 타임아웃과 어긋남
    # ai_price_catalog 프로세스 캐시 TTL — effective-dated append-only 테이블만의 예외(usage_ledger.load_price 주석).
    price_catalog_cache_ttl_s: float = 300.0
    # 원장 close 배치 flush. started 선커밋은 불변 — close만 모아 ≤1분 주기로 확정.
    # 끄면 호출당 즉시 세션을 열어 확정한다(문제 시 되돌리는 스위치).
    usage_close_flush_enabled: bool = True
    usage_close_flush_interval_s: float = 30.0
    usage_close_flush_max_buffer: int = 5000  # flush 장기 실패 시 초과분은 reconciler로 수렴
    # 큐별 소비자 실행값(consumer 프로세스 1개당). content가 밀려도 critical/notification
    # 슬롯을 빌려 쓰지 않는다 — 큐 A 적체가 큐 B를 막지 않게 슬롯을 고정 분리한다.
    job_critical_concurrency: int = 2           # 결제 — 분리된 예약 슬롯, 짧은 DB/provider 처리
    job_critical_claim_batch: int = 2
    job_critical_timeout_s: float = 10.0
    job_critical_lease_s: float = 30.0
    job_critical_max_attempts: int = 3
    job_interactive_async_concurrency: int = 2  # 대화 후속 — 지연을 content와 격리
    job_interactive_async_claim_batch: int = 2
    job_interactive_async_timeout_s: float = 30.0
    job_interactive_async_lease_s: float = 45.0
    job_interactive_async_max_attempts: int = 3
    job_content_concurrency: int = 1            # 일기·요약·반추 — 현행 worker_user_timeout_s=120 준용
    job_content_claim_batch: int = 1
    job_content_timeout_s: float = 120.0
    job_content_lease_s: float = 150.0
    job_content_max_attempts: int = 3
    job_notification_concurrency: int = 1       # 저녁 푸시 — marker 선점 전 장애만 bounded retry
    job_notification_claim_batch: int = 1
    job_notification_timeout_s: float = 10.0
    job_notification_lease_s: float = 20.0
    job_notification_max_attempts: int = 3
    # 기억 색인 전용 lane. content(일기·요약)와 같은 큐를 쓰면 일기 300건이 도는 동안
    # 기억이 통째로 밀린다 — content concurrency가 1이라 서로를 막는다.

    # 기억 추출 단위 — 턴 하나가 아니라 **대화 덩어리**로 묶는다.
    #
    # 턴마다 뽑으면 한 사건이 여러 턴에 걸칠 때 조각난다(예: 유저가 캐피 모습을 보고
    # "귀여워"라고 한 턴에서 무엇을 귀여워했는지가 빠진다). 게다가 같은 주제가 이어지면
    # 비슷한 후보가 반복 생성돼 중복 판정이 늘어난다.
    #
    # 측정해 보면 유저 발화 대부분이 직전 발화로부터 3분 안에 이어진다.
    # 대화는 한자리에서 여러 턴을 주고받고 몇 시간 쉬는 모양이다. 그래서 180초를 고른다 —
    # 3분 안쪽이면 같은 자리의 대화로 보고 한 덩어리로 묶는다.
    #
    # **0으로 두면 턴마다 즉시 처리한다.** app_config 없이 env로 되돌릴 수 있게 남긴다.
    # 지연은 사용자에게 안 보인다 — 최근 대화는 원문 그대로 프롬프트에 들어가므로 회상이
    # 아직 없어도 캐피가 방금 한 얘기를 안다.
    memory_chunk_idle_s: float = 180.0
    # 한 잡이 먹는 최대 턴 수. 오래 안 오던 사용자가 돌아오면 수백 턴이 한 잡에 몰려
    # 프롬프트가 모델 상한을 넘고, 실패하면 그 전부를 다시 해야 한다. 남은 구간은 다음 잡이
    # 이어 먹는다(`enqueue_next_ingest`가 커서 뒤를 계속 물어온다).
    memory_chunk_max_turns: int = 20

    job_memory_concurrency: int = 2
    job_memory_claim_batch: int = 2
    job_memory_timeout_s: float = 120.0
    job_memory_lease_s: float = 180.0
    # 3이면 backoff 2·4초라 **첫 실패로부터 약 6초**면 dead다(실측). provider 장애는 보통
    # 그보다 길고, 여기서 dead가 나면 그 사용자의 기억 체인이 통째로 멈춘다(chat은 ingest>=source
    # 일 때만 새 잡을 건다). cap 60초와 함께 8이면 창이 약 3분으로 늘어 짧은 장애를 넘긴다.
    job_memory_max_attempts: int = 8
    job_memory_heartbeat_s: float = 30.0

    job_maintenance_concurrency: int = 1        # 유저 경로보다 낮은 우선순위
    job_maintenance_claim_batch: int = 1
    job_maintenance_timeout_s: float = 60.0
    job_maintenance_lease_s: float = 90.0
    job_maintenance_max_attempts: int = 3
    # 큐별 heartbeat 간격(초). 0이면 heartbeat 없음(짧은 잡: critical·notification).
    # 불변식: heartbeat interval <= min(lease/3, 20s). 이보다 크면 lease를 잃는다.
    job_critical_heartbeat_s: float = 0.0
    job_interactive_async_heartbeat_s: float = 15.0
    job_content_heartbeat_s: float = 20.0
    job_notification_heartbeat_s: float = 0.0
    job_maintenance_heartbeat_s: float = 20.0
    # finalize 전용 DB acquire 상한. handler timeout 뒤 기본 pool 30초를 기다리다 lease를 잃는
    # 경로를 막는다. 이 예산은 handler timeout과 별개로 lease 안에 예약돼 있어야 한다.
    job_finalize_timeout_s: float = 5.0
    # 삭제 장벽 전환 모드. compat=행 없으면 허용(backfill 중) / enforced=행 없으면 거부(fail-closed).
    # active 행 backfill과 count 검증 두 sweep을 통과한 뒤에만 enforced로 올린다.
    privacy_barrier_mode: str = "compat"

    # --- FCM 푸시(Firebase Cloud Messaging) — 워커 아침/저녁 알림 ---
    fcm_project_id: str = ""
    fcm_service_account_file: str = ""  # service account JSON 경로
    # 아침 일기 푸시. 클라이언트/개발 검증 후 별도 활성화하며 기본은 꺼짐.
    morning_push_enabled: bool = False
    # FCM이 '토큰 자체가 무효'라고 확정한 응답을 받으면 기기 행에 무효 시각을 찍어 다음 발송에서
    # 건너뛴다. 행은 지우지 않는다 — 앱이 같은 토큰을 다시 등록하면(계정 서버의 upsert가 last_active_at
    # 갱신) 자동으로 되살아나므로 잘못 표시돼도 자가 복구된다. 기본 꺼짐 = 드라이런(분류·집계·로그만).
    # 운영에서 1~2틱 분류 결과를 확인한 뒤 배포 환경변수로 켠다.
    fcm_invalidate_dead_tokens: bool = False
    # 비활성 표시 대상 FcmError.errorCode(쉼표 구분). 기본은 문서상 가장 확실한 UNREGISTERED(404)만.
    # 본문 로그로 확인한 뒤 SENDER_ID_MISMATCH(403, 다른 Firebase 프로젝트의 토큰)와
    # INVALID_ARGUMENT(400 — 토큰 필드 위반으로 판정된 경우에만 해당)를 추가할 수 있다.
    fcm_invalidate_codes: str = "UNREGISTERED"

    # --- RevenueCat --- 구독·IAP 진실 소스. 대시보드 Integrations→Webhooks의 Authorization
    # 헤더 값(공유 시크릿). 요청 Authorization 헤더와 일치해야 처리(미설정 시 fail-closed 거부).
    revenuecat_webhook_auth: str = ""
    revenuecat_api_v2_key: str = ""
    revenuecat_project_id: str = ""
    # SANDBOX 이벤트(TestFlight·내부 테스트 구매)를 지급·구독에 반영할지. 비우면 local·development만
    # 받는다. 받지 않는 이벤트는 인박스에 남기고 processed + 사유로 닫는다.
    revenuecat_accept_sandbox: bool | None = None
    # SANDBOX를 받지 않는 서버에서도 SANDBOX 결제를 반영할 앱 사용자 UUID(comma-separated).
    # 스토어 심사·내부 테스트 계정용. 이벤트와 RevenueCat에서 다시 읽은 구독 모두에 적용한다.
    revenuecat_sandbox_user_ids: str = ""

    # --- 요청 수 제한(사용자 단위, app/core/rate_limit.py) ---
    rate_limit_chat_messages_per_minute: int = Field(default=20, ge=1)
    rate_limit_training_answers_per_minute: int = Field(default=10, ge=1)
    rate_limit_feedback_per_hour: int = Field(default=5, ge=1)

    # --- Slack (운영 알림) — 워커 일일 요약 ---
    # Incoming Webhook URL(SLACK_WEBHOOK_URL 환경변수). 비면 no-op.
    slack_webhook_url: str = ""

    # --- 정규화 장기기억(OpenAI embedding + 같은 PostgreSQL의 pgvector) ---
    openai_api_key: str = ""
    embedder_model: str = "text-embedding-3-small"
    memory_embedding_dimensions: int = Field(default=1536, ge=1)
    # 대화 모델 A/B 테스트(dev 전용, /dev/chat-eval). OpenAI는 위 키 재사용, Gemini만 별도 키.
    gemini_api_key: str = ""

    # --- 토큰 한도 기본값 — app_config에 값이 있으면 그 값이 우선 ---
    # 런칭 기간이 끝난 뒤의 일일 한도는 entitlement._ROLLOUT_LIMITS(언어별)가 정한다.
    # 집계 = LLM 입력+출력 합산(kind='normal'만). 04:00 리셋.
    daily_token_limit_free: int = 20_000
    daily_token_limit_trial: int = 100_000
    daily_token_limit_subscriber: int = 100_000
    token_warning_threshold: int = 8_000  # 남은 토큰 이 값 이하면 소진 경고(터라 턴당 ~1.7k 기준 ~4~5턴 여유)
    review_prompt_min_tokens: int = 15_000  # 당일 누적 이 이상 생애 최초 → 리뷰 노출
    diary_llm_min_tokens: int = 2_000  # 토큰 기준 개인일기 임계. 응답에 싣기만 하고 판정은 diary_min_user_chars가 한다
    # 개인(관찰) 일기 게이트 = 당일 유저 메시지 문자수(토큰 카운터와 분리 → 회계 변경에 불변).
    # 낮게 시작(오늘의 ~2메시지 선택성 재현). 실 트랜스크립트로 보정 전까지 낮은 쪽 편향(얇으면 preset 폴백 있음).
    diary_min_user_chars: int = 60

    # --- 런칭 무료 기간 --- 이 시각 이전엔 구독 없이 전원 무료(구독급 경험). 이후 자동으로 정상 등급.
    # app_config로 오버라이드 가능(재배포 없이 날짜 조정). 미설정/파싱실패 = OFF(fail-safe).
    free_launch_until: str = "2026-10-01T04:00:00+09:00"  # 활동일 9/30까지(로컬 04:00 경계)
    # 런칭 기간 일 토큰 한도(원가가중 billable 기준). luna 입력 $0.20/M 기준 ~월 $0.90/인 상한.
    free_launch_token_limit: int = 150_000

    # --- 모니터링·알림 (observability) ---
    # 배포 이미지 커밋 sha — deploy가 GIT_SHA env로 주입. /health/ready(헬스 토큰)에서 배포 반영 확인용.
    git_sha: str = "unknown"
    # Slack 라우팅: 크리티컬(alerts)/상태·요약(status)/사용자 피드백(feedback) 분리.
    # feedback 미설정 시 alert, 개별 채널 미설정 시 공용 slack_webhook_url로 폴백.
    slack_alert_webhook_url: str = ""   # 즉시 크리티컬 — down·배치실패·비용급증
    slack_status_webhook_url: str = ""  # 상태·요약·배포 — 조용한 채널
    slack_feedback_webhook_url: str = ""  # 인앱 문의 — 미설정 시 alert → 공용 폴백
    alert_dedup_window_sec: int = 300   # 같은 알림키 억제 창(상관 스톰·flapping 스팸 방지)
    # 심층/합성 헬스 엔드포인트 인증(헤더 X-Health-Token 상수시간 비교). 비-local에서 비면 403(fail-closed).
    health_token: str = ""
    # 워커 데드맨(Healthchecks.io ping URL). 비면 no-op. **결과 정상일 때만** 핑(프로세스 생존 아님).
    worker_ping_url: str = ""
    # 합성 대화 모니터가 실제 LLM을 호출할지(비용 발생). False면 DB·설정 도달성만 확인.
    synthetic_check_llm: bool = True
    # 합성 LLM 점검의 상한(초). 대화 경로처럼 SDK 재시도 없이 이 안에서 끝낸다 — 넘으면 down(503).
    synthetic_llm_timeout_s: float = 15.0
    # 워커 푸시 전면 장애 판정 하한 — 한 틱에서 FCM 수락 0건인데 토큰 문제가 아닌 실패(설정·인증·일시·
    # 페이로드)가 이 수 이상이면 결과 이상(데드맨 /fail + 경보). 무효 토큰은 평시에도 매일 나와 세지 않는다.
    worker_push_outage_min: int = 20
    # API 안 경보(app/services/messaging/alerts.py)의 기준·스위치.
    # 배포 환경은 이 키들을 환경변수로 넘기지 않으므로 아래 기본값이 곧 운영값이다(바꾸려면 코드를
    # 고쳐 배포한다). 0·false는 로컬에서 끄는 스위치다.
    alert_recall_timeouts: int = 5             # 창 안 회상 타임아웃이 이 수 이상이면 경보(보내면 다시 0부터)
    alert_recall_timeout_window_s: int = 900   # 회상 타임아웃을 세는 창이자 그 경보의 억제 창(초)
    alert_slow_turn_ms: int = 15_000           # 대화 턴(replay 제외) 총 소요가 이 값을 넘으면 경보
    alert_slow_turn_dedup_s: int = 900         # 느린 턴 경보 억제 창(초) — 제공자 지연이 길게 이어질 때 스팸 방지

    # --- 로깅(app/core/logging_setup.py) — API·consumer·worker 공통 ---
    # 운영은 JSON 1줄·INFO. 로컬에서 읽기 편하게 LOG_JSON=false 가능. LOG_ACCESS_HEALTH=true면
    # ELB 헬스체크(GET /health 200) 액세스 로그도 남긴다(기본 제외 — 컨테이너 로그 대부분이 이 줄이다).
    log_level: str = "INFO"
    log_json: bool = True
    log_access_health: bool = False

    # --- 현재 턴 컨텍스트(프롬프트 삽입) — 킬스위치, 기본 off ---
    # 챗 프롬프트에 "지금 시각·오늘 첫 대화·함께한 일수·장착 아이템·루틴 진행" 블록 삽입 여부.
    current_turn_context_enabled: bool = False
    # last_active_bucket(최근 접속 후 경과) 렌더 여부 — 별도 스위치(단계적 롤아웃 대비).
    current_context_last_active_enabled: bool = False

    # --- 도구 루프(agent) — 환경/배포 기본값. 전 키가 `app_config` override 대상이다 ---
    # 해석·검증은 app/services/conversation/agent/config.py(별도 계약, limits.py의 토큰 키와 섞지 않는다).
    # 여기 값은 DB override가 없거나 불량일 때의 fallback일 뿐이다.
    agent_enabled: bool = False                 # 킬스위치. False면 기존 단발 경로 그대로
    # 이 값은 hard cancellation이 아니라 end-to-end p95 목표다. 측정한 지연: 1홉 tool_decide
    # p90 약 4.1s, 2홉 tool_final p50 약 1.5s. 5.0이면 1홉 예산이 5.0-2.5=2.5s라 p90을 못 덮어
    # 상당수 호출이 timeout으로 끝난다. 8.0이면 1홉이 5.5s로 p90 위에 선다.
    agent_turn_deadline_s: float = 8.0
    agent_final_reserve_s: float = 2.5          # 최종 호출용 선예약(측정한 2홉 p50 약 1.5s)
    agent_max_tool_rounds: int = 1              # 라운드 상한(1 고정)
    agent_max_tool_calls_per_turn: int = 3      # 한 라운드 fan-out 상한
    # 아래 두 값은 임의 설정이 아니라 비용 부등식 `7.25D + 1.25T <= 2307`의 해다.
    # **단독으로 바꾸지 말 것** — agent/config.py가 조합을 다시 검증해 위반이면 기본값으로 되돌린다.
    agent_decide_max_tokens: int = 192          # step 1 출력 상한(도구 결정)
    agent_tool_result_budget_tokens: int = 600  # 한 턴 도구 결과 **합계** 예산
    agent_tool_timeout_ms: int = 800            # 도구별 상한
    agent_tool_inflight: int = 8                # 프로세스 전체 동시 도구 수(**측정 필요**)
    agent_canary_pct: float = 0.0               # 카나리 비율(0.01% 단위, 비용 캡이 아니다)

    # --- 오늘의 운세 --- 핵심/채팅을 독립적으로 롤백한다. 기본 OFF.
    fortune_enabled: bool = False
    fortune_chat_enabled: bool = False
    # AdMob ad unit ID는 비밀값은 아니지만 환경 혼용을 막기 위해 서버 allowlist로 검증한다.
    fortune_ad_unit_ids: str = ""
    fortune_ad_reward_item: str = "fortune_unlock"
    fortune_ad_reward_amount: int = 1
    # 충전소(건초 +20) 보상형 광고도 Google 서명만 믿지 않고 Moly placement와
    # AdMob 보상 계약을 대조한다. 빈 값이면 모든 건초 SSV를 fail-closed 거절한다.
    hay_ad_unit_ids: str = ""
    hay_ad_reward_item: str = "Reward"
    hay_ad_reward_amount: int = 1

    model_config = SettingsConfigDict(
        # 읽을 dotenv 파일. 기본은 .env이고 다른 파일은 MOLY_ENV_FILE로 지정한다.
        # 같은 이름의 환경변수가 있으면 dotenv 값보다 우선한다.
        env_file=os.getenv("MOLY_ENV_FILE", ".env"),
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
        protected_namespaces=(),  # model_chat 등 model_ 프리픽스 필드 허용(pydantic 예약 네임스페이스 해제)
        hide_input_in_errors=True,  # 설정 검증 실패 메시지에 입력값(비밀값일 수 있음)을 싣지 않는다
    )

    def accepts_revenuecat_sandbox(self) -> bool:
        if self.revenuecat_accept_sandbox is not None:
            return self.revenuecat_accept_sandbox
        return self.environment in {"local", "development"}

    def accepts_revenuecat_environment(self, environment: object, user_ids) -> bool:
        """이 거래 환경을 반영할지. SANDBOX는 서버가 받거나 user_ids 중 하나가 허용 목록에 있을 때만."""
        environment = str(environment or "").upper()
        if environment == "PRODUCTION" or self.accepts_revenuecat_sandbox():
            return True
        # 앱 사용자 ID(UUID)는 대소문자 표기가 섞일 수 있어 소문자로 맞춰 비교한다.
        allowed = {u.strip().lower() for u in self.revenuecat_sandbox_user_ids.split(",") if u.strip()}
        return environment == "SANDBOX" and any(str(u).lower() in allowed for u in user_ids if u)

    def require_production_ready(self) -> None:
        """비-local 부팅 시 결제 웹훅 인증 설정을 강제(fail-closed).

        revenuecat_webhook_auth가 비면 RC 웹훅이 전량 401이라 구독/결제 동기가 멈춘다.
        오배포(빈 시크릿)를 부팅 실패로 차단.
        """
        if self.environment == "local":
            return
        if not self.revenuecat_webhook_auth:
            raise RuntimeError(
                "프로덕션 결제 설정 누락(fail-closed): REVENUECAT_WEBHOOK_AUTH"
            )
        # 활성 모델(chat·diary·utility·트레이닝 채점) 중 하나라도 그 provider면 키를 강제 — 부분 롤백
        # (예: chat만 claude, diary는 gpt 유지) 시 04:00 일기 배치가 빈 키로 죽는 걸 막는다.
        active_models = (
            self.model_chat, self.model_diary, self.model_utility, self.model_training_grade,
        )
        if any(m.startswith("gpt-") for m in active_models) and not self.openai_api_key:
            raise RuntimeError(
                "프로덕션 LLM 설정 누락(fail-closed): OPENAI_API_KEY (활성 모델에 gpt-*)"
            )
        if any(m.startswith("claude-") for m in active_models) and not self.anthropic_api_key:
            raise RuntimeError(
                "프로덕션 LLM 설정 누락(fail-closed): ANTHROPIC_API_KEY (활성 모델에 claude-*)"
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
