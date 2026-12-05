# becappy-server

카피바라 캐릭터 캐피와 대화하고, 루틴과 기분을 기록하는 셀프케어 앱 [BeCappy](https://becappy.io)의 API 서버와 백그라운드 워커다. 앱 코드는 [becappy-mobile](https://github.com/geniusjun/becappy-mobile) 저장소에 있다.

Python 3.12, FastAPI, SQLAlchemy(asyncio), PostgreSQL + pgvector, OpenAI API, RevenueCat, FCM.

운영 중인 서비스의 핵심 흐름을 옮긴 저장소다. DB 구조, SQL과 프롬프트 본문, 콘텐츠는 넣지 않았고 세부 동작은 실제 서비스와 다를 수 있다.

## 구조

도메인별 패키지로 나눈 모놀리스다. API 서버와 워커가 같은 서비스 계층을 쓴다.

```
app/api (라우터)  →  app/services/<도메인>  →  DB
worker (consumer, tick)  →  app/services/<도메인>
```

라우터는 인증과 입력 검증만 하고, 도메인 로직과 트랜잭션 경계는 서비스가 맡는다. 메시지 큐를 따로 두지 않고 PostgreSQL 테이블을 작업 큐로 쓴다.

## 주요 흐름

| 흐름 | 코드 |
|---|---|
| 대화 한 턴 | `app/services/conversation/chat.py`의 `_post_message_impl` |
| 위기 대응 가드 | `app/services/crisis/crisis_guard.py`, `context_safety.py` |
| 비동기 작업 큐 | `app/services/queue/jobs.py`, `worker/consumer.py` |
| 캐피의 일기 | `worker/tick.py`, `app/services/journal/diary_generation.py` |
| 결제 알림 | `app/services/billing/subscription.py`의 `ingest_event`, `process_event` |
| 오늘의 운세 | `app/services/horoscope/fortune.py`, `fortune_ephemeris.py` |
| 사용량 한도 | `app/services/quota/gating.py`, `usage_ledger.py` |
