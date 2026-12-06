"""SQLite persistence layer.

Plain sqlite3 with per-call connections (WAL mode): cheap, safe across
threads (handlers run via anyio worker threads and asyncio tasks), and
good enough for a single-node, light dashboard service.
"""

import json
import logging
import os
import secrets
import sqlite3
import hashlib
import time
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger("epidash.store")

_SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "schema.sql")

CHART_KINDS = (
    "line", "bar", "pie", "scatter", "area", "histogram", "box", "heatmap",
    "kpi", "table", "choropleth", "markdown",
)

DATA_SOURCE_KINDS = ("url_json", "url_csv", "postgres")

# Chart kinds rendered as narrative blocks instead of plots.
MARKDOWN_MAX_CHARS = 10_000


def validate_chart_data(kind: str, data: dict) -> None:
    """Validate the per-kind data envelope; raise ValueError when malformed."""
    if not isinstance(data, dict):
        raise ValueError("data must be a JSON object")

    if kind in ("line", "bar", "pie", "scatter", "area", "histogram", "box", "heatmap", "table"):
        columns = data.get("columns")
        rows = data.get("rows")
        if not isinstance(columns, list) or not all(isinstance(c, str) for c in columns):
            raise ValueError(
                f"'{kind}' data needs 'columns': a list of column-name strings"
            )
        if not isinstance(rows, list) or not all(isinstance(r, list) for r in rows):
            raise ValueError(f"'{kind}' data needs 'rows': a list of row arrays")
        for i, row in enumerate(rows):
            if len(row) != len(columns):
                raise ValueError(
                    f"row {i} has {len(row)} values but there are "
                    f"{len(columns)} columns"
                )
    elif kind == "kpi":
        if "value" not in data:
            raise ValueError("'kpi' data needs a 'value' (number or string)")
    elif kind == "choropleth":
        values = data.get("values")
        if not isinstance(values, dict) or not values:
            raise ValueError(
                "'choropleth' data needs 'values': a non-empty object mapping "
                "UF code (e.g. 'SP', 'RJ') to a number"
            )
        for code, value in values.items():
            if not isinstance(code, str) or len(code) != 2 or not isinstance(value, (int, float)):
                raise ValueError(
                    "'choropleth' values must map two-letter UF codes to numbers"
                )
    elif kind == "markdown":
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("'markdown' data needs 'text': a non-empty string")
        if len(text) > MARKDOWN_MAX_CHARS:
            raise ValueError(
                f"'markdown' text is too long ({len(text)} chars; "
                f"max {MARKDOWN_MAX_CHARS})"
            )


