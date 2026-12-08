import base64
import io
import os
import secrets
import sqlite3
from datetime import timedelta
from functools import wraps

import pyotp
import qrcode
from flask import Flask, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from openpyxl import Workbook
from werkzeug.security import check_password_hash, generate_password_hash

from database import close_db, get_db, init_db, log_event, query_db
from items import add_item, add_supplier, adjust_quantity, remove_item, remove_supplier

ROLE_NAMES = ("admin", "manager", "employee", "viewer")

INVENTORY_PAGE_SIZE = 10
BACKUP_CODE_COUNT = 8  # Number of one-time backup codes issued per user - NL
TEMPORARY_PASSWORD_LENGTH = 12


# Render a TOTP provisioning URI as a base64 PNG the browser can show inline. - NL
def build_qr_code_data_uri(provisioning_uri):
    image = qrcode.make(provisioning_uri)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


# Create fresh single-use backup codes and return the plaintext values to show once. - NL
def generate_backup_codes():
    return [secrets.token_hex(5) for _ in range(BACKUP_CODE_COUNT)]


# Create the Flask app using a factory so tests can pass in custom config.
def create_app(test_config=None):
    # Use an instance folder for the SQLite database file.
    app = Flask(
        __name__,
        instance_relative_config=True,
        template_folder="template",
    )
    app.config.from_mapping(
        DATABASE=os.path.join(app.instance_path, "inventory.db"),
        SECRET_KEY="inventory-management-system-secret",
        PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
    )

    # Load environment settings when no explicit test config is supplied.
    if test_config is None:
        app.config.from_prefixed_env()
    else:
        app.config.update(test_config)

    # Ensure the instance directory exists before creating the database file.
    os.makedirs(app.instance_path, exist_ok=True)
    app.teardown_appcontext(close_db)

    # Guard app pages so only logged-in users can reach the inventory views.
    def login_required(view):
        @wraps(view)
        def wrapped_view(*args, **kwargs):
            if not session.get("user_id"):
                return redirect(url_for("login_page"))
            return view(*args, **kwargs)

        return wrapped_view

    # Look up the signed-in user's role each request so role changes apply immediately.
    def current_role():
        row = (
            get_db()
            .execute(
                """SELECT roles.role_name FROM user_roles
            JOIN roles ON roles.role_id = user_roles.role_id
            WHERE user_roles.user_id = ?""",
                (session.get("user_id"),),
            )
            .fetchone()
        )
        return row["role_name"] if row else "viewer"

    # Require login plus one of the listed roles; others get 403.
    def role_required(*allowed_roles):
        def decorator(view):
            @wraps(view)
            def wrapped_view(*args, **kwargs):
                if not session.get("user_id"):
                    return redirect(url_for("login_page"))
                if current_role() not in allowed_roles:
                    return "You do not have permission to access this page", 403
                return view(*args, **kwargs)

            return wrapped_view

        return decorator

    @app.context_processor
    def inject_role():
        if session.get("user_id"):
            return {"current_role": current_role()}
        return {"current_role": None}

    # Complete a login by populating the permanent session. - NL
    def finish_login(user_id, username, must_change_password):
        session.clear()
        session.permanent = True
        session["user_id"] = user_id
        session["username"] = username
        session["must_change_password"] = bool(must_change_password)

    # Consume a matching, unused backup code if the submitted value redeems one. - NL
    def redeem_backup_code(user_id, code):
        if not code:
            return False

        database = get_db()
        candidates = database.execute(
            """SELECT backup_code_id, code_hash FROM user_backup_codes
            WHERE user_id = ? AND used_at IS NULL""",
            (user_id,),
        ).fetchall()

        for candidate in candidates:
            if check_password_hash(candidate["code_hash"], code):
                database.execute(
                    "UPDATE user_backup_codes SET used_at = CURRENT_TIMESTAMP WHERE backup_code_id = ?",
                    (candidate["backup_code_id"],),
                )
                log_event(
                    "backup_code_used",
                    "Used a two-factor authentication backup code",
                    user_id=user_id,
                )
                database.commit()
                return True

        return False

    @app.get("/")
    @login_required
    def inventory_page():
        search_query = request.args.get("search", "").strip()
        search_condition = ""
        search_parameters = []
        if search_query:
            search_condition = """
                AND (
                    products.name LIKE ? COLLATE NOCASE
                    OR products.category LIKE ? COLLATE NOCASE
                    OR products.supplier_sku LIKE ? COLLATE NOCASE
                    OR suppliers.supplier_name LIKE ? COLLATE NOCASE
                )
            """
            search_term = f"%{search_query}%"
            search_parameters = [search_term] * 4

        total_items = query_db(
            f"""SELECT COUNT(*) AS total
            FROM products
            LEFT JOIN suppliers ON suppliers.supplier_id = products.supplier_id
            WHERE products.status = 'active' {search_condition}""",
            search_parameters,
        )[0]["total"]
        page_count = max(
            1, (total_items + INVENTORY_PAGE_SIZE - 1) // INVENTORY_PAGE_SIZE
        )
        page = request.args.get("page", 1, type=int) or 1
        page = min(max(page, 1), page_count)

        inventory = query_db(f"""
            SELECT products.product_id, products.name, products.category,
                   products.price, inventory.quantity,
                   inventory.low_stock_threshold,
                   products.supplier_id,
                   products.supplier_sku,
                   suppliers.supplier_name,
                   suppliers.contact_email,
                   suppliers.contact_phone,
                                     (SELECT reorders.quantity_ordered
                                        FROM reorders
                                        WHERE reorders.product_id = products.product_id
                                            AND reorders.status = 'pending'
                                        ORDER BY reorders.reorder_id
                                        LIMIT 1) AS pending_order_quantity
            FROM products
            JOIN inventory ON inventory.product_id = products.product_id
            LEFT JOIN suppliers ON suppliers.supplier_id = products.supplier_id
            WHERE products.status = 'active' {search_condition}
            ORDER BY products.name COLLATE NOCASE, products.product_id
            LIMIT ? OFFSET ?
            """,
            search_parameters + [INVENTORY_PAGE_SIZE, (page - 1) * INVENTORY_PAGE_SIZE],
        )
        return render_template(
            "inventory.html",
            inventory=inventory,
            total_items=total_items,
            page=page,
            page_count=page_count,
            search_query=search_query,
        )

    @app.route(
        "/shipping-control", methods=["GET", "POST"], endpoint="stock_planning_legacy"
    )
    @app.route("/stock-planning", methods=["GET", "POST"])
    @role_required("admin", "manager")
    def stock_planning_page():
        if request.method == "POST":
            try:
                product_id = int(request.form.get("product_id", ""))
                low_stock_threshold = int(request.form.get("low_stock_threshold", ""))
                reorder_amount = int(request.form.get("reorder_amount", ""))
                if low_stock_threshold < 0 or reorder_amount < 0:
                    raise ValueError
            except (TypeError, ValueError):
                return "Invalid stock planning settings", 400

            database = get_db()
            result = database.execute(
                """UPDATE inventory
                SET low_stock_threshold = ?, reorder_amount = ?
                WHERE product_id = ? AND EXISTS (
                    SELECT 1 FROM products
                    WHERE products.product_id = inventory.product_id
                      AND products.status = 'active'
                )""",
                (low_stock_threshold, reorder_amount, product_id),
            )
            if result.rowcount == 0:
                return "Invalid inventory item", 400
            log_event(
                "stock_planning_updated",
                f"Updated stock planning settings for product {product_id}: "
                f"low-stock threshold {low_stock_threshold}, "
                f"reorder amount {reorder_amount}",
            )
            database.commit()
            return redirect(
                url_for("stock_planning_page", product_id=product_id, updated=1)
            )

        items = query_db("""
            SELECT products.product_id, products.name,
                   inventory.low_stock_threshold, inventory.reorder_amount
            FROM products
            JOIN inventory ON inventory.product_id = products.product_id
            WHERE products.status = 'active'
            ORDER BY products.name COLLATE NOCASE
            """)
        selected_product_id = request.args.get("product_id", type=int)
        selected_item = next(
            (item for item in items if item["product_id"] == selected_product_id),
            items[0] if items else None,
        )
        return render_template(
            "stock_planning.html",
            items=items,
            selected_item=selected_item,
            updated=request.args.get("updated") == "1",
        )

    # Show queued orders and optionally open the manual-order form.
    @app.get("/reorders")
    @role_required("admin", "manager")
    def reorder_page():
        database = get_db()
        selected_item = None
        selected_product_id = request.args.get("product_id", type=int)
        # Manual ordering may select any active item, not only low-stock items.
        manual_order = request.args.get("manual") == "1"
        if selected_product_id is not None:
            selected_item = database.execute(
                """
            SELECT products.product_id, products.name, inventory.quantity,
                   inventory.low_stock_threshold, inventory.reorder_amount
            FROM products
            JOIN inventory ON inventory.product_id = products.product_id
            WHERE products.status = 'active'
              AND products.product_id = ?
              AND (? OR inventory.quantity <= inventory.low_stock_threshold)
            """,
                (selected_product_id, manual_order),
            ).fetchone()
        manual_items = []
        if manual_order:
            # Populate the selector only when manual ordering was requested.
            manual_items = database.execute(
                """
                SELECT products.product_id, products.name, inventory.quantity
                FROM products
                JOIN inventory ON inventory.product_id = products.product_id
                WHERE products.status = 'active'
                ORDER BY products.name COLLATE NOCASE
                """
            ).fetchall()
        queued_orders = database.execute(
            """
            SELECT reorders.reorder_id, reorders.product_id,
                   products.name, reorders.quantity_ordered,
                   reorders.reorder_date, reorders.status,
                   suppliers.supplier_name, suppliers.contact_email,
                   suppliers.contact_phone
            FROM reorders
            JOIN products ON products.product_id = reorders.product_id
            LEFT JOIN suppliers ON suppliers.supplier_id = products.supplier_id
            WHERE reorders.status IN ('pending', 'ordered')
            ORDER BY reorders.reorder_date DESC, reorders.reorder_id DESC
            """
        ).fetchall()
        return render_template(
            "reorders.html",
            selected_item=selected_item,
            manual_items=manual_items,
            manual_order=manual_order,
            queued_orders=queued_orders,
        )

    # Download the queued orders as an Excel workbook.
    @app.get("/reorders/export")
    @role_required("admin", "manager")
    def export_reorders():
        rows = get_db().execute(
            """
            SELECT reorders.reorder_id, products.name, reorders.quantity_ordered,
                   reorders.reorder_date, reorders.status,
                   suppliers.supplier_name, suppliers.contact_email,
                   suppliers.contact_phone
            FROM reorders
            JOIN products ON products.product_id = reorders.product_id
            LEFT JOIN suppliers ON suppliers.supplier_id = products.supplier_id
            WHERE reorders.status IN ('pending', 'ordered')
            ORDER BY reorders.reorder_date DESC, reorders.reorder_id DESC
            """
        ).fetchall()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Reorders"
        sheet.append(["Order ID", "Item", "Quantity", "Queued", "Status",
                      "Supplier", "Supplier email", "Supplier phone"])
        for row in rows:
            sheet.append(list(row))
        # Force text cells to stay literal so values like "=1+1" never become formulas.
        for sheet_row in sheet.iter_rows(min_row=2):
            for cell in sheet_row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
        output = io.BytesIO()
        workbook.save(output)
        output.seek(0)
        return send_file(
            output,
            as_attachment=True,
            download_name="reorders.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    # Queue one reorder using either the configured automatic amount or a manual amount.
    @app.post("/reorders")
    @role_required("admin", "manager")
    def queue_reorder():
        try:
            product_id = int(request.form.get("product_id", ""))
        except (TypeError, ValueError):
            return "Please select a valid inventory item before placing an order.", 400

        database = get_db()
        item = database.execute(
            """
            SELECT products.name, inventory.quantity, inventory.low_stock_threshold,
                   inventory.reorder_amount
            FROM products
            JOIN inventory ON inventory.product_id = products.product_id
            WHERE products.product_id = ? AND products.status = 'active'
            """,
            (product_id,),
        ).fetchone()

        if item is None:
            return "The selected product could not be found or is no longer available.", 404

        # Manual orders intentionally skip the low-stock check; active-order and
        # positive-quantity validation below still apply to every order.
        # The checkbox selects a saved automatic amount; otherwise use the custom quantity.
        use_automatic_amount = request.form.get("automatic_amount") == "1"
        if use_automatic_amount:
            try:
                quantity_ordered = int(request.form.get("automatic_reorder_amount", ""))
            except (TypeError, ValueError):
                return "Please enter a valid whole number for the automatic reorder amount.", 400
        else:
            try:
                quantity_ordered = int(request.form.get("quantity_ordered", ""))
            except (TypeError, ValueError):
                return "Please enter a valid whole number for the order quantity.", 400
        # Both manual and automatic quantities must satisfy the positive-order constraint.
        if quantity_ordered <= 0:
            return "Order quantity must be greater than zero. Please enter at least 1 item.", 400

        active_order = database.execute(
            """
            SELECT 1 FROM reorders
            WHERE product_id = ? AND status IN ('pending', 'ordered')
            """,
            (product_id,),
        ).fetchone()
        if active_order is not None:
            flash(
                "An active reorder already exists for this item. Please cancel or complete it before creating another.",
                "error",
            )
            return redirect(url_for(
                "reorder_page",
                product_id=product_id,
                manual="1" if request.form.get("manual_order") == "1" else None,
            ))
        # Save the automatic amount only after all validation passes.
        if use_automatic_amount:
            database.execute(
                "UPDATE inventory SET reorder_amount = ? WHERE product_id = ?",
                (quantity_ordered, product_id),
            )

        database.execute(
            """
            INSERT INTO reorders (product_id, quantity_ordered, status)
            VALUES (?, ?, 'pending')
            """,
            (product_id, quantity_ordered),
        )
        if use_automatic_amount and item["reorder_amount"] != quantity_ordered:
            log_event(
                "stock_planning_updated",
                f"Updated automatic reorder amount for {item['name']} from "
                f"{item['reorder_amount']} to {quantity_ordered}",
            )
        log_event(
            "reorder_queued",
            f"Queued reorder for {item['name']} ({quantity_ordered} units)",
        )
        database.commit()
        return redirect(url_for("reorder_page"))

    # Cancel a pending or ordered reorder from the queue.
    @app.post("/reorders/<int:reorder_id>/cancel")
    @role_required("admin", "manager")
    def cancel_reorder(reorder_id):
        database = get_db()
        order = database.execute(
            """
            SELECT reorders.reorder_id, products.name
            FROM reorders
            JOIN products ON products.product_id = reorders.product_id
            WHERE reorders.reorder_id = ?
              AND reorders.status IN ('pending', 'ordered')
            """,
            (reorder_id,),
        ).fetchone()
        if order is None:
            return "Queued order not found. It may already be cancelled or completed.", 404

        database.execute(
            "UPDATE reorders SET status = 'cancelled' WHERE reorder_id = ?",
            (reorder_id,),
        )
        log_event(
            "reorder_cancelled",
            f"Cancelled reorder for {order['name']}",
        )
        database.commit()
        return redirect(url_for("reorder_page"))

    # Complete a queued reorder and record the action in the event log.
    @app.post("/reorders/<int:reorder_id>/complete")
    @role_required("admin", "manager")
    def complete_reorder(reorder_id):
        database = get_db()

        order = database.execute(
            """
            SELECT reorders.reorder_id, reorders.product_id,
                   reorders.quantity_ordered, products.name
            FROM reorders
            JOIN products ON products.product_id = reorders.product_id
            WHERE reorders.reorder_id = ?
              AND reorders.status IN ('pending', 'ordered')
            """,
            (reorder_id,),
        ).fetchone()

        if order is None:
            return "Queued order not found or already completed.", 404

        database.execute("BEGIN IMMEDIATE")
        try:
            inventory = database.execute(
                "SELECT quantity FROM inventory WHERE product_id = ?",
                (order["product_id"],),
            ).fetchone()
            if inventory is None:
                raise ValueError(f"No inventory record found for product {order['product_id']}")

            database.execute(
                """
                UPDATE inventory
                SET quantity = quantity + ?
                WHERE product_id = ?
                """,
                (order["quantity_ordered"], order["product_id"]),
            )
            database.execute(
                """
                INSERT INTO inventory_transactions
                    (product_id, user_id, quantity_change, transaction_type)
                VALUES (?, ?, ?, 'reorder')
                """,
                (
                    order["product_id"],
                    session["user_id"],
                    order["quantity_ordered"],
                ),
            )
            database.execute(
                """UPDATE reorders
                SET status = 'received'
                WHERE reorder_id = ?""",
                (reorder_id,),
            )
            log_event(
                "reorder_completed",
                f"Completed reorder for {order['name']} "
                f"({order['quantity_ordered']} units)",
            )
            database.commit()
        except Exception:
            database.rollback()
            raise

        flash(
            f"Order completed: added {order['quantity_ordered']} units of "
            f"{order['name']} to inventory.",
            "success",
        )
        return redirect(url_for("reorder_page"))

    # Adjust stock from the inventory page.
    @app.post("/adjust-stock")
    @role_required("admin", "manager", "employee")
    def adjust_stock():
        try:
            # The dialog sends a signed amount: positive for adding and negative for removing.
            product_id = int(request.form.get("product_id", ""))
            quantity_change = int(request.form.get("quantity_change", ""))
            if quantity_change == 0:
                raise ValueError("Invalid quantity change")
            adjust_quantity(product_id, quantity_change, session["user_id"])
        except (TypeError, ValueError) as error:
            return str(error), 400

        return redirect(url_for("inventory_page"))

    # Render the login screen and redirect already-signed-in users home.
    @app.get("/login")
    def login_page():
        if session.get("user_id"):
            return redirect(url_for("inventory_page"))
        return render_template(
            "login.html", error=None, expired=session.pop("expired", False)
        )

    # Validate the posted username and password against the seeded admin account.
    @app.post("/login")
    def login():
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        user = (
            get_db()
            .execute(
                """SELECT users.user_id, users.username, users.password_hash,
                          COALESCE(user_2fa.is_enabled, 0) AS is_enabled,
                          users.must_change_password
                FROM users
                LEFT JOIN user_2fa ON user_2fa.user_id = users.user_id
                WHERE users.username = ?""",
                (username,),
            )
            .fetchone()
        )

        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            if user["is_enabled"]:
                # Hold the login until a valid authenticator code is provided. - NL
                session["pending_2fa_user_id"] = user["user_id"]
                return redirect(url_for("verify_2fa_page"))

            finish_login(
                user["user_id"], user["username"], user["must_change_password"]
            )

            return redirect(url_for("account_2fa_page"))

        return render_template("login.html", error="Invalid username or password"), 401

    def render_users_page(
        message=None, error=None, temporary_password=None, created_username=None
    ):
        users = query_db(
            """SELECT users.user_id, users.username,
                      COALESCE(roles.role_name, 'viewer') AS role_name
            FROM users
            LEFT JOIN user_roles ON user_roles.user_id = users.user_id
            LEFT JOIN roles ON roles.role_id = user_roles.role_id
            ORDER BY users.username COLLATE NOCASE"""
        )
        return render_template(
            "users.html",
            users=users,
            roles=ROLE_NAMES,
            message=message,
            error=error,
            temporary_password=temporary_password,
            created_username=created_username,
        )

    # Admin-only user management: create accounts from the add-user dialog.
    @app.route("/users", methods=["GET", "POST"])
    @role_required("admin")
    def users_page():
        if request.method == "GET":
            return render_users_page(
                message=request.args.get("message"),
                error=request.args.get("error"),
            )

        username = request.form.get("username", "").strip()
        new_role = request.form.get("role", "")
        if not username:
            return render_users_page(
                error="Enter a user name to create the account."
            ), 400
        if len(username) > 80:
            return render_users_page(
                error="User name must be 80 characters or fewer."
            ), 400
        if new_role not in ROLE_NAMES:
            return render_users_page(error="Select a valid role for the account."), 400

        temporary_password = secrets.token_urlsafe(TEMPORARY_PASSWORD_LENGTH)[
            :TEMPORARY_PASSWORD_LENGTH
        ]
        database = get_db()
        try:
            cursor = database.execute(
                """INSERT INTO users (username, password_hash, must_change_password)
                VALUES (?, ?, 1)""",
                (username, generate_password_hash(temporary_password)),
            )
            database.execute(
                """INSERT INTO user_roles (user_id, role_id)
                SELECT ?, role_id FROM roles WHERE role_name = ?""",
                (cursor.lastrowid, new_role),
            )
            log_event(
                "account_created",
                f"Created account {username} with {new_role} role",
            )
            database.commit()
        except sqlite3.IntegrityError:
            database.rollback()
            return render_users_page(error="That user name is already in use."), 409

        return render_users_page(
            temporary_password=temporary_password,
            created_username=username,
        )

    @app.post("/users/<int:user_id>/role")
    @role_required("admin")
    def update_user_role(user_id):
        new_role = request.form.get("role", "")
        if new_role not in ROLE_NAMES:
            return redirect(url_for("users_page", error="Invalid role."))

        database = get_db()
        target = database.execute(
            "SELECT username FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        if target is None:
            return "User not found", 404

        if user_id == session["user_id"] and new_role != "admin":
            return redirect(
                url_for(
                    "users_page", error="You cannot remove your own administrator role."
                )
            )

        old = database.execute(
            """SELECT roles.role_name FROM user_roles
            JOIN roles ON roles.role_id = user_roles.role_id
            WHERE user_roles.user_id = ?""",
            (user_id,),
        ).fetchone()
        old_role = old["role_name"] if old else "viewer"

        # Never leave the system without an administrator.
        if old_role == "admin" and new_role != "admin":
            admin_count = database.execute(
                """SELECT COUNT(*) FROM user_roles
                JOIN roles ON roles.role_id = user_roles.role_id
                WHERE roles.role_name = 'admin'"""
            ).fetchone()[0]
            if admin_count <= 1:
                return redirect(
                    url_for(
                        "users_page", error="At least one administrator is required."
                    )
                )

        database.execute("DELETE FROM user_roles WHERE user_id = ?", (user_id,))
        database.execute(
            """INSERT INTO user_roles (user_id, role_id)
            SELECT ?, role_id FROM roles WHERE role_name = ?""",
            (user_id, new_role),
        )
        log_event(
            "role_changed",
            f"Changed role for {target['username']} from {old_role} to {new_role}",
        )
        database.commit()
        return redirect(
            url_for("users_page", message=f"{target['username']} is now {new_role}.")
        )

    @app.post("/users/<int:user_id>/delete")
    @role_required("admin")
    def delete_user(user_id):
        if user_id == session["user_id"]:
            return redirect(
                url_for("users_page", error="You cannot delete your own account.")
            )

        database = get_db()
        target = database.execute(
            """SELECT users.username,
                      COALESCE(roles.role_name, 'viewer') AS role_name
            FROM users
            LEFT JOIN user_roles ON user_roles.user_id = users.user_id
            LEFT JOIN roles ON roles.role_id = user_roles.role_id
            WHERE users.user_id = ?""",
            (user_id,),
        ).fetchone()
        if target is None:
            return "User not found", 404

        if target["role_name"] == "admin":
            admin_count = database.execute(
                """SELECT COUNT(*) FROM user_roles
                JOIN roles ON roles.role_id = user_roles.role_id
                WHERE roles.role_name = 'admin'"""
            ).fetchone()[0]
            if admin_count <= 1:
                return redirect(
                    url_for(
                        "users_page", error="At least one administrator is required."
                    )
                )

        log_event("account_deleted", f"Deleted account {target['username']}")
        database.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        database.commit()
        return redirect(
            url_for("users_page", message=f"{target['username']} was deleted.")
        )

    # Show the authenticator code prompt for a password-verified, pending login. - NL
    @app.get("/login/2fa")
    def verify_2fa_page():
        if not session.get("pending_2fa_user_id"):
            return redirect(url_for("login_page"))
        return render_template("verify_2fa.html", error=None)

    # Check the submitted authenticator or backup code and finish the login. - NL
    @app.post("/login/2fa")
    def verify_2fa():
        pending_user_id = session.get("pending_2fa_user_id")
        if not pending_user_id:
            return redirect(url_for("login_page"))

        code = request.form.get("code", "").strip()
        user = (
            get_db()
            .execute(
                """SELECT users.user_id, users.username, user_2fa.secret_key,
                          users.must_change_password
                FROM users
                LEFT JOIN user_2fa ON user_2fa.user_id = users.user_id
                WHERE users.user_id = ?""",
                (pending_user_id,),
            )
            .fetchone()
        )

        if (
            user
            and user["secret_key"]
            and pyotp.TOTP(user["secret_key"]).verify(code, valid_window=1)
        ):
            finish_login(
                user["user_id"], user["username"], user["must_change_password"]
            )
            return redirect(url_for("inventory_page"))

        if user and redeem_backup_code(user["user_id"], code):
            finish_login(
                user["user_id"], user["username"], user["must_change_password"]
            )
            return redirect(url_for("inventory_page"))

        return render_template(
            "verify_2fa.html", error="Invalid authentication code"
        ), 401

    # Ensure the session is cleared when the user logs out.
    @app.get("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login_page"))

    # Keep partially authenticated sessions on the 2FA challenge until verified. - NL
    @app.before_request
    def require_two_factor_verification():
        if not session.get("pending_2fa_user_id"):
            return None

        allowed_endpoints = {"verify_2fa_page", "verify_2fa", "logout"}
        if request.path.startswith("/static") or request.endpoint in allowed_endpoints:
            return None

        return redirect(url_for("verify_2fa_page"))

    # Mark the session as expired before sending the user back to login.
    @app.before_request
    def handle_expired_session():
        # Pending-2FA endpoints are exempt since the user isn't fully logged in yet. - NL
        if request.endpoint in {
            "login",
            "login_page",
            "logout",
            "verify_2fa_page",
            "verify_2fa",
        }:
            return None
        if request.path.startswith("/static"):
            return None
        if not session.get("user_id") and request.endpoint is not None:
            session["expired"] = True
            return redirect(url_for("login_page"))

    # Block every other page until a required password change is completed. - NL
    @app.before_request
    def require_password_change():
        allowed_endpoints = {"change_password_page", "change_password", "logout"}
        if request.path.startswith("/static") or request.endpoint in allowed_endpoints:
            return None
        if session.get("user_id") and session.get("must_change_password"):
            return redirect(url_for("change_password_page"))

    # Protect the add-item page and accept new inventory submissions.
    @app.route("/add-item", methods=["GET", "POST"])
    @role_required("admin", "manager")
    def add_item_page():
        if request.method == "POST":
            form = request.form
            errors = {}
            name = (form.get("name") or "").strip()
            if not name:
                errors["name"] = "Item name is required."
            elif query_db(
                "SELECT 1 FROM products WHERE name = ? COLLATE NOCASE", (name,)
            ):
                errors["name"] = "An item with this name already exists."

            if form.get("category") not in (
                "board_game", "card_game", "dice", "miniature"
            ):
                errors["category"] = "Category is required."

            price = None
            if not (form.get("price") or "").strip():
                errors["price"] = "Price is required."
            else:
                try:
                    price = float(form["price"])
                    if not price > 0:
                        errors["price"] = "Price must be greater than 0."
                except ValueError:
                    errors["price"] = "Price must be a number."

            quantity = None
            if not (form.get("quantity") or "").strip():
                errors["quantity"] = "Quantity is required."
            else:
                try:
                    quantity = int(form["quantity"])
                    if quantity < 0:
                        errors["quantity"] = "Quantity cannot be negative."
                except ValueError:
                    errors["quantity"] = "Quantity must be a whole number."

            low_stock_threshold = None
            if not (form.get("low_stock_threshold") or "").strip():
                errors["low_stock_threshold"] = "Low-stock threshold is required."
            else:
                try:
                    low_stock_threshold = int(form["low_stock_threshold"])
                    if low_stock_threshold < 0:
                        errors["low_stock_threshold"] = "Low-stock threshold cannot be negative."
                except ValueError:
                    errors["low_stock_threshold"] = "Low-stock threshold must be a whole number."

            supplier_id = None
            if form.get("supplier_id"):
                try:
                    supplier_id = int(form["supplier_id"])
                except ValueError:
                    errors["supplier_id"] = "Select a valid supplier."

            if not errors:
                try:
                    add_item(
                        name=name,
                        category=form["category"],
                        description=(form.get("description") or "").strip() or None,
                        price=price,
                        quantity=quantity,
                        low_stock_threshold=low_stock_threshold,
                        user_id=session["user_id"],
                        supplier_id=supplier_id,
                    )
                except sqlite3.IntegrityError:
                    errors["name"] = "An item with this name already exists."
                except ValueError:
                    errors["supplier_id"] = "Select a valid supplier."

            if errors:
                suppliers = query_db(
                    "SELECT supplier_id, supplier_name FROM suppliers ORDER BY supplier_name COLLATE NOCASE"
                )
                return (
                    render_template(
                        "add_item.html",
                        suppliers=suppliers,
                        errors=errors,
                        form=form,
                    ),
                    400,
                )

            # Keep the user on the add form so another item can be entered immediately.
            flash("Item added to the inventory.", "success")
            return redirect(url_for("add_item_page"))
        suppliers = query_db(
            "SELECT supplier_id, supplier_name FROM suppliers ORDER BY supplier_name COLLATE NOCASE"
        )
        return render_template("add_item.html", suppliers=suppliers)

    @app.route("/manage-suppliers", methods=["GET", "POST"])
    @app.route("/suppliers", methods=["GET", "POST"])
    @role_required("admin", "manager")
    def manage_suppliers_page():
        if request.method == "POST":
            action = request.form.get("action", "add")
            try:
                if action == "remove":
                    # The form submits the selected dropdown value as the supplier ID.
                    remove_supplier(int(request.form.get("supplier_id", "")))
                    flash("Supplier removed.", "success")
                else:
                    supplier_name = request.form.get("supplier_name", "").strip()
                    contact_email = request.form.get("contact_email", "").strip()
                    contact_phone = request.form.get("contact_phone", "").strip()
                    if not supplier_name or not contact_email or not contact_phone:
                        raise ValueError("All supplier fields are required.")
                    # Reject matching identity or contact information before insertion.
                    duplicate = get_db().execute(
                        """
                        SELECT 1 FROM suppliers
                        WHERE supplier_name = ? COLLATE NOCASE
                           OR contact_email = ? COLLATE NOCASE
                           OR contact_phone = ?
                        """,
                        (supplier_name, contact_email, contact_phone),
                    ).fetchone()
                    if duplicate:
                        raise ValueError("A supplier with that information already exists.")
                    add_supplier(supplier_name, contact_email, contact_phone)
                    flash("Supplier added.", "success")
            except (TypeError, ValueError, sqlite3.IntegrityError) as error:
                get_db().rollback()
                flash(str(error) or "Unable to update suppliers.", "error")
            return redirect(url_for("manage_suppliers_page"))

        suppliers = query_db(
            """
            SELECT supplier_id, supplier_name, contact_email, contact_phone
            FROM suppliers
            ORDER BY supplier_name COLLATE NOCASE
            """
        )
        return render_template("manage_suppliers.html", suppliers=suppliers)

    # Show active items that can be selected for removal.
    @app.get("/remove-item")
    @role_required("admin")
    def remove_item_page():
        items = query_db("""
            SELECT product_id, name
            FROM products
            WHERE status = 'active'
            ORDER BY name COLLATE NOCASE
            """)
        return render_template("remove_item.html", items=items)

    # Delete the selected item and return to the removal form with confirmation.
    @app.post("/remove-item")
    @role_required("admin")
    def remove_item_action():
        try:
            product_id = int(request.form.get("product_id", ""))
            remove_item(product_id)
        except (TypeError, ValueError):
            items = query_db("""
                SELECT product_id, name
                FROM products
                WHERE status = 'active'
                ORDER BY name COLLATE NOCASE
                """)
            flash("Unable to remove the item. Select a valid inventory item and try again.", "error")
            return render_template("remove_item.html", items=items), 400

        # Preserve the confirmation across the redirect back to the removal form.
        flash("Item removed from the inventory.", "success")
        return redirect(url_for("remove_item_page"))

    # Prompt for a new password when the account is flagged for a forced change. - NL
    @app.get("/account/change-password")
    @login_required
    def change_password_page():
        return render_template("change_password.html", error=None)

    # Apply the new password and clear the forced-change flag. - NL
    @app.post("/account/change-password")
    @login_required
    def change_password():
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(new_password) < 8 or new_password != confirm_password:
            return render_template(
                "change_password.html",
                error="Passwords must match and be at least 8 characters",
            ), 400

        database = get_db()
        database.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE user_id = ?",
            (generate_password_hash(new_password), session["user_id"]),
        )
        log_event("password_changed", "Changed account password")
        database.commit()
        session["must_change_password"] = False
        two_factor = database.execute(
            "SELECT is_enabled FROM user_2fa WHERE user_id = ?",
            (session["user_id"],),
        ).fetchone()
        if not two_factor or not two_factor["is_enabled"]:
            # Send users without enabled 2FA to enrollment after a password change. - NL
            return redirect(url_for("account_2fa_page"))
        return redirect(url_for("inventory_page"))

    # Show current 2FA status and, when not yet enabled, a QR code to scan. - NL
    @app.get("/account/2fa")
    @login_required
    def account_2fa_page():
        database = get_db()
        user = database.execute(
            """SELECT users.username, user_2fa.secret_key,
                      COALESCE(user_2fa.is_enabled, 0) AS is_enabled
            FROM users
            LEFT JOIN user_2fa ON user_2fa.user_id = users.user_id
            WHERE users.user_id = ?""",
            (session["user_id"],),
        ).fetchone()

        if user["is_enabled"]:
            return render_template(
                "account_2fa.html", enabled=True, qr_code=None, secret=None, error=None
            )

        # Reuse a secret already generated for an in-progress enrollment. - NL
        secret = user["secret_key"] or pyotp.random_base32()
        if not user["secret_key"]:
            database.execute(
                """INSERT INTO user_2fa (user_id, secret_key) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    secret_key = excluded.secret_key,
                    updated_at = CURRENT_TIMESTAMP""",
                (session["user_id"], secret),
            )
            log_event(
                "two_factor_setup_started",
                "Started two-factor authentication setup",
            )
            database.commit()

        provisioning_uri = pyotp.TOTP(secret).provisioning_uri(
            name=user["username"], issuer_name="Inventory Management System"
        )
        return render_template(
            "account_2fa.html",
            enabled=False,
            qr_code=build_qr_code_data_uri(provisioning_uri),
            secret=secret,
            error=None,
        )

    # Confirm enrollment by checking a live code, then issue one-time backup codes. - NL
    @app.post("/account/2fa/enable")
    @login_required
    def account_2fa_enable():
        database = get_db()
        user = database.execute(
            """SELECT users.username, user_2fa.secret_key
            FROM users
            LEFT JOIN user_2fa ON user_2fa.user_id = users.user_id
            WHERE users.user_id = ?""",
            (session["user_id"],),
        ).fetchone()

        code = request.form.get("code", "").strip()
        if not user or not user["secret_key"]:
            return redirect(url_for("account_2fa_page"))

        if not pyotp.TOTP(user["secret_key"]).verify(code, valid_window=1):
            provisioning_uri = pyotp.TOTP(user["secret_key"]).provisioning_uri(
                name=user["username"], issuer_name="Inventory Management System"
            )
            return render_template(
                "account_2fa.html",
                enabled=False,
                qr_code=build_qr_code_data_uri(provisioning_uri),
                secret=user["secret_key"],
                error="Invalid authentication code",
            ), 400

        backup_codes = generate_backup_codes()
        database.execute(
            """UPDATE user_2fa
            SET is_enabled = 1, confirmed_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?""",
            (session["user_id"],),
        )
        database.execute(
            "DELETE FROM user_backup_codes WHERE user_id = ?", (session["user_id"],)
        )
        database.executemany(
            "INSERT INTO user_backup_codes (user_id, code_hash) VALUES (?, ?)",
            [
                (session["user_id"], generate_password_hash(backup_code))
                for backup_code in backup_codes
            ],
        )
        log_event(
            "two_factor_enabled",
            "Enabled two-factor authentication and generated backup codes",
        )
        database.commit()

        return render_template(
            "account_2fa_backup_codes.html", backup_codes=backup_codes
        )

    # Turn 2FA off after re-checking the account password and wipe stored secrets. - NL
    @app.post("/account/2fa/disable")
    @login_required
    def account_2fa_disable():
        database = get_db()
        user = database.execute(
            "SELECT password_hash FROM users WHERE user_id = ?", (session["user_id"],)
        ).fetchone()

        password = request.form.get("password", "")
        if not check_password_hash(user["password_hash"], password):
            return render_template(
                "account_2fa.html",
                enabled=True,
                qr_code=None,
                secret=None,
                error="Incorrect password",
            ), 401

        database.execute(
            """UPDATE user_2fa
            SET secret_key = NULL, is_enabled = 0, confirmed_at = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?""",
            (session["user_id"],),
        )
        database.execute(
            "DELETE FROM user_backup_codes WHERE user_id = ?", (session["user_id"],)
        )
        log_event("two_factor_disabled", "Disabled two-factor authentication")
        database.commit()
        return redirect(url_for("account_2fa_page"))

    # CLI helper to initialize the SQLite schema.
    @app.cli.command("init-db")
    def init_db_command():
        init_db()
        print("Database initialized.")

    # Quick terminal check to confirm the app can reach the database.
    @app.cli.command("test-db-connection")
    def test_db_connection_command():
        try:
            get_db().execute("SELECT 1").fetchone()
            print("connected")
        except Exception:
            print("not connected")

    # Simple health check for the Flask app and SQLite connection.
    @app.get("/api/health")
    def health():
        try:
            get_db().execute("SELECT 1").fetchone()
            return jsonify({"status": "ok", "database": "connected"})
        except Exception:
            return jsonify({"status": "error", "database": "not connected"}), 500

    # Simple HTTP endpoint for a database connectivity check.
    @app.get("/api/db-status")
    def db_status():
        try:
            get_db().execute("SELECT 1").fetchone()
            return jsonify({"status": "connected"})
        except Exception:
            return jsonify({"status": "not connected"}), 500

    return app


# Build the application instance used when running the file directly.
app = create_app()


if __name__ == "__main__":
    app.run()
