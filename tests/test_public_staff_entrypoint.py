from pathlib import Path


def test_staff_entry_aliases_the_deployed_multiclub_client_route():
    source = Path("main.py").read_text(encoding="utf-8")
    assert '@app.get("/staff", include_in_schema=False)' in source
    assert 'url=f"/webapp/client-cabinet?{query}" if query else "/webapp/client-cabinet"' in source
