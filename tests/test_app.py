import re

import pyotp

from app import create_app
from database import get_db, init_db, query_db
from items import add_item, adjust_quantity, remove_item, update_quantity


# Log in as the seeded admin and clear the forced password-change flag it starts with.
def login_as_admin(client):
    client.post("/login", data={"username": "admin", "password": "admin"})
    client.post(
        "/account/change-password",
        data={"new_password": "new-password123", "confirm_password": "new-password123"},
    )


def client_as_role(app, role):
    with app.app_context():
        database = get_db()
        cursor = database.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            (f"{role}-test-user", "unused"),
        )
        user_id = cursor.lastrowid
        database.execute(
            """INSERT INTO user_roles (user_id, role_id)
            SELECT ?, role_id FROM roles WHERE role_name = ?""",
            (user_id, role),
        )
        database.commit()

    client = app.test_client()
    with client.session_transaction() as user_session:
        user_session["user_id"] = user_id
        user_session["username"] = f"{role}-test-user"
        user_session["must_change_password"] = False
    return client


# Verify that the app can build the SQLite schema into a temporary database file.
def test_app_initializes_database(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app({"TESTING": True, "DATABASE": str(database_path)})

    with app.app_context():
        init_db()
        database = get_db()
        tables = database.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()

    # These are the core tables required for the inventory system.
    assert "products" in {row[0] for row in tables}
    assert "inventory" in {row[0] for row in tables}
    assert "user_2fa" in {row[0] for row in tables}


def test_query_db_returns_matching_rows(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app({"TESTING": True, "DATABASE": str(database_path)})

    with app.app_context():
        init_db()
        database = get_db()
        database.execute(
            "INSERT INTO products (name, category) VALUES (?, ?)",
            ("Catan", "board_game"),
        )
        database.commit()
        rows = query_db(
            "SELECT name FROM products WHERE category = ?",
            ("board_game",),
        )

    assert [row["name"] for row in rows] == ["Catan"]


def test_add_item_creates_product_and_inventory(tmp_path):
    # Adding an item should create both its catalog and inventory records.
    database_path = tmp_path / "inventory.db"
    app = create_app({"TESTING": True, "DATABASE": str(database_path)})

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            price=34.99,
            quantity=5,
            low_stock_threshold=2,
            reorder_amount=10,
        )
        item = (
            get_db()
            .execute(
                """
            SELECT products.name, products.price, inventory.quantity
            FROM products
            JOIN inventory ON inventory.product_id = products.product_id
            WHERE products.product_id = ?
            """,
                (product_id,),
            )
            .fetchone()
        )

    assert tuple(item) == ("Catan", 34.99, 5)


def test_remove_item_deletes_product_and_inventory(tmp_path):
    # Removing an item should also remove its related inventory record.
    database_path = tmp_path / "inventory.db"
    app = create_app({"TESTING": True, "DATABASE": str(database_path)})

    with app.app_context():
        init_db()
        product_id = add_item("Catan", "board_game")
        remove_item(product_id)
        database = get_db()
        product = database.execute(
            "SELECT 1 FROM products WHERE product_id = ?", (product_id,)
        ).fetchone()
        inventory = database.execute(
            "SELECT 1 FROM inventory WHERE product_id = ?", (product_id,)
        ).fetchone()

    assert product is None
    assert inventory is None


def test_update_quantity_changes_inventory_quantity(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app({"TESTING": True, "DATABASE": str(database_path)})

    with app.app_context():
        init_db()
        product_id = add_item("Catan", "board_game", quantity=5)
        update_quantity(product_id, 12)
        quantity = (
            get_db()
            .execute(
                "SELECT quantity FROM inventory WHERE product_id = ?",
                (product_id,),
            )
            .fetchone()[0]
        )

    assert quantity == 12


def test_update_quantity_rejects_negative_quantity(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app({"TESTING": True, "DATABASE": str(database_path)})

    with app.app_context():
        init_db()
        product_id = add_item("Catan", "board_game", quantity=5)

        try:
            update_quantity(product_id, -1)
        except ValueError as error:
            assert str(error) == "Quantity cannot be negative"
        else:
            raise AssertionError("Expected negative quantity to be rejected")


def test_adjust_quantity_adds_and_removes_one_unit(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app({"TESTING": True, "DATABASE": str(database_path)})

    with app.app_context():
        init_db()
        product_id = add_item("Catan", "board_game", quantity=15)
        adjust_quantity(product_id, 1)
        adjust_quantity(product_id, -1)
        quantity = (
            get_db()
            .execute(
                "SELECT quantity FROM inventory WHERE product_id = ?", (product_id,)
            )
            .fetchone()[0]
        )

    assert quantity == 15


def test_adjust_quantity_rejects_removing_below_zero(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app({"TESTING": True, "DATABASE": str(database_path)})

    with app.app_context():
        init_db()
        product_id = add_item("Catan", "board_game", quantity=0)

        try:
            adjust_quantity(product_id, -1)
        except ValueError as error:
            assert str(error) == "Stock cannot be negative"
        else:
            raise AssertionError("Expected stock below zero to be rejected")


# Auth tests confirm that protected pages redirect and the default admin account works.
def test_login_requires_authentication(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["Location"] == "/login"


def test_login_page_is_reachable_without_authentication(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    response = app.test_client().get("/login", follow_redirects=False)

    assert response.status_code == 200
    assert b"Please log in" in response.data


def test_page_permissions_match_user_roles(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=1,
            low_stock_threshold=2,
        )

    restricted_pages = {
        "/add-item": {"admin", "manager"},
        "/remove-item": {"admin"},
        "/stock-planning": {"admin", "manager"},
        "/shipping-control": {"admin", "manager"},
        "/reorders": {"admin", "manager"},
        "/users": {"admin"},
    }

    for role in ("admin", "manager", "employee", "viewer"):
        client = client_as_role(app, role)
        with app.app_context():
            database = get_db()
            database.execute(
                "UPDATE inventory SET quantity = 1 WHERE product_id = ?",
                (product_id,),
            )
            database.commit()

        assert client.get("/").status_code == 200
        assert client.get("/account/2fa").status_code == 200
        for path, allowed_roles in restricted_pages.items():
            expected_status = 200 if role in allowed_roles else 403
            assert client.get(path).status_code == expected_status

        stock_response = client.post(
            "/adjust-stock",
            data={"product_id": str(product_id), "quantity_change": "1"},
        )
        assert stock_response.status_code == (302 if role != "viewer" else 403)
        with app.app_context():
            quantity = get_db().execute(
                "SELECT quantity FROM inventory WHERE product_id = ?",
                (product_id,),
            ).fetchone()[0]
        assert quantity == (2 if role != "viewer" else 1)

        inventory_page = client.get("/").get_data(as_text=True)
        assert 'href="/account/2fa"' in inventory_page
        assert f"LOW STOCK: {quantity} units" in inventory_page
        assert ('href="/reorders?product_id=' in inventory_page) == (
            role in {"admin", "manager"}
        )
        assert ('action="/adjust-stock"' in inventory_page) == (role != "viewer")
        assert ('href="/add-item"' in inventory_page) == (
            role in {"admin", "manager"}
        )
        assert ('href="/remove-item"' in inventory_page) == (role == "admin")
        assert ('href="/users"' in inventory_page) == (role == "admin")


def test_user_creation_assigns_temporary_password(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    # User creation is a internal admin function.
    admin_client = app.test_client()
    login_as_admin(admin_client)
    response = admin_client.post(
        "/users", data={"username": "new-user", "role": "viewer"}
    )
    page = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Temporary password. Save it now" in page
    temporary_password = (
        page.split('<div class="credentials" role="status">', 1)[1]
        .split("<strong>", 1)[1]
        .split("</strong>", 1)[0]
    )
    assert len(temporary_password) == 12

    with app.app_context():
        user = (
            get_db()
            .execute(
                """SELECT user_id, password_hash, must_change_password
                FROM users WHERE username = ?""",
                ("new-user",),
            )
            .fetchone()
        )
    assert user["password_hash"] != temporary_password
    assert user["must_change_password"] == 1

    with app.app_context():
        creation_event = get_db().execute(
            """SELECT event_type, description FROM event_logs
            WHERE event_type = 'account_created'
              AND description LIKE '%new-user%'"""
        ).fetchone()
    assert tuple(creation_event) == (
        "account_created",
        "Created account new-user with viewer role",
    )

    role_response = admin_client.post(
        f"/users/{user['user_id']}/role", data={"role": "manager"}
    )
    assert role_response.status_code == 302
    with app.app_context():
        role_event = get_db().execute(
            """SELECT event_type, description FROM event_logs
            WHERE event_type = 'role_changed'
              AND description LIKE '%new-user%'"""
        ).fetchone()
    assert tuple(role_event) == (
        "role_changed",
        "Changed role for new-user from viewer to manager",
    )

    user_client = app.test_client()
    login_response = user_client.post(
        "/login",
        data={"username": "new-user", "password": temporary_password},
        follow_redirects=False,
    )
    assert login_response.status_code == 302
    assert login_response.headers["Location"] == "/account/2fa"
    assert user_client.get("/account/2fa").status_code == 302
    assert (
        user_client.get("/account/2fa").headers["Location"]
        == "/account/change-password"
    )


def test_user_creation_rejects_duplicate_name(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    # User names are unique, so a duplicate submission must not create another
    # account or expose a second temporary password.
    admin_client = app.test_client()
    login_as_admin(admin_client)
    admin_client.post(
        "/users", data={"username": "new-user", "role": "viewer"}
    )
    response = admin_client.post(
        "/users", data={"username": "new-user", "role": "viewer"}
    )

    assert response.status_code == 409
    assert b"already in use" in response.data


def test_manage_users_can_delete_accounts_and_logs_removal(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    admin_client = app.test_client()
    login_as_admin(admin_client)
    create_response = admin_client.post(
        "/users", data={"username": "remove-me", "role": "employee"}
    )
    assert create_response.status_code == 200
    assert "Manage users" in create_response.get_data(as_text=True)

    with app.app_context():
        target = get_db().execute(
            """SELECT users.user_id, roles.role_name
            FROM users
            JOIN user_roles ON user_roles.user_id = users.user_id
            JOIN roles ON roles.role_id = user_roles.role_id
            WHERE users.username = ?""",
            ("remove-me",),
        ).fetchone()
        admin_user_id = get_db().execute(
            "SELECT user_id FROM users WHERE username = 'admin'"
        ).fetchone()["user_id"]
    assert target["role_name"] == "employee"

    self_delete_response = admin_client.post(
        f"/users/{admin_user_id}/delete", follow_redirects=True
    )
    assert b"You cannot delete your own account." in self_delete_response.data
    self_role_response = admin_client.post(
        f"/users/{admin_user_id}/role",
        data={"role": "viewer"},
        follow_redirects=True,
    )
    assert b"You cannot remove your own administrator role." in self_role_response.data

    delete_response = admin_client.post(
        f"/users/{target['user_id']}/delete", follow_redirects=False
    )
    assert delete_response.status_code == 302
    with app.app_context():
        deleted_user = get_db().execute(
            "SELECT 1 FROM users WHERE user_id = ?", (target["user_id"],)
        ).fetchone()
        deletion_event = get_db().execute(
            """SELECT event_type, description FROM event_logs
            WHERE event_type = 'account_deleted'
              AND description = 'Deleted account remove-me'"""
        ).fetchone()
    assert deleted_user is None
    assert tuple(deletion_event) == (
        "account_deleted",
        "Deleted account remove-me",
    )


def test_user_creation_requires_login(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    response = client.get("/users", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["Location"] == "/login"


def test_inventory_top_bar_links_to_user_management(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    login_as_admin(client)
    page = client.get("/").get_data(as_text=True)

    assert 'href="/users"' in page
    assert "Manage users" in page


# This verifies the seeded admin login succeeds for the browser and protected routes.
def test_default_admin_user_can_login(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    response = client.post(
        "/login",
        data={"username": "admin", "password": "admin"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["Location"] == "/account/2fa"


def test_homepage_displays_database_inventory(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        add_item("Catan", "board_game", price=34.99, quantity=5)

    client = app.test_client()
    login_as_admin(client)
    response = client.get("/")
    page = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Catan" in page
    assert "5 units available" in page
    assert "1 items tracked" in page
    assert 'id="quantity-input"' in page
    assert ">Done</button>" in page
    assert 'data-current-quantity="5"' in page
    assert "Sample item" not in page


def test_inventory_is_split_into_pages_of_ten(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        for index in range(12):
            add_item(f"Item {index:02}", "board_game")

    client = app.test_client()
    login_as_admin(client)

    first_page = client.get("/").get_data(as_text=True)
    assert "12 items tracked" in first_page
    assert "Item 09" in first_page
    assert "Item 10" not in first_page
    assert '<select id="inventory-page" name="page" onchange="this.form.submit()">' in first_page
    assert '<option value="1" selected>' in first_page
    assert "onchange=\"this.form.submit()\"" in first_page
    assert ">Go</button>" not in first_page
    assert "Previous" in first_page
    assert 'name="page" value="0" disabled' in first_page
    assert "Next" in first_page

    second_page = client.get("/?page=2").get_data(as_text=True)
    assert "Item 10" in second_page
    assert "Item 11" in second_page
    assert "Item 09" not in second_page
    assert '<option value="2" selected>' in second_page
    assert 'name="page" value="1"' in second_page
    assert 'name="page" value="3" disabled' in second_page

    out_of_range_page = client.get("/?page=3").get_data(as_text=True)
    assert "Item 11" in out_of_range_page
    assert "Item 09" not in out_of_range_page
    assert '<option value="2" selected>' in out_of_range_page

    search_results = client.get("/?search=Item+1").get_data(as_text=True)
    assert "2 matching items" in search_results
    assert "Item 10" in search_results
    assert "Item 11" in search_results
    assert "Item 09" not in search_results

    searched_second_page = client.get("/?search=Item&page=2").get_data(as_text=True)
    assert "Item 10" in searched_second_page
    assert 'name="search" value="Item"' in searched_second_page


def test_inventory_disables_removal_when_stock_is_zero(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        add_item("Catan", "board_game", quantity=0)

    client = app.test_client()
    login_as_admin(client)
    page = client.get("/").get_data(as_text=True)

    assert 'aria-label="Remove units from Catan"' in page
    assert 'aria-label="Remove units from Catan" title="Remove units" disabled' in page


def test_inventory_page_adjusts_stock_by_one_unit(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item("Catan", "board_game", quantity=15)

    client = app.test_client()
    login_as_admin(client)

    response = client.post(
        "/adjust-stock",
        data={"product_id": product_id, "quantity_change": 1},
    )

    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    with app.app_context():
        assert (
            get_db()
            .execute(
                "SELECT quantity FROM inventory WHERE product_id = ?", (product_id,)
            )
            .fetchone()[0]
            == 16
        )


def test_inventory_page_adjusts_stock_by_requested_amount(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item("Catan", "board_game", quantity=15)

    client = app.test_client()
    login_as_admin(client)

    add_response = client.post(
        "/adjust-stock",
        data={"product_id": product_id, "quantity_change": 15},
    )
    remove_response = client.post(
        "/adjust-stock",
        data={"product_id": product_id, "quantity_change": -5},
    )

    assert add_response.status_code == 302
    assert remove_response.status_code == 302
    with app.app_context():
        assert (
            get_db()
            .execute(
                "SELECT quantity FROM inventory WHERE product_id = ?", (product_id,)
            )
            .fetchone()[0]
            == 25
        )


def test_inventory_low_stock_alert_queues_automatic_order(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=3,
            low_stock_threshold=2,
            reorder_amount=10,
        )

    client = app.test_client()
    login_as_admin(client)
    response = client.post(
        "/adjust-stock",
        data={"product_id": product_id, "quantity_change": -2},
    )
    repeated_response = client.post(
        "/adjust-stock",
        data={"product_id": product_id, "quantity_change": -1},
    )
    inventory_page = client.get("/")
    page = client.get(f"/reorders?product_id={product_id}")

    assert response.status_code == 302
    assert repeated_response.status_code == 302
    assert b"ORDER PENDING: 10 units" in inventory_page.data
    assert f"/reorders?product_id={product_id}".encode() not in inventory_page.data
    assert page.status_code == 200
    assert b"Catan" in page.data
    assert b"Custom order quantity" in page.data
    assert b'value="10"' in page.data

    with app.app_context():
        orders = get_db().execute(
            """
            SELECT product_id, quantity_ordered, status
            FROM reorders
            WHERE product_id = ?
            """,
            (product_id,),
        ).fetchall()
        reorder_event = get_db().execute(
            """SELECT event_type, description FROM event_logs
            WHERE event_type = 'reorder_queued'
            ORDER BY log_id DESC LIMIT 1"""
        ).fetchone()

    assert [tuple(order) for order in orders] == [(product_id, 10, "pending")]
    assert tuple(reorder_event) == (
        "reorder_queued",
        "Automatically queued reorder for Catan (10 units)",
    )


def test_inventory_displays_pending_order_once_for_item_with_legacy_duplicates(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=1,
            low_stock_threshold=2,
        )
        get_db().execute("DROP INDEX idx_active_reorder_per_product")
        get_db().executemany(
            """
            INSERT INTO reorders (product_id, quantity_ordered, status)
            VALUES (?, ?, 'pending')
            """,
            [(product_id, 10), (product_id, 12)],
        )
        get_db().commit()

    client = app.test_client()
    login_as_admin(client)
    page = client.get("/").get_data(as_text=True)

    assert "LOW STOCK: 1 units — ORDER PENDING: 10 units" in page
    assert "LOW STOCK: 1 units — reorder" not in page
    assert page.count("<strong>Catan</strong>") == 1


def test_low_stock_item_with_zero_reorder_amount_is_not_automatically_ordered(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=3,
            low_stock_threshold=2,
            reorder_amount=0,
        )

    client = app.test_client()
    login_as_admin(client)
    response = client.post(
        "/adjust-stock",
        data={"product_id": product_id, "quantity_change": -1},
    )

    assert response.status_code == 302
    with app.app_context():
        order_count = get_db().execute(
            "SELECT COUNT(*) FROM reorders WHERE product_id = ?", (product_id,)
        ).fetchone()[0]

    assert order_count == 0


def test_saving_reorder_amount_does_not_queue_already_low_stock_item(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=1,
            low_stock_threshold=2,
            reorder_amount=0,
        )

    client = app.test_client()
    login_as_admin(client)
    response = client.post(
        "/stock-planning",
        data={
            "product_id": product_id,
            "low_stock_threshold": "2",
            "reorder_amount": "10",
        },
    )

    assert response.status_code == 302
    with app.app_context():
        order_count = get_db().execute(
            "SELECT COUNT(*) FROM reorders WHERE product_id = ?",
            (product_id,),
        ).fetchone()[0]

    assert order_count == 0


def test_automatic_reorder_only_queues_when_quantity_crosses_threshold(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app({"TESTING": True, "DATABASE": str(database_path)})

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=1,
            low_stock_threshold=2,
            reorder_amount=10,
        )
        order_count = lambda: get_db().execute(
            "SELECT COUNT(*) FROM reorders WHERE product_id = ?", (product_id,)
        ).fetchone()[0]
        assert order_count() == 0

        update_quantity(product_id, 0)
        assert order_count() == 0

        update_quantity(product_id, 3)
        update_quantity(product_id, 2)
        assert order_count() == 1

        get_db().execute(
            "UPDATE reorders SET status = 'cancelled' WHERE product_id = ?",
            (product_id,),
        )
        get_db().commit()
        update_quantity(product_id, 1)
        assert order_count() == 1


def test_reorder_page_prevents_duplicate_active_orders(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=0,
            low_stock_threshold=2,
            reorder_amount=0,
        )

    client = app.test_client()
    login_as_admin(client)
    assert (
        client.post(
            "/reorders",
            data={"product_id": product_id, "quantity_ordered": "7"},
        ).status_code
        == 302
    )
    duplicate = client.post(
        "/reorders",
        data={"product_id": product_id, "quantity_ordered": "7"},
    )

    assert duplicate.status_code == 302
    duplicate_page = client.get(duplicate.headers["Location"])
    assert duplicate_page.status_code == 200
    assert b'class="flash-message error"' in duplicate_page.data
    assert b"An active reorder already exists for this item" in duplicate_page.data

    manual_duplicate = client.post(
        "/reorders",
        data={
            "product_id": product_id,
            "quantity_ordered": "7",
            "manual_order": "1",
        },
    )
    assert manual_duplicate.status_code == 302
    assert manual_duplicate.headers["Location"].endswith(
        f"/reorders?product_id={product_id}&manual=1"
    )
    manual_duplicate_page = client.get(manual_duplicate.headers["Location"])
    assert manual_duplicate_page.status_code == 200
    assert b'class="flash-message error"' in manual_duplicate_page.data
    assert b'id="manual-reorder-form"' in manual_duplicate_page.data


def test_reorder_page_accepts_custom_order_amount(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=0,
            low_stock_threshold=2,
            reorder_amount=0,
        )

    client = app.test_client()
    login_as_admin(client)
    response = client.post(
        "/reorders",
        data={"product_id": product_id, "quantity_ordered": "7"},
    )

    assert response.status_code == 302
    with app.app_context():
        quantity_ordered = (
            get_db()
            .execute(
                "SELECT quantity_ordered FROM reorders WHERE product_id = ?",
                (product_id,),
            )
            .fetchone()[0]
        )

    assert quantity_ordered == 7


def test_manual_order_page_can_queue_an_in_stock_item(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=12,
            low_stock_threshold=2,
            reorder_amount=0,
        )

    client = app.test_client()
    login_as_admin(client)
    page = client.get("/reorders?manual=1")

    assert page.status_code == 200
    assert b"Manual ordering" in page.data
    assert b"Catan (12 in stock)" in page.data
    assert page.data.index(b"manual-order-title") < page.data.index(b"queued-orders-title")

    response = client.post(
        "/reorders",
        data={"product_id": product_id, "quantity_ordered": "4"},
    )

    assert response.status_code == 302
    with app.app_context():
        order = get_db().execute(
            "SELECT product_id, quantity_ordered, status FROM reorders"
        ).fetchone()

    assert tuple(order) == (product_id, 4, "pending")


def test_reorder_page_displays_supplier_details(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=0,
            low_stock_threshold=2,
            reorder_amount=0,
            supplier_name="Northwind Games",
            contact_email="orders@northwind.example",
            contact_phone="555-0100",
        )

    client = app.test_client()
    login_as_admin(client)
    response = client.post(
        "/reorders",
        data={"product_id": product_id, "quantity_ordered": "7"},
    )

    assert response.status_code == 302
    page = client.get("/reorders")
    assert page.status_code == 200
    order_details = page.data.split(b"Catan", 1)[1].split(b"Cancel order", 1)[0]
    assert b'display: flex; flex-direction: column' in order_details
    assert order_details.index(b"7 units") < order_details.index(b"Supplier: Northwind Games")
    assert order_details.index(b"Supplier: Northwind Games") < order_details.index(
        b"orders@northwind.example"
    )
    assert b"orders@northwind.example" in order_details


def test_queued_order_can_be_cancelled(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=0,
            low_stock_threshold=2,
            reorder_amount=0,
        )

    client = app.test_client()
    login_as_admin(client)
    client.post(
        "/reorders",
        data={"product_id": product_id, "quantity_ordered": "7"},
    )
    with app.app_context():
        reorder_id = (
            get_db()
            .execute(
                "SELECT reorder_id FROM reorders WHERE product_id = ?",
                (product_id,),
            )
            .fetchone()[0]
        )

    response = client.post(f"/reorders/{reorder_id}/cancel")

    assert response.status_code == 302
    assert response.headers["Location"] == "/reorders"
    with app.app_context():
        status = (
            get_db()
            .execute(
                "SELECT status FROM reorders WHERE reorder_id = ?",
                (reorder_id,),
            )
            .fetchone()[0]
        )

    assert status == "cancelled"


def test_completing_queued_order_adds_ordered_quantity_to_inventory(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan",
            "board_game",
            quantity=3,
            low_stock_threshold=2,
            reorder_amount=0,
        )

    client = app.test_client()
    login_as_admin(client)
    assert (
        client.post(
            "/reorders",
            data={"product_id": product_id, "quantity_ordered": "7"},
        ).status_code
        == 302
    )
    with app.app_context():
        reorder_id = get_db().execute(
            "SELECT reorder_id FROM reorders WHERE product_id = ?",
            (product_id,),
        ).fetchone()[0]

    response = client.post(f"/reorders/{reorder_id}/complete")

    assert response.status_code == 302
    confirmation = client.get(response.headers["Location"])
    assert b"Order completed: added 7 units of Catan to inventory." in confirmation.data
    with app.app_context():
        database = get_db()
        inventory = database.execute(
            "SELECT quantity FROM inventory WHERE product_id = ?",
            (product_id,),
        ).fetchone()
        order = database.execute(
            "SELECT status FROM reorders WHERE reorder_id = ?",
            (reorder_id,),
        ).fetchone()
        transaction = database.execute(
            """
            SELECT quantity_change, transaction_type
            FROM inventory_transactions
            WHERE product_id = ?
            ORDER BY transaction_id DESC LIMIT 1
            """,
            (product_id,),
        ).fetchone()

    assert inventory["quantity"] == 10
    assert order["status"] == "received"
    assert tuple(transaction) == (7, "reorder")


def test_cancel_missing_or_completed_order_returns_not_found(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    login_as_admin(client)

    response = client.post("/reorders/999/cancel")

    assert response.status_code == 404
    assert b"Queued order not found" in response.data


def test_add_item_page_does_not_show_automatic_reorder_amount(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    login_as_admin(client)
    page = client.get("/add-item")

    assert page.status_code == 200
    assert b'name="reorder_amount"' not in page.data


# Verify that the add-item page is protected but reachable after login.
def test_add_item_page_requires_authentication(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    response = client.get("/add-item", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["Location"] == "/login"

    login_as_admin(client)
    response = client.get("/add-item")

    assert response.status_code == 200
    assert b"Add Item" in response.data


def test_add_item_page_lists_and_assigns_managed_suppliers(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        add_item(
            "Existing item",
            "board_game",
            supplier_name="Northwind Games",
        )
        supplier_id = get_db().execute(
            "SELECT supplier_id FROM suppliers WHERE supplier_name = ?",
            ("Northwind Games",),
        ).fetchone()["supplier_id"]

    client = app.test_client()
    login_as_admin(client)
    page = client.get("/add-item")

    assert page.status_code == 200
    assert re.search(
        rf'<option\s+value="{supplier_id}"\s*>Northwind Games</option>'.encode(),
        page.data,
    )

    response = client.post(
        "/add-item",
        data={
            "name": "New item",
            "category": "card_game",
            "price": "12.99",
            "quantity": "3",
            "low_stock_threshold": "1",
            "supplier_id": str(supplier_id),
        },
    )

    assert response.status_code == 302
    with app.app_context():
        product = get_db().execute(
            "SELECT supplier_id FROM products WHERE name = ?",
            ("New item",),
        ).fetchone()

    assert product["supplier_id"] == supplier_id


def test_add_item_page_stays_on_page_and_confirms_item_added(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    login_as_admin(client)
    response = client.post(
        "/add-item",
        data={
            "name": "Catan",
            "category": "board_game",
            "description": "A strategy game",
            "price": "34.99",
            "quantity": "5",
            "low_stock_threshold": "2",
        },
    )

    assert response.status_code == 302
    assert response.headers["Location"] == "/add-item"

    page = client.get(response.headers["Location"])
    assert page.status_code == 200
    assert b"Item added to the inventory." in page.data


def test_add_item_page_stays_on_page_and_confirms_failure(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    login_as_admin(client)
    response = client.post(
        "/add-item",
        data={
            "name": "Invalid",
            "category": "board_game",
            "price": "12.99",
            "quantity": "not-a-number",
            "low_stock_threshold": "1",
        },
    )

    assert response.status_code == 400
    assert b"Quantity must be a whole number." in response.data
    assert b"Add Item" in response.data
    with app.app_context():
        product = get_db().execute(
            "SELECT 1 FROM products WHERE name = ?", ("Invalid",)
        ).fetchone()
    assert product is None


def test_stock_planning_updates_selected_item_settings(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item(
            "Catan", "board_game", low_stock_threshold=2, reorder_amount=8
        )

    client = app.test_client()
    login_as_admin(client)
    page = client.get("/stock-planning")
    legacy_page = client.get("/shipping-control")

    assert page.status_code == 200
    assert legacy_page.status_code == 200
    assert b"Stock Planning" in page.data
    assert b"Catan" in page.data
    response = client.post(
        "/stock-planning",
        data={
            "product_id": str(product_id),
            "low_stock_threshold": "4",
            "reorder_amount": "16",
        },
    )

    assert response.status_code == 302
    assert "/stock-planning" in response.headers["Location"]
    with app.app_context():
        settings = (
            get_db()
            .execute(
                "SELECT low_stock_threshold, reorder_amount FROM inventory WHERE product_id = ?",
                (product_id,),
            )
            .fetchone()
        )
        stock_planning_event = get_db().execute(
            """SELECT event_type, description FROM event_logs
            WHERE event_type = 'stock_planning_updated'
            ORDER BY log_id DESC LIMIT 1"""
        ).fetchone()

    assert tuple(settings) == (4, 16)
    assert tuple(stock_planning_event) == (
        "stock_planning_updated",
        "Updated stock planning settings for product "
        f"{product_id}: low-stock threshold 4, reorder amount 16",
    )


def test_stock_planning_rejects_negative_settings(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item("Catan", "board_game")

    client = app.test_client()
    login_as_admin(client)
    response = client.post(
        "/stock-planning",
        data={
            "product_id": str(product_id),
            "low_stock_threshold": "-1",
            "reorder_amount": "10",
        },
    )

    assert response.status_code == 400


# Verify that the browser can remove a selected database item through the route.
def test_remove_item_page_deletes_selected_inventory_item(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()
        product_id = add_item("Catan", "board_game", quantity=5)

    client = app.test_client()
    login_as_admin(client)

    page = client.get("/remove-item")
    assert page.status_code == 200
    assert b"Catan" in page.data

    response = client.post("/remove-item", data={"product_id": product_id})

    assert response.status_code == 302
    assert response.headers["Location"] == "/remove-item"
    page = client.get(response.headers["Location"])
    assert page.status_code == 200
    assert b"Item removed from the inventory." in page.data
    with app.app_context():
        assert (
            get_db()
            .execute("SELECT 1 FROM products WHERE product_id = ?", (product_id,))
            .fetchone()
            is None
        )


# Invalid form values should return a client error instead of reaching the database.
def test_remove_item_rejects_invalid_product_id(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    login_as_admin(client)

    response = client.post("/remove-item", data={"product_id": "not-a-number"})

    assert response.status_code == 400
    assert b"Unable to remove the item." in response.data
    assert b"Remove Item" in response.data


# Logging out should remove access to protected pages from the current client.
def test_logout_clears_authentication_session(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    login_as_admin(client)
    response = client.get("/logout", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["Location"] == "/login"
    assert client.get("/", follow_redirects=False).headers["Location"] == "/login"


# Verify 2FA enrollment, require a TOTP at login, and block pending sessions. - NL
def test_two_factor_enrollment_and_totp_login(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    login_as_admin(client)

    setup_response = client.get("/account/2fa")
    assert setup_response.status_code == 200
    with app.app_context():
        settings = (
            get_db()
            .execute(
                """SELECT user_2fa.secret_key, user_2fa.is_enabled
            FROM user_2fa JOIN users ON users.user_id = user_2fa.user_id
            WHERE users.username = ?""",
                ("admin",),
            )
            .fetchone()
        )
    secret_key = settings["secret_key"]
    assert settings["secret_key"]
    assert settings["is_enabled"] == 0

    enable_response = client.post(
        "/account/2fa/enable",
        data={"code": pyotp.TOTP(settings["secret_key"]).now()},
    )
    assert enable_response.status_code == 200
    with app.app_context():
        settings = (
            get_db()
            .execute(
                """SELECT is_enabled, confirmed_at, updated_at
            FROM user_2fa JOIN users ON users.user_id = user_2fa.user_id
            WHERE users.username = ?""",
                ("admin",),
            )
            .fetchone()
        )
        backup_code_count = (
            get_db()
            .execute(
                """SELECT COUNT(*) FROM user_backup_codes
            JOIN users ON users.user_id = user_backup_codes.user_id
            WHERE users.username = ?""",
                ("admin",),
            )
            .fetchone()[0]
        )
    assert settings["is_enabled"] == 1
    assert settings["confirmed_at"]
    assert settings["updated_at"]
    assert backup_code_count > 0

    with app.app_context():
        security_events = get_db().execute(
            """SELECT event_type FROM event_logs
            WHERE user_id = (SELECT user_id FROM users WHERE username = 'admin')
              AND event_type IN (
                  'two_factor_setup_started', 'two_factor_enabled'
              )
            ORDER BY log_id"""
        ).fetchall()
    assert [event["event_type"] for event in security_events] == [
        "two_factor_setup_started",
        "two_factor_enabled",
    ]

    client.get("/logout")
    login_response = client.post(
        "/login", data={"username": "admin", "password": "new-password123"}
    )
    assert login_response.headers["Location"] == "/login/2fa"
    for protected_path in ("/", "/add-item", "/remove-item", "/account/2fa"):
        protected_response = client.get(protected_path, follow_redirects=False)
        assert protected_response.status_code == 302
        assert protected_response.headers["Location"] == "/login/2fa"

    mutation_response = client.post(
        "/adjust-stock",
        data={"product_id": 1, "quantity_change": 1},
        follow_redirects=False,
    )
    assert mutation_response.status_code == 302
    assert mutation_response.headers["Location"] == "/login/2fa"

    verify_response = client.post(
        "/login/2fa", data={"code": pyotp.TOTP(secret_key).now()}
    )
    assert verify_response.headers["Location"] == "/"
    assert client.get("/").status_code == 200

    disable_response = client.post(
        "/account/2fa/disable", data={"password": "new-password123"}
    )
    assert disable_response.headers["Location"] == "/account/2fa"
    with app.app_context():
        disable_event = get_db().execute(
            """SELECT event_type, description FROM event_logs
            WHERE event_type = 'two_factor_disabled'
            ORDER BY log_id DESC LIMIT 1"""
        ).fetchone()
    assert tuple(disable_event) == (
        "two_factor_disabled",
        "Disabled two-factor authentication",
    )


# Verify users without enabled 2FA are sent to setup after password login. - NL
def test_login_redirects_to_two_factor_setup_when_not_enabled(tmp_path):
    database_path = tmp_path / "inventory.db"
    app = create_app(
        {"TESTING": True, "SECRET_KEY": "test-secret", "DATABASE": str(database_path)}
    )

    with app.app_context():
        init_db()

    client = app.test_client()
    first_login = client.post("/login", data={"username": "admin", "password": "admin"})
    assert first_login.headers["Location"] == "/account/2fa"

    password_page = client.get("/account/2fa", follow_redirects=False)
    assert password_page.status_code == 302
    assert password_page.headers["Location"] == "/account/change-password"

    password_response = client.post(
        "/account/change-password",
        data={"new_password": "new-password123", "confirm_password": "new-password123"},
    )
    assert password_response.headers["Location"] == "/account/2fa"
    assert client.get("/account/2fa").status_code == 200
    with app.app_context():
        password_event = get_db().execute(
            """SELECT event_type, description FROM event_logs
            WHERE event_type = 'password_changed'
            ORDER BY log_id DESC LIMIT 1"""
        ).fetchone()
    assert tuple(password_event) == (
        "password_changed",
        "Changed account password",
    )

    client.get("/logout")
    subsequent_login = client.post(
        "/login", data={"username": "admin", "password": "new-password123"}
    )
    assert subsequent_login.headers["Location"] == "/account/2fa"
    assert client.get("/account/2fa").status_code == 200
