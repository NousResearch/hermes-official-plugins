"""ha_list_services names the parameters Home Assistant groups in a collapsed section."""
import json

from homeassistant_plugin import tools as ha_tools

# GET /api/services, cut down from Home Assistant's own light/services.yaml.
SERVICES = [{"domain": "light", "services": {"turn_on": {"fields": {
    "transition": {"selector": {"number": {"min": 0, "max": 300}}},
    "additional_fields": {"collapsed": True, "fields": {
        "brightness": {"description": "Number between 0 and 255.", "selector": {"number": {}}},
        "color_name": {"example": "red", "selector": {"select": {}}},
    }},
}}, "reload": {"description": "Reload lights.", "fields": None}}}]


def test_fields_inside_a_section_are_listed_and_the_section_is_not(monkeypatch):
    """A section only groups fields on Home Assistant's form. The fields it holds (brightness,
    color_name) are the ones light.turn_on accepts."""
    async def fake_api_json(method, path, timeout, payload=None):
        assert (method, path) == ("GET", "/api/services")
        return SERVICES

    monkeypatch.setattr(ha_tools, "_api_json", fake_api_json)
    result = json.loads(ha_tools._handle_list_services({"domain": "light"}))["result"]
    services = result["domains"][0]["services"]
    assert services["turn_on"]["fields"] == {
        "transition": "", "brightness": "Number between 0 and 255.", "color_name": ""}
    assert services["reload"] == {"description": "Reload lights."}
