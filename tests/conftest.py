"""Keep test runtime data outside the user's AstrBot installation."""

import os
from tempfile import TemporaryDirectory

_test_root = TemporaryDirectory(prefix="astrbot-oa-tests-")
os.environ["ASTRBOT_ROOT"] = _test_root.name
os.environ["ASTRBOT_TEST_MODE"] = "true"
os.environ["ASTRBOT_DISABLE_METRICS"] = "1"
