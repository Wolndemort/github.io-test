from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_discount_mutations_update_the_page_without_reload():
    page = (ROOT / "templates/admin_discounts.html").read_text(encoding="utf-8")

    assert "if(action==='delete')removeDiscountRow(index)" in page
    assert "else if(action==='unassign')" in page
    assert "removeAssignmentRow(button)" in page
    assert "finally{button.disabled=false;}" in page


def test_discount_page_has_one_search_and_bulk_flow_and_assigns_students_safely():
    page = (ROOT / "templates/admin_discounts.html").read_text(encoding="utf-8")

    assert page.count("$('searchClients').onclick=loadClients") == 1
    assert "student_ids:[...selected]" in page
    assert "window.change('assign',Number($('assignmentDiscount').value),null,null,client.student_id)" in page
    assert page.count("MutationObserver") == 0
