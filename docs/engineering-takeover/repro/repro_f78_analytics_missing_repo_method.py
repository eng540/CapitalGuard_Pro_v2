# F-78: AnalyticsService calls repo.list_all_for_user, which RecommendationRepository does not define. No DB needed.
import sys; sys.path.insert(0,'src')
import capitalguard.application.services
from unittest.mock import MagicMock
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.application.services.analytics_service import AnalyticsService
print("repo has list_all_for_user:", hasattr(RecommendationRepository, "list_all_for_user"))
svc = AnalyticsService(repo=RecommendationRepository())
for name in ("win_rate_for_user", "pnl_curve_for_user", "performance_summary_for_user"):
    try:
        getattr(svc, name)(MagicMock(), 1)
    except Exception as e:
        print(name, "->", type(e).__name__, e)
