# 03 - Repository Architecture

> الحالة: مسودة، coverage-incomplete. الكود @ e4d891859112bad33592cf7a8592f903a8d730c0. ما لم يُقرأ مذكور في 15. نية المنتج غير الموثقة = UNKNOWN.

- backend: `src/capitalguard` (162 وحدة، ~33k سطر حسب دفتر الإحصاء `module_census_ledger.csv`)، طبقات domain/application/infrastructure/interfaces، boot.py يبني 13 خدمة (DI يدوي).
- frontend: React/TypeScript (tsc نظيف، vitest 96 ناجح). ai_service منفصل (~2136 سطر، لم يُدقَّق أمنياً بعد).
- النشر: Dockerfile، docker-compose (redis, api, ai-service, db)، supervisord يشغّل برنامج api فقط (`config/supervisord.conf` سطر 7-10، autorestart=true). Alembic رأس واحد `20260909_add_replay_lineage`.
- CI: jobs core / fresh-postgres-migration / frontend (`.github/workflows/ci.yml`).

## تحديث ai_service (قراءة جزئية)
`ai_service/services`: parsing_manager (regex أولاً ثم LLM)، llm_parser، provider_router (دوائر قطع، قائمة سماح مضيفين)، image_parser (جزئي)، regex_parser (عناوين فقط). التحقق الرقمي يتم داخل الخدمة (llm_parser/regex_parser) ثم في Core. لم تُدقَّق مسارات الصور بالكامل ولم تُختبر حقن الأوامر.
