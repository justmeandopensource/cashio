"""Categories belong to the user (not to a ledger): groups, children, lists."""

import pytest

from tests.support import factories as f
from tests.support.api import detail


def test_group_and_child(world, db):
    w = world
    rows = {r["name"]: r for r in db.all("SELECT name, type, is_group, parent_category_id FROM categories")}
    assert rows["Living"] == {"name": "Living", "type": "expense", "is_group": True, "parent_category_id": None}
    assert rows["Groceries"]["parent_category_id"] == w.living and rows["Groceries"]["is_group"] is False
    assert db.scalar("SELECT count(DISTINCT user_id) FROM categories") == 1


def test_parent_must_be_one_of_the_callers_groups(world, bob_world, db):
    w = world
    bobs_group = f.category(bob_world.api, "Bob group", is_group=True)["category_id"]
    with db.unchanged():
        for parent in (w.groceries, bobs_group, 99999):  # not a group, someone else's, missing
            body = f.category(w.api, "Orphan", parent=parent, expect=400)
            assert "Invalid parent_category_id" in detail(body)


def test_names_are_unique_per_user(world, bob_world, db):
    with db.unchanged():
        assert detail(f.category(world.api, "Groceries", expect=400)) == "Category already exists"
        f.category(world.api, "Bad type", type="transfer", expect=422)
    f.category(bob_world.api, "Groceries")  # another user may reuse the name


def test_list_filters(world):
    w = world
    names = lambda **params: [c["name"] for c in w.api.get("/category/list", params=params)]
    assert sorted(names()) == [
        "Bank fees", "Groceries", "Investment charges", "Living", "Salary", "Utilities"]
    assert names(type="income") == ["Salary"]
    assert "Living" not in names(ignore_group=True) and len(names(ignore_group=True)) == 5
    assert names(type="expense", ignore_group=True).count("Salary") == 0


def test_group_list(world):
    w = world
    f.category(w.api, "Work", type="income", is_group=True)
    groups = lambda **params: sorted(c["name"] for c in w.api.get("/category/group", params=params))
    assert groups() == ["Living", "Work"]
    assert groups(category_type="income") == ["Work"]
    assert groups(category_type="expense") == ["Living"]


def test_categories_are_private(world, bob_world):
    assert {c["name"] for c in bob_world.api.get("/category/list")} == {"Bob spending", "Bob pay"}
    assert bob_world.api.get("/category/group") == []


@pytest.mark.parametrize("path", ["/category/list", "/category/group"])
def test_lists_need_a_login(client, path):
    assert client.get(path).status_code == 401
