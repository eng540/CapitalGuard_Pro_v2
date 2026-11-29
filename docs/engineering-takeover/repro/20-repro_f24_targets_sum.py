# F-24: the Targets value object accepts close_percent values that sum above 100. Domain object only; the full creation path is not run.
import sys; sys.path.insert(0, 'src')
from capitalguard.domain.value_objects import Targets
t = Targets([{"price": 110, "close_percent": 80}, {"price": 120, "close_percent": 80}])
total = sum(x.close_percent for x in t.values) if hasattr(t, "values") else sum(x.close_percent for x in t._values)
print("accepted targets, close_percent sum:", total)
assert total == 160.0, total
