"""Use the version-matched HA fixture API in each isolated test environment."""
import importlib.util

if importlib.util.find_spec("pytest_homeassistant") is not None:
    from pytest_homeassistant.common import MockConfigEntry
else:
    from pytest_homeassistant_custom_component.common import MockConfigEntry
