"""iFinD V2 provider discovery."""

from .futures_v2 import DAL_PROVIDERS as DAL_PROVIDERS
from .spot_v2 import ifind_spot_daily_bars

DAL_PROVIDERS = {**DAL_PROVIDERS, "ifind_spot_daily_bars": ifind_spot_daily_bars}
