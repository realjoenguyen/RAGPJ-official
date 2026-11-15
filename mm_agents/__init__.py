"""mm_agents package."""

import warnings

# google.api_core emits a FutureWarning on Python 3.10 near EOL; we track Python upgrades separately.
warnings.filterwarnings(
    "ignore",
    category=FutureWarning,
    module=r"google\.api_core\._python_version_support",
)
