# 08 - Testing & Verification

كل ما يلي نُفذ فعلياً في بيئة معزولة (لا بيانات إنتاج، لا شبكة تداول، توكن Telegram وهمي).

| # | الاختبار | الأمر | النتيجة | الحالة |
|---|---|---|---|---|
| T1 | Backend pytest (Python 3.11.18) | `pytest tests` | 550 passed, 1 skipped, 0 failed (5.3s) | ناجح |
| T2 | Backend على Python 3.10 | `pytest tests` | 19 وحدة تفشل عند الجمع: `StrEnum` غير موجود | بيئة غير مطابقة (pyproject/Dockerfile/CI = 3.11)؛ ليست خللاً |
| T3 | Alembic single head | `scripts/verify_alembic_single_head.py` | head واحد `20260909_add_replay_lineage` | ناجح |
| T4 | `alembic upgrade head` على Postgres فارغ بلا pg_trgm | embedded Postgres | **فشل** عند `20251104_optimize_parsing_db_performance` | فشل (انظر F-06: يحدث فقط حين يغيب pg_trgm أو لا تُمنح صلاحية CREATE EXTENSION؛ CI يستخدم صورة postgres:16 الرسمية ويجتاز على الأرجح) |
| T5 | `alembic upgrade head` على Postgres مع pg_trgm | - | لم يُنفذ | **غير متحقق** |
| T6 | Frontend `tsc --noEmit` | `pnpm check` | نظيف | ناجح |
| T7 | Frontend vitest | `pnpm test` | 26 ملف / 96 اختبار ناجح | ناجح |
| T8 | pip-audit على الإصدارات المثبتة | `pip-audit` | لا ثغرات معروفة وقت التشغيل | ناجح (نطاق: PyPI advisories فقط) |
| T9 | bandit | `bandit -r src ai_service` | 0 HIGH / 0 MEDIUM / 40 LOW | ناجح مع ملاحظات |
| T10 | مسح أسرار (شجرة + تاريخ git) | regex | لا نتائج | ناجح (نمطي لا قاطع) |
| T11 | إعادة إنتاج auth_date | `repro_auth.py` | initData عمرها 3 سنوات (اصطناعية) مقبولة | **مؤكد** F-03 |
| T12 | مقارنة محمول الدخول live vs replay | قراءة + تشغيل دالة live | المنطقان متعاكسان | **مؤكد** F-01 |

## غير منفذ / يحتاج صلاحيات أو بيانات
- تشغيل API+Bot+Watcher معاً؛ Telegram حي؛ Binance حي؛ LLM حي؛ spaCy model غير مثبّت؛ E2E؛ اختبار أداء؛ npm audit؛ ruff/mypy (لا إعداد لهما في المستودع - لم يُفحص).

## تقييم الاختبارات نفسها
- `tests/conftest.py` يستخدم SQLite ملف + توكن وهمي + mocks؛ الإنتاج Postgres عبر Alembic. نجاح 550 اختباراً **لا يثبت** سلوك Postgres.
- اختبارات المسار القديم للـ Replay تستبدل `replay_from_binance` بـ monkeypatch، فتثبت idempotency للغلاف لا صحة الـ Replay.
- لا اختبار يقارن قواعد الدخول بين المباشر والـ Replay، ولا اختبار لـ `STOP_MARKET`.
- أي اختبار ناجح هنا ليس دليل جاهزية منتج.
