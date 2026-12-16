from pathlib import Path


def test_staff_entry_aliases_the_deployed_multiclub_admin_route():
    source = Path("main.py").read_text(encoding="utf-8")
    assert '@app.get("/staff", include_in_schema=False)' in source
    assert 'return RedirectResponse(url=f"/admin?{query}" if query else "/admin", status_code=307)' in source