def hash_key(raw_key: str) -> str:
    """SHA-256 of the raw control key (the plaintext is never stored)."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _loads(raw: Any) -> Any:
    if raw is None or raw == "":
        return {}
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


class Store:
    """All database access for EpiDash."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        directory = os.path.dirname(db_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._init_schema()

    @contextmanager
    def conn(self):
        """Short-lived connection with WAL and foreign keys enabled."""
        con = sqlite3.connect(self.db_path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA foreign_keys=ON")
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def _init_schema(self) -> None:
        with open(_SCHEMA_PATH, encoding="utf-8") as f:
            schema = f.read()
        with self.conn() as con:
            con.executescript(schema)
            self._migrate(con)

    @staticmethod
    def _migrate(con: sqlite3.Connection) -> None:
        """Idempotent in-place migrations for databases created before a
        schema change (CREATE TABLE IF NOT EXISTS alone won't add columns)."""
        columns = {r["name"] for r in con.execute("PRAGMA table_info(dashboards)")}
        if "created_by" not in columns:
            con.execute(
                "ALTER TABLE dashboards ADD COLUMN created_by TEXT NOT NULL DEFAULT ''"
            )
        columns = {r["name"] for r in con.execute("PRAGMA table_info(tweaks)")}
        if "kind" not in columns:
            # CHECK constraints can't be added via ALTER TABLE; plain column.
            con.execute(
                "ALTER TABLE tweaks ADD COLUMN kind TEXT NOT NULL DEFAULT 'tweak'"
            )
        Store._relax_charts_kind_check(con)
        Store._relax_data_sources_kind_check(con)
        columns = {r["name"] for r in con.execute("PRAGMA table_info(dashboards)")}
        if "visibility" not in columns:
            con.execute(
                "ALTER TABLE dashboards ADD COLUMN visibility TEXT"
                " NOT NULL DEFAULT 'public'"
            )
        columns = {r["name"] for r in con.execute("PRAGMA table_info(tweaks)")}
        if "viewer_id" not in columns:
            con.execute("ALTER TABLE tweaks ADD COLUMN viewer_id INTEGER")
        columns = {r["name"] for r in con.execute("PRAGMA table_info(dashboards)")}
        if "language" not in columns:
            con.execute(
                "ALTER TABLE dashboards ADD COLUMN language TEXT NOT NULL DEFAULT ''"
            )
        columns = {r["name"] for r in con.execute("PRAGMA table_info(dashboards)")}
        if "owner_sub" not in columns:
            con.execute(
                "ALTER TABLE dashboards ADD COLUMN owner_sub TEXT NOT NULL DEFAULT ''"
            )

    @staticmethod
    def _relax_data_sources_kind_check(con: sqlite3.Connection) -> None:
        """Rebuild `data_sources` without its legacy kind CHECK constraint
        (same rationale as `_relax_charts_kind_check`; enables postgres)."""
        row = con.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table'"
            " AND name = 'data_sources'"
        ).fetchone()
        if row is None or "CHECK" not in (row["sql"] or "").upper():
            return
        con.execute(
            "CREATE TABLE data_sources_new ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " chart_id INTEGER NOT NULL UNIQUE REFERENCES charts(id) ON DELETE CASCADE,"
            " kind TEXT NOT NULL,"
            " spec TEXT NOT NULL DEFAULT '{}',"
            " refresh_interval_s INTEGER NOT NULL DEFAULT 300,"
            " last_refreshed_at TEXT,"
            " last_status TEXT NOT NULL DEFAULT 'pending'"
            "  CHECK (last_status IN ('pending', 'ok', 'error')),"
            " last_error TEXT)"
        )
        con.execute(
            "INSERT INTO data_sources_new (id, chart_id, kind, spec,"
            " refresh_interval_s, last_refreshed_at, last_status, last_error)"
            " SELECT id, chart_id, kind, spec, refresh_interval_s,"
            " last_refreshed_at, last_status, last_error FROM data_sources"
        )
        con.execute("DROP TABLE data_sources")
        con.execute("ALTER TABLE data_sources_new RENAME TO data_sources")

    @staticmethod
    def _relax_charts_kind_check(con: sqlite3.Connection) -> None:
        """Rebuild `charts` without its legacy kind CHECK constraint.

        Early schema versions restricted `kind` via CHECK; SQLite cannot
        alter a CHECK, so new kinds (markdown) require a table rebuild on
        databases created before then. Chart kind validation happens in
        the application layer (add_chart/update_chart), so the constraint
        is simply dropped. No-op when the table is already constraint-free.
        """
        row = con.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'charts'"
        ).fetchone()
        if row is None or "CHECK" not in (row["sql"] or "").upper():
            return
        con.execute(
            "CREATE TABLE charts_new ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " dashboard_id INTEGER NOT NULL REFERENCES dashboards(id) ON DELETE CASCADE,"
            " kind TEXT NOT NULL,"
            " title TEXT NOT NULL DEFAULT '',"
            " data TEXT NOT NULL DEFAULT '{}',"
            " spec TEXT NOT NULL DEFAULT '{}',"
            " position TEXT NOT NULL DEFAULT '{}',"
            " created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),"
            " updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')))"
        )
        con.execute(
            "INSERT INTO charts_new (id, dashboard_id, kind, title, data, spec,"
            " position, created_at, updated_at)"
            " SELECT id, dashboard_id, kind, title, data, spec, position,"
            " created_at, updated_at FROM charts"
        )
        con.execute("DROP TABLE charts")
        con.execute("ALTER TABLE charts_new RENAME TO charts")
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_charts_dashboard ON charts(dashboard_id)"
        )

    # ───────────────────────── dashboards ─────────────────────────

    def create_dashboard(
        self,
        title: str,
        description: str = "",
        slug: str | None = None,
        layout: dict | None = None,
        created_by: str = "",
        language: str = "",
        owner_sub: str = "",
    ) -> dict:
        slug = slug or secrets.token_urlsafe(9)
        with self.conn() as con:
            try:
                cur = con.execute(
                    "INSERT INTO dashboards (slug, title, description, layout,"
                    " created_by, language, owner_sub) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (slug, title, description, json.dumps(layout or {}),
                     created_by, language, owner_sub),
                )
            except sqlite3.IntegrityError as e:
                raise ValueError(f"slug '{slug}' already exists") from e
            row = con.execute(
                "SELECT * FROM dashboards WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return self.dashboard_out(_row_to_dict(row))

    def get_dashboard(self, dashboard_id: int) -> dict | None:
        with self.conn() as con:
            row = con.execute(
                "SELECT * FROM dashboards WHERE id = ?", (dashboard_id,)
            ).fetchone()
        return self.dashboard_out(_row_to_dict(row)) if row else None

    def get_dashboard_by_slug(self, slug: str) -> dict | None:
        with self.conn() as con:
            row = con.execute(
                "SELECT * FROM dashboards WHERE slug = ?", (slug,)
            ).fetchone()
        return self.dashboard_out(_row_to_dict(row)) if row else None

    def list_dashboards(self, include_unpublished: bool = True) -> list[dict]:
        query = "SELECT * FROM dashboards"
        if not include_unpublished:
            query += " WHERE status = 'published'"
        query += " ORDER BY updated_at DESC, id DESC"
        with self.conn() as con:
            rows = con.execute(query).fetchall()
        return [self.dashboard_out(_row_to_dict(r)) for r in rows]

    def update_dashboard(
        self,
        dashboard_id: int,
        title: str | None = None,
        description: str | None = None,
        layout: dict | None = None,
        created_by: str | None = None,
        language: str | None = None,
        owner_sub: str | None = None,
    ) -> dict | None:
        sets, args = ["updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"], []
        if title is not None:
            sets.append("title = ?")
            args.append(title)
        if description is not None:
            sets.append("description = ?")
            args.append(description)
        if layout is not None:
            sets.append("layout = ?")
            args.append(json.dumps(layout))
        if created_by is not None:
            sets.append("created_by = ?")
            args.append(created_by)
        if language is not None:
            sets.append("language = ?")
            args.append(language)
        if owner_sub is not None:
            sets.append("owner_sub = ?")
            args.append(owner_sub)
        args.append(dashboard_id)
        with self.conn() as con:
            cur = con.execute(
                f"UPDATE dashboards SET {', '.join(sets)} WHERE id = ?", args
            )
            if cur.rowcount == 0:
                return None
            row = con.execute(
                "SELECT * FROM dashboards WHERE id = ?", (dashboard_id,)
            ).fetchone()
        return self.dashboard_out(_row_to_dict(row))

    def set_dashboard_status(self, dashboard_id: int, status: str) -> dict | None:
        published_at = (
            "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')" if status == "published" else "NULL"
        )
        with self.conn() as con:
            cur = con.execute(
                "UPDATE dashboards SET status = ?, published_at = "
                f"COALESCE({published_at}, published_at), "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                (status, dashboard_id),
            )
            if cur.rowcount == 0:
                return None
            row = con.execute(
                "SELECT * FROM dashboards WHERE id = ?", (dashboard_id,)
            ).fetchone()
        return self.dashboard_out(_row_to_dict(row))

    def duplicate_dashboard(
        self,
        dashboard_id: int,
        new_title: str | None = None,
        new_slug: str | None = None,
        created_by: str | None = None,
    ) -> dict | None:
        """Copy a dashboard (draft) with its charts and data sources."""
        src = self.get_dashboard(dashboard_id)
        if src is None:
            return None
        copy = self.create_dashboard(
            title=new_title or f"{src['title']} (copy)",
            description=src["description"],
            slug=new_slug,
            layout=src["layout"],
            created_by=created_by if created_by is not None else src["created_by"],
            owner_sub=src.get("owner_sub", ""),
        )
        chart_id_map: dict[int, int] = {}
        for chart in self.list_charts(dashboard_id):
            new_chart = self.add_chart(
                copy["id"], chart["kind"], title=chart["title"],
                data=chart["data"], spec=chart["spec"], position=chart["position"],
            )
            chart_id_map[chart["id"]] = new_chart["id"]
        for source in self.list_data_sources(dashboard_id):
            self.set_data_source(
                chart_id_map[source["chart_id"]], source["kind"],
                source["spec"], source["refresh_interval_s"],
            )
        return self.get_dashboard(copy["id"])

    def style_charts(self, dashboard_id: int, spec: dict) -> int:
        """Merge a spec fragment into every chart of a dashboard; returns
        the number of charts styled."""
        if not isinstance(spec, dict) or not spec:
            raise ValueError("spec must be a non-empty JSON object")
        count = 0
        for chart in self.list_charts(dashboard_id):
            merged = {**chart["spec"], **spec}
            self.update_chart(chart["id"], spec=merged)
            count += 1
        with self.conn() as con:
            con.execute(
                "UPDATE dashboards SET updated_at ="
                " strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                (dashboard_id,),
            )
        return count

    def delete_dashboard(self, dashboard_id: int) -> dict | None:
        """Permanently remove a dashboard and all of its charts.

        Returns the deleted dashboard document, or None when the id is
        unknown. Charts are removed explicitly (foreign keys are ON, but
        being explicit keeps the deletion self-evident).
        """
        with self.conn() as con:
            row = con.execute(
                "SELECT * FROM dashboards WHERE id = ?", (dashboard_id,)
            ).fetchone()
            if row is None:
                return None
            con.execute(
                "DELETE FROM charts WHERE dashboard_id = ?", (dashboard_id,)
            )
            con.execute("DELETE FROM dashboards WHERE id = ?", (dashboard_id,))
        return self.dashboard_out(_row_to_dict(row))

    # ───────────────────────── viewers & access ────────────────────

    VISIBILITIES = ("public", "unlisted", "restricted")

    def upsert_viewer(self, sub: str, name: str = "", email: str = "") -> dict:
        with self.conn() as con:
            con.execute(
                "INSERT INTO viewers (sub, name, email) VALUES (?, ?, ?)"
                " ON CONFLICT(sub) DO UPDATE SET name = excluded.name,"
                " email = excluded.email",
                (sub, name, email),
            )
            row = con.execute(
                "SELECT * FROM viewers WHERE sub = ?", (sub,)
            ).fetchone()
        return _row_to_dict(row)

    def get_viewer(self, viewer_id: int) -> dict | None:
        with self.conn() as con:
            row = con.execute(
                "SELECT * FROM viewers WHERE id = ?", (viewer_id,)
            ).fetchone()
        return _row_to_dict(row) if row else None

    def get_viewer_by_sub(self, sub: str) -> dict | None:
        with self.conn() as con:
            row = con.execute(
                "SELECT * FROM viewers WHERE sub = ?", (sub,)
            ).fetchone()
        return _row_to_dict(row) if row else None

    def find_viewer_by_identity(self, identity: str) -> dict | None:
        """Viewer whose stored name or email matches identity.

        Case-insensitive, mirroring _is_owner's legacy name/email match.
        """
        needle = identity.strip().casefold()
        if not needle:
            return None
        with self.conn() as con:
            rows = con.execute("SELECT * FROM viewers").fetchall()
        for row in rows:
            viewer = _row_to_dict(row)
            if needle in {
                (viewer.get("name") or "").strip().casefold(),
                (viewer.get("email") or "").strip().casefold(),
            }:
                return viewer
        return None

    def add_viewer_like(self, viewer_id: int, dashboard_id: int) -> bool:
        """True when the like was new (dedupe for logged-in viewers)."""
        with self.conn() as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO viewer_likes (viewer_id, dashboard_id)"
                " VALUES (?, ?)",
                (viewer_id, dashboard_id),
            )
        return cur.rowcount > 0

    def remove_viewer_like(self, viewer_id: int, dashboard_id: int) -> bool:
        with self.conn() as con:
            cur = con.execute(
                "DELETE FROM viewer_likes WHERE viewer_id = ? AND dashboard_id = ?",
                (viewer_id, dashboard_id),
            )
        return cur.rowcount > 0

    def has_viewer_like(self, viewer_id: int, dashboard_id: int) -> bool:
        with self.conn() as con:
            row = con.execute(
                "SELECT 1 FROM viewer_likes WHERE viewer_id = ? AND dashboard_id = ?",
                (viewer_id, dashboard_id),
            ).fetchone()
        return row is not None

    def set_dashboard_visibility(self, dashboard_id: int, visibility: str) -> dict | None:
        if visibility not in self.VISIBILITIES:
            raise ValueError(f"invalid visibility '{visibility}'")
        with self.conn() as con:
            cur = con.execute(
                "UPDATE dashboards SET visibility = ?,"
                " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                (visibility, dashboard_id),
            )
            if cur.rowcount == 0:
                return None
            row = con.execute(
                "SELECT * FROM dashboards WHERE id = ?", (dashboard_id,)
            ).fetchone()
        return self.dashboard_out(_row_to_dict(row))

    def create_share_token(
        self, dashboard_id: int, token: str, expires_at: str, created_by: str = ""
    ) -> dict:
        with self.conn() as con:
            con.execute(
                "INSERT INTO share_tokens (token, dashboard_id, expires_at, created_by)"
                " VALUES (?, ?, ?, ?)",
                (token, dashboard_id, expires_at, created_by),
            )
            row = con.execute(
                "SELECT * FROM share_tokens WHERE token = ?", (token,)
            ).fetchone()
        return _row_to_dict(row)

    def get_share_token(self, token: str) -> dict | None:
        with self.conn() as con:
            row = con.execute(
                "SELECT * FROM share_tokens WHERE token = ?", (token,)
            ).fetchone()
        return _row_to_dict(row) if row else None

    def list_share_tokens(self, dashboard_id: int) -> list[dict]:
        with self.conn() as con:
            rows = con.execute(
                "SELECT * FROM share_tokens WHERE dashboard_id = ?"
                " ORDER BY created_at DESC",
                (dashboard_id,),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def revoke_share_token(self, token: str) -> bool:
        with self.conn() as con:
            cur = con.execute(
                "DELETE FROM share_tokens WHERE token = ?", (token,)
            )
        return cur.rowcount > 0

    def share_token_valid(self, token: str, dashboard_id: int) -> bool:
        token_row = self.get_share_token(token)
        if token_row is None or token_row["dashboard_id"] != dashboard_id:
            return False
        expiry = token_row.get("expires_at")
        if not expiry:
            return True
        return expiry > _now_iso()

    # ───────────────────────── charts ─────────────────────────

    def add_chart(
        self,
        dashboard_id: int,
        kind: str,
        title: str = "",
        data: dict | None = None,
        spec: dict | None = None,
        position: dict | None = None,
    ) -> dict:
        if kind not in CHART_KINDS:
            raise ValueError(f"invalid chart kind '{kind}'")
        if data not in (None, {}):
            validate_chart_data(kind, data)
        elif kind == "markdown":
            # markdown's content is the chart itself — an empty block is
            # meaningless (other kinds may start empty and be filled later)
            validate_chart_data(kind, {})
        with self.conn() as con:
            exists = con.execute(
                "SELECT 1 FROM dashboards WHERE id = ?", (dashboard_id,)
            ).fetchone()
            if not exists:
                raise ValueError(f"dashboard {dashboard_id} does not exist")
            cur = con.execute(
                "INSERT INTO charts (dashboard_id, kind, title, data, spec, position)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    dashboard_id,
                    kind,
                    title,
                    json.dumps(data or {}),
                    json.dumps(spec or {}),
                    json.dumps(position or {}),
                ),
            )
            row = con.execute(
                "SELECT * FROM charts WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return self.chart_out(_row_to_dict(row))

    def get_chart(self, chart_id: int) -> dict | None:
        with self.conn() as con:
            row = con.execute("SELECT * FROM charts WHERE id = ?", (chart_id,)).fetchone()
        return self.chart_out(_row_to_dict(row)) if row else None

    def list_charts(self, dashboard_id: int) -> list[dict]:
        with self.conn() as con:
            rows = con.execute(
                "SELECT * FROM charts WHERE dashboard_id = ? ORDER BY id", (dashboard_id,)
            ).fetchall()
        return [self.chart_out(_row_to_dict(r)) for r in rows]

    def update_chart(
        self,
        chart_id: int,
        kind: str | None = None,
        title: str | None = None,
        data: dict | None = None,
        spec: dict | None = None,
        position: dict | None = None,
    ) -> dict | None:
        sets, args = ["updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"], []
        if kind is not None:
            if kind not in CHART_KINDS:
                raise ValueError(f"invalid chart kind '{kind}'")
            sets.append("kind = ?")
            args.append(kind)
        if data is not None:
            with self.conn() as con:
                row = con.execute(
                    "SELECT kind FROM charts WHERE id = ?", (chart_id,)
                ).fetchone()
            effective_kind = kind or (row["kind"] if row else None)
            if effective_kind is not None:
                if data == {} and effective_kind != "markdown":
                    pass  # empty envelope allowed for non-markdown kinds
                else:
                    validate_chart_data(effective_kind, data)
        for column, value in (("title", title), ("data", data), ("spec", spec), ("position", position)):
            if value is not None:
                sets.append(f"{column} = ?")
                args.append(value if isinstance(value, str) else json.dumps(value))
        args.append(chart_id)
        with self.conn() as con:
            cur = con.execute(f"UPDATE charts SET {', '.join(sets)} WHERE id = ?", args)
            if cur.rowcount == 0:
                return None
            row = con.execute("SELECT * FROM charts WHERE id = ?", (chart_id,)).fetchone()
        return self.chart_out(_row_to_dict(row))

    def remove_chart(self, chart_id: int) -> dict | None:
        chart = self.get_chart(chart_id)
        if chart is None:
            return None
        with self.conn() as con:
            con.execute("DELETE FROM charts WHERE id = ?", (chart_id,))
            con.execute(
                "UPDATE dashboards SET updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
                " WHERE id = ?",
                (chart["dashboard_id"],),
            )
        return chart

    def renumber_charts(self, dashboard_id: int, ordered_ids: list[int]) -> None:
        """Rewrite position.order densely as 0..n-1 following `ordered_ids`
        (used by the owner text-block editor to keep insertion points exact).
        Charts missing from the list keep their relative order at the end.
        Bumps the dashboard's updated_at so viewers pick up the change."""
        with self.conn() as con:
            rows = con.execute(
                "SELECT id, position FROM charts WHERE dashboard_id = ?",
                (dashboard_id,),
            ).fetchall()
            positions = {r["id"]: json.loads(r["position"] or "{}") for r in rows}
            tail = [r["id"] for r in rows if r["id"] not in set(ordered_ids)]
            for index, chart_id in enumerate([*ordered_ids, *tail]):
                pos = positions.get(chart_id, {})
                pos["order"] = index
                con.execute(
                    "UPDATE charts SET position = ? WHERE id = ?",
                    (json.dumps(pos), chart_id),
                )
            con.execute(
                "UPDATE dashboards SET updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
                " WHERE id = ?",
                (dashboard_id,),
            )

    def update_chart_data(self, chart_id: int, data: dict) -> dict | None:
        """Replace a chart's data envelope (used by the refresher); bumps the
        chart's and dashboard's updated_at so viewers pick up the change."""
        with self.conn() as con:
            cur = con.execute(
                "UPDATE charts SET data = ?, updated_at ="
                " strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                (json.dumps(data), chart_id),
            )
            if cur.rowcount == 0:
                return None
            con.execute(
                "UPDATE dashboards SET updated_at ="
                " strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ("
                "  SELECT dashboard_id FROM charts WHERE id = ?)",
                (chart_id,),
            )
            row = con.execute("SELECT * FROM charts WHERE id = ?", (chart_id,)).fetchone()
        return self.chart_out(_row_to_dict(row))

    # ───────────────────────── data sources ────────────────────────

    def set_data_source(
        self,
        chart_id: int,
        kind: str,
        spec: dict,
        refresh_interval_s: int = 300,
    ) -> dict:
        """Attach (or replace) the auto-refresh source of a chart."""
        if kind not in DATA_SOURCE_KINDS:
            raise ValueError(f"invalid data source kind '{kind}'")
        if refresh_interval_s < 30:
            raise ValueError("refresh_interval_s must be at least 30")
        if not isinstance(spec, dict):
            raise ValueError("data source spec must be a JSON object")
        if kind == "postgres":
            if not spec.get("source") or not spec.get("sql"):
                raise ValueError(
                    "postgres spec needs 'source' (registered DSN name) and 'sql'"
                )
        elif not spec.get("url"):
            raise ValueError("data source spec needs a 'url'")
        with self.conn() as con:
            exists = con.execute(
                "SELECT 1 FROM charts WHERE id = ?", (chart_id,)
            ).fetchone()
            if not exists:
                raise ValueError(f"chart {chart_id} does not exist")
            con.execute(
                "INSERT INTO data_sources (chart_id, kind, spec, refresh_interval_s)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(chart_id) DO UPDATE SET kind = excluded.kind,"
                " spec = excluded.spec, refresh_interval_s = excluded.refresh_interval_s,"
                " last_refreshed_at = NULL, last_status = 'pending', last_error = NULL",
                (chart_id, kind, json.dumps(spec), refresh_interval_s),
            )
            row = con.execute(
                "SELECT * FROM data_sources WHERE chart_id = ?", (chart_id,)
            ).fetchone()
        return self.data_source_out(_row_to_dict(row))

    def get_data_source(self, chart_id: int) -> dict | None:
        with self.conn() as con:
            row = con.execute(
                "SELECT * FROM data_sources WHERE chart_id = ?", (chart_id,)
            ).fetchone()
        return self.data_source_out(_row_to_dict(row)) if row else None

    def list_data_sources(self, dashboard_id: int) -> list[dict]:
        """Sources of every chart in a dashboard, keyed by chart_id."""
        with self.conn() as con:
            rows = con.execute(
                "SELECT ds.* FROM data_sources ds JOIN charts c ON c.id = ds.chart_id"
                " WHERE c.dashboard_id = ?",
                (dashboard_id,),
            ).fetchall()
        return [self.data_source_out(_row_to_dict(r)) for r in rows]

    def due_data_sources(self) -> list[dict]:
        """Sources whose refresh interval has elapsed (or never ran)."""
        with self.conn() as con:
            rows = con.execute(
                "SELECT * FROM data_sources WHERE last_refreshed_at IS NULL OR"
                " strftime('%s', 'now') - strftime('%s', last_refreshed_at)"
                " >= refresh_interval_s"
            ).fetchall()
        return [self.data_source_out(_row_to_dict(r)) for r in rows]

    def delete_data_source(self, chart_id: int) -> bool:
        with self.conn() as con:
            cur = con.execute(
                "DELETE FROM data_sources WHERE chart_id = ?", (chart_id,)
            )
        return cur.rowcount > 0

    def record_data_source_refresh(
        self, chart_id: int, status: str, error: str | None = None
    ) -> None:
        with self.conn() as con:
            con.execute(
                "UPDATE data_sources SET last_refreshed_at ="
                " strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), last_status = ?,"
                " last_error = ? WHERE chart_id = ?",
                (status, error, chart_id),
            )

    @staticmethod
    def data_source_out(row: dict) -> dict:
        row["spec"] = _loads(row.get("spec"))
        return row

    # ───────────────────────── view counts ─────────────────────────

    def record_view(self, dashboard_id: int) -> None:
        with self.conn() as con:
            con.execute(
                "INSERT INTO view_counts (dashboard_id, views, last_viewed_at)"
                " VALUES (?, 1, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"
                " ON CONFLICT(dashboard_id) DO UPDATE SET"
                " views = views + 1,"
                " last_viewed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
                (dashboard_id,),
            )

    def get_view_count(self, dashboard_id: int) -> int:
        with self.conn() as con:
            row = con.execute(
                "SELECT views FROM view_counts WHERE dashboard_id = ?", (dashboard_id,)
            ).fetchone()
        return row["views"] if row else 0

    # ───────────────────────── likes ───────────────────────────────

    def _adjust_likes(self, dashboard_id: int, delta: int) -> int:
        """Apply a like delta and return the new count (floored at 0)."""
        now = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
        with self.conn() as con:
            cur = con.execute(
                f"UPDATE dashboard_likes SET likes = MAX(likes + ?, 0),"
                f" last_liked_at = {now} WHERE dashboard_id = ?",
                (delta, dashboard_id),
            )
            if cur.rowcount == 0:
                con.execute(
                    f"INSERT INTO dashboard_likes (dashboard_id, likes, last_liked_at)"
                    f" VALUES (?, MAX(?, 0), {now})",
                    (dashboard_id, delta),
                )
            row = con.execute(
                "SELECT likes FROM dashboard_likes WHERE dashboard_id = ?",
                (dashboard_id,),
            ).fetchone()
        return row["likes"]

    def record_like(self, dashboard_id: int) -> int:
        return self._adjust_likes(dashboard_id, +1)

    def remove_like(self, dashboard_id: int) -> int:
        return self._adjust_likes(dashboard_id, -1)

    def get_likes(self, dashboard_id: int) -> int:
        with self.conn() as con:
            row = con.execute(
                "SELECT likes FROM dashboard_likes WHERE dashboard_id = ?",
                (dashboard_id,),
            ).fetchone()
        return row["likes"] if row else 0

    # ───────────────────────── control keys ─────────────────────────

    def add_key(self, raw_key: str, name: str) -> dict:
        prefix = raw_key[:8]
        with self.conn() as con:
            cur = con.execute(
                "INSERT INTO control_keys (name, key_hash, key_prefix) VALUES (?, ?, ?)",
                (name, hash_key(raw_key), prefix),
            )
            row = con.execute(
                "SELECT id, name, key_prefix, created_at, revoked FROM control_keys"
                " WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        return _row_to_dict(row)

    def verify_key(self, raw_key: str) -> dict | None:
        """Return key metadata ({id, name, key_prefix}) when valid and live."""
        if not raw_key.startswith("dk_"):
            return None
        with self.conn() as con:
            row = con.execute(
                "SELECT id, name, key_prefix, revoked FROM control_keys"
                " WHERE key_hash = ?",
                (hash_key(raw_key),),
            ).fetchone()
        if row is None or row["revoked"]:
            return None
        try:
            with self.conn() as con:
                con.execute(
                    "UPDATE control_keys SET last_used_at ="
                    " strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                    (row["id"],),
                )
        except Exception as e:  # noqa: BLE001 — last-used stamping is best effort
            logger.debug("Failed to stamp key last_used_at: %s", e)
        return {"key_id": row["id"], "name": row["name"], "key_prefix": row["key_prefix"]}

    def list_keys(self) -> list[dict]:
        with self.conn() as con:
            rows = con.execute(
                "SELECT id, name, key_prefix, created_at, last_used_at, revoked"
                " FROM control_keys ORDER BY id"
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def revoke_key(self, key_id: int) -> bool:
        with self.conn() as con:
            cur = con.execute(
                "UPDATE control_keys SET revoked = 1 WHERE id = ?", (key_id,)
            )
        return cur.rowcount > 0

    # ───────────────────────── audit log ─────────────────────────

    def log_audit(
        self,
        key_id: int | None,
        action: str,
        target_type: str | None = None,
        target_id: Any = None,
        params: dict | None = None,
        result: str = "ok",
        error: str | None = None,
    ) -> None:
        try:
            with self.conn() as con:
                con.execute(
                    "INSERT INTO audit_log (key_id, action, target_type, target_id,"
                    " params, result, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        key_id,
                        action,
                        target_type,
                        str(target_id) if target_id is not None else None,
                        json.dumps(params) if params else None,
                        result,
                        error,
                    ),
                )
        except Exception as e:  # noqa: BLE001 — audit must never break tools
            logger.error("Audit write failed for %s: %s", action, e)

    def list_audit(
        self,
        limit: int = 100,
        action: str | None = None,
        dashboard_id: int | None = None,
    ) -> list[dict]:
        query = "SELECT * FROM audit_log"
        conditions, args = [], []
        if action:
            conditions.append("action = ?")
            args.append(action)
        if dashboard_id is not None:
            conditions.append("target_type = 'dashboard' AND target_id = ?")
            args.append(str(dashboard_id))
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self.conn() as con:
            rows = con.execute(query, args).fetchall()
        out = []
        for r in rows:
            d = _row_to_dict(r)
            d["params"] = _loads(d.get("params"))
            out.append(d)
        return out

    # ───────────────────────── tweaks ─────────────────────────

    def create_tweak(
        self, dashboard_id: int, request: str, kind: str = "tweak",
        viewer_id: int | None = None,
    ) -> dict:
        tweak_id = secrets.token_urlsafe(12)
        with self.conn() as con:
            con.execute(
                "INSERT INTO tweaks (id, dashboard_id, request, kind, viewer_id)"
                " VALUES (?, ?, ?, ?, ?)",
                (tweak_id, dashboard_id, request, kind, viewer_id),
            )
            row = con.execute(
                "SELECT * FROM tweaks WHERE id = ?", (tweak_id,)
            ).fetchone()
        return self.tweak_out(_row_to_dict(row))

    def get_tweak(self, tweak_id: str) -> dict | None:
        with self.conn() as con:
            row = con.execute("SELECT * FROM tweaks WHERE id = ?", (tweak_id,)).fetchone()
        return self.tweak_out(_row_to_dict(row)) if row else None

    def update_tweak(self, tweak_id: str, **fields: Any) -> dict | None:
        allowed = {"status", "response", "error", "epidbot_job_id"}
        sets, args = ["updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"], []
        for name, value in fields.items():
            if name not in allowed or value is None:
                continue
            sets.append(f"{name} = ?")
            args.append(value)
        args.append(tweak_id)
        with self.conn() as con:
            con.execute(f"UPDATE tweaks SET {', '.join(sets)} WHERE id = ?", args)
            row = con.execute("SELECT * FROM tweaks WHERE id = ?", (tweak_id,)).fetchone()
        return self.tweak_out(_row_to_dict(row)) if row else None

    def count_recent_tweaks(self, dashboard_id: int, since_iso: str) -> int:
        with self.conn() as con:
            row = con.execute(
                "SELECT COUNT(*) AS n FROM tweaks"
                " WHERE dashboard_id = ? AND created_at >= ?",
                (dashboard_id, since_iso),
            ).fetchone()
        return row["n"] if row else 0

    # ───────────────────────── output shaping ─────────────────────────

    @staticmethod
    def dashboard_out(row: dict) -> dict:
        row["layout"] = _loads(row.get("layout"))
        return row

    @staticmethod
    def chart_out(row: dict) -> dict:
        for key in ("data", "spec", "position"):
            row[key] = _loads(row.get(key))
        return row

    @staticmethod
    def tweak_out(row: dict) -> dict:
        return row
