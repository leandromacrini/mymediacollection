import os
from datetime import datetime
import psycopg2
from psycopg2 import InterfaceError, OperationalError
from psycopg2.extras import RealDictCursor
from dataclasses import dataclass, field
from typing import Optional

@dataclass
class Media:
    id: Optional[int]
    title: str
    year: Optional[int]
    media_type: str           # movie | series
    category: Optional[str]   # anime | film | tv
    source: str               # animeworld | plex | manual
    source_ref: Optional[str] = None
    original_title: Optional[str] = None
    language: Optional[str] = None
    created_at: Optional[datetime] = None

    external_ids: dict[str, str] = field(default_factory=dict)
    status: Optional[str] = None


class ServiceSetting:
    def __init__(self, id: int, service_id: int, key: str, label: str, value: str | None, value_type: str = "string", required: bool = False):
        self.id = id
        self.service_id = service_id
        self.key = key
        self.label = label
        self.value = value
        self.value_type = value_type
        self.required = required

    def update_value(self, db: 'MediaDB', new_value) -> bool:
        updated = db.set_service_setting(self.id, new_value)
        if updated:
            self.value = new_value
        return updated

class Service:
    def __init__(self, id: int,  name: str, description: str, enabled: bool, settings: list[ServiceSetting] = []):
        self.id = id
        self.name = name
        self.description = description
        self.enabled = enabled
        self.settings = settings
    
    def load_service_settings(self, db: 'MediaDB'):
            """
            Carica le impostazioni di questo servizio dal DB e popola self.settings
            """
            rows = db.get_service_settings(self.name)
            self.settings = [
                ServiceSetting(
                    id=row["id"],
                    service_id=row["service_id"],
                    key=row["key"],
                    label=row["label"],
                    value=row["value"],
                    value_type=row["value_type"],
                    required=row["required"]
                )
                for row in rows
            ]
    
    def save_service_settings(self, db: 'MediaDB') -> int:
            """
            Salva le impostazioni correnti di questo servizio nel DB
            """
            return db.set_service_settings(self.settings)

# ===== CONFIG =====
DB_HOST = os.environ.get("MMC_DB_HOST")
DB_PORT = int(os.environ.get("MMC_DB_PORT", "5432"))
DB_NAME = os.environ.get("MMC_DB_NAME")
DB_USER = os.environ.get("MMC_DB_USER")
DB_PASSWORD = os.environ.get("MMC_DB_PASSWORD")
# ==================

class MediaDB:
    """Core class to interact with PostgreSQL database for media management."""

    def __init__(self):
        missing = [
            name for name, value in {
                "MMC_DB_HOST": DB_HOST,
                "MMC_DB_NAME": DB_NAME,
                "MMC_DB_USER": DB_USER,
                "MMC_DB_PASSWORD": DB_PASSWORD
            }.items()
            if not value
        ]
        if missing:
            missing_list = ", ".join(missing)
            raise RuntimeError(f"Missing DB settings: {missing_list}")
        self._conn = None
        self.conn = _ConnectionProxy(self)
        self._connect()

    def _connect(self):
        self._conn = psycopg2.connect(
            host=DB_HOST,
            port=DB_PORT,
            dbname=DB_NAME,
            user=DB_USER,
            password=DB_PASSWORD
        )
        self._conn.autocommit = True

    def _ensure_connection(self):
        conn = self._conn
        if conn is None or getattr(conn, "closed", 1):
            self._connect()
            return self._conn
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        except (OperationalError, InterfaceError):
            try:
                conn.close()
            except Exception:
                pass
            self._connect()
        return self._conn

    def close(self):
        """Close the database connection."""
        if self._conn is not None and not getattr(self._conn, "closed", 1):
            self._conn.close()

    def add_media(self, media: Media) -> tuple[int, bool]:
        """
        Inserisce un media se non esiste.
        Ritorna (media_id, inserted)
        """
        with self.conn.cursor() as cur:
            cur.execute("""
                INSERT INTO media_items (title, year, media_type, category, source, source_ref, original_title, language)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (title, year) DO NOTHING
                RETURNING id
            """, (
                media.title,
                media.year,
                media.media_type,
                media.category,
                media.source,
                media.source_ref,
                media.original_title,
                media.language
            ))

            row = cur.fetchone()
            if row:
                media_id = row[0]
                inserted = True
            else:
                cur.execute("""
                    SELECT id FROM media_items
                    WHERE title=%s AND year=%s
                """, (media.title, media.year))
                media_id = cur.fetchone()[0]
                inserted = False

        return media_id, inserted

    def add_external_id(self, media_item_id: int, source: str, external_id: str) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("""
                INSERT INTO external_ids (media_item_id, source, external_id)
                VALUES (%s, %s, %s)
            """, (media_item_id, source, external_id))
            return cur.rowcount > 0

    def has_external_id(self, source: str, external_id: str) -> bool:
        if not source or not external_id:
            return False
        with self.conn.cursor() as cur:
            cur.execute("""
                SELECT 1
                FROM external_ids
                WHERE source = %s AND external_id = %s
                LIMIT 1
            """, (source, external_id))
            return cur.fetchone() is not None

    def delete_media_item(self, media_item_id: int) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("""
                DELETE FROM media_items
                WHERE id = %s
            """, (media_item_id,))
            return cur.rowcount > 0

    def delete_external_id(self, media_item_id: int, source: str) -> bool:
        if not media_item_id or not source:
            return False
        with self.conn.cursor() as cur:
            cur.execute("""
                DELETE FROM external_ids
                WHERE media_item_id = %s AND source = %s
            """, (media_item_id, source))
            return cur.rowcount > 0
    
    def get_wanted_items(self, media_type:str | None = None, limit:int = 5) -> list[Media]:
        query = """
            SELECT
                mi.*,
                ei.source AS ext_source,
                ei.external_id
            FROM media_items mi
            LEFT JOIN external_ids ei ON ei.media_item_id = mi.id
        """
        params = []
        if media_type:
            query += "WHERE mi.media_type = %s\n"
            params.append(media_type)
        
        query += " ORDER BY mi.created_at DESC\n"

        if limit is not None and limit > 0:
            query += " LIMIT %s"
            params.append(limit)

        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, params)
            rows = cur.fetchall()

        items: dict[int, Media] = {}

        for r in rows:
            mid = r["id"]
            if mid not in items:
                items[mid] = Media(
                    id=mid,
                    title=r["title"],
                    year=r["year"],
                    media_type=r["media_type"],
                    category=r["category"],
                    source=r["source"],
                    source_ref=r["source_ref"],
                    original_title=r.get("original_title"),
                    language=r.get("language"),
                    created_at=r.get("created_at"),
                    status=None
                )

            if r["ext_source"]:
                items[mid].external_ids[r["ext_source"]] = r["external_id"]

        return list(items.values())
    
    def mark_as_processed(self, title, year, status="processed") -> bool:
        """
        Mark a media item as processed.

        Args:
            title (str): Title of the media.
            year (int): Release year.
            status (str, optional): Status to set ('processed', 'error').
        """
        with self.conn.cursor() as cur:
            cur.execute("""
                UPDATE media_items
                SET status=%s
                WHERE title=%s AND year=%s
            """, (status, title, year))
            return cur.rowcount > 0

    def search_media_by_title_year(self, title, year):
        """
        Search for a media item by title and year.

        Returns:
            dict or None: Media item if found.
        """
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT * FROM media_items
                WHERE title=%s AND year=%s
            """, (title, year))
            return cur.fetchone()
    
    def count_media(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM media_items")
            return cur.fetchone()[0]
    
    def count_present(self):
        with self.conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(DISTINCT mi.id)
                FROM media_items mi
                JOIN external_ids ei ON ei.media_item_id = mi.id
                WHERE ei.source IN ('radarr', 'sonarr')
            """)
            return cur.fetchone()[0]
    
    def count_missing(self):
        with self.conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*)
                FROM media_items mi
                LEFT JOIN external_ids ei
                    ON ei.media_item_id = mi.id
                    AND ei.source IN ('radarr', 'sonarr')
                WHERE ei.id IS NULL
            """)
            return cur.fetchone()[0]

    def count_media_by_source(self, sources: list[str]) -> dict[str, int]:
        if not sources:
            return {}
        placeholders = ", ".join(["%s"] * len(sources))
        query = f"""
            SELECT source, COUNT(*) AS total
            FROM media_items
            WHERE source IN ({placeholders})
            GROUP BY source
        """
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, sources)
            rows = cur.fetchall()
        return {row["source"]: row["total"] for row in rows}
    
    def get_last_imports(self, limit=5):
        return self.get_wanted_items(limit=limit)

    def get_media_item(self, media_item_id: int) -> Media | None:
        query = """
            SELECT
                mi.*,
                ei.source AS ext_source,
                ei.external_id
            FROM media_items mi
            LEFT JOIN external_ids ei ON ei.media_item_id = mi.id
            WHERE mi.id = %s
        """

        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, (media_item_id,))
            rows = cur.fetchall()

        if not rows:
            return None

        item = Media(
            id=rows[0]["id"],
            title=rows[0]["title"],
            year=rows[0]["year"],
            media_type=rows[0]["media_type"],
            category=rows[0]["category"],
            source=rows[0]["source"],
            source_ref=rows[0]["source_ref"],
            original_title=rows[0].get("original_title"),
            language=rows[0].get("language"),
            created_at=rows[0].get("created_at"),
            status=None
        )

        for r in rows:
            if r.get("ext_source"):
                item.external_ids[r["ext_source"]] = r["external_id"]

        return item

    def merge_media_items(self, keep_id: int, merge_ids: list[int]) -> int:
        """
        Merge media items by moving references to keep_id and deleting merge_ids.
        Returns number of deleted items.
        """
        if not merge_ids:
            return 0

        merge_ids = [mid for mid in merge_ids if mid != keep_id]
        if not merge_ids:
            return 0

        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT 1 FROM media_items WHERE id = %s",
                (keep_id,)
            )
            if not cur.fetchone():
                return 0

            cur.execute(
                """
                INSERT INTO external_ids (media_item_id, source, external_id)
                SELECT %s, source, external_id
                FROM external_ids
                WHERE media_item_id = ANY(%s)
                """,
                (keep_id, merge_ids)
            )

            cur.execute(
                "UPDATE media_files SET media_item_id = %s WHERE media_item_id = ANY(%s)",
                (keep_id, merge_ids)
            )
            cur.execute(
                "UPDATE matches SET media_item_id = %s WHERE media_item_id = ANY(%s)",
                (keep_id, merge_ids)
            )

            cur.execute(
                "DELETE FROM media_items WHERE id = ANY(%s)",
                (merge_ids,)
            )
            return cur.rowcount
        
    def ensure_service_settings(self, name, description, settings):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO services (name, description) VALUES (%s, %s) ON CONFLICT (name) DO NOTHING",
                (name, description),
            )
            cur.executemany("""
                INSERT INTO service_settings (service_id, key, label, value, value_type, required)
                SELECT id, %s, %s, %s, %s, FALSE FROM services WHERE name = %s
                ON CONFLICT (service_id, key) DO NOTHING
            """, [(*setting, name) for setting in settings])
            self.conn.commit()

    def get_services(self) -> 'list[Service]':
            """
            Load all services with their settings from the database
            and return them as a list of Service objects.
            """
            with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT s.id AS service_id, s.name AS service_name, s.description AS service_desc, s.enabled AS service_enabled,
                        ss.id AS setting_id, ss.key AS setting_key, ss.label, ss.value, ss.value_type, ss.required
                    FROM services s
                    LEFT JOIN service_settings ss ON ss.service_id = s.id
                    ORDER BY s.name, ss.id
                """)
                rows = cur.fetchall()

            services_dict = {}
            for r in rows:
                setting_obj = None
                if r["setting_id"] is not None:
                    setting_obj = ServiceSetting(
                        id=r["setting_id"],
                        service_id=r["service_id"],
                        key=r["setting_key"],
                        label=r["label"],
                        value=r["value"],
                        value_type=r["value_type"],
                        required=r["required"]
                    )
                if r["service_id"] not in services_dict:
                    services_dict[r["service_id"]] = Service(
                        id=r["service_id"],
                        name=r["service_name"],
                        description=r["service_desc"],
                        enabled=r["service_enabled"],
                        settings=[setting_obj] if setting_obj else []
                    )
                elif setting_obj:
                    services_dict[r["service_id"]].settings.append(setting_obj)

            return list(services_dict.values())
    
    def get_service_settings(self, service_name):
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT  ss.id, ss.service_id, ss.key, ss.label, ss.value, ss.value_type, ss.required
                FROM service_settings ss
                JOIN services s ON s.id = ss.service_id
                WHERE s.name = %s
                ORDER BY ss.key
            """, (service_name,))
            return cur.fetchall()

    def get_service_config(self, service_name: str) -> dict[str, object]:
        rows = self.get_service_settings(service_name)
        config: dict[str, object] = {}
        for row in rows:
            value = row["value"]
            value_type = row.get("value_type") or "string"
            if value is not None:
                if value_type in ("int", "integer"):
                    try:
                        value = int(value)
                    except ValueError:
                        pass
                elif value_type in ("bool", "boolean"):
                    value = str(value).strip().lower() in ("1", "true", "yes", "on")
            config[row["key"]] = value
        return config
        
    def set_service_setting(self, setting_id: int, value: str | None) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("""
                UPDATE service_settings
                SET value=%s
                WHERE id=%s
            """, (value, setting_id))
            self.conn.commit()
            return cur.rowcount > 0

    def set_service_settings(self, settings: 'list[ServiceSetting]') -> int:
        updated = 0
        with self.conn.cursor() as cur:
            for setting in settings:
                cur.execute("""
                    UPDATE service_settings
                    SET value=%s
                    WHERE id=%s
                """, (setting.value, setting.id))
                updated += cur.rowcount
        self.conn.commit()
        return updated

    def get_ddunlimited_sources(self, include_disabled: bool = False) -> list[dict]:
        query = """
            SELECT
                id, name, url, media_type, category, quality, language,
                enabled, last_count, last_checked, created_at, updated_at
            FROM ddunlimited_sources
        """
        params = []
        if not include_disabled:
            query += " WHERE enabled = TRUE"
        query += " ORDER BY name"
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, params)
            return cur.fetchall()

    def add_ddunlimited_source(self, data: dict) -> int | None:
        with self.conn.cursor() as cur:
            cur.execute("""
                INSERT INTO ddunlimited_sources
                    (name, url, media_type, category, quality, language, enabled)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id
            """, (
                data.get("name"),
                data.get("url"),
                data.get("media_type"),
                data.get("category"),
                data.get("quality"),
                data.get("language"),
                data.get("enabled", True)
            ))
            row = cur.fetchone()
            self.conn.commit()
            return row[0] if row else None

    def update_ddunlimited_source(self, source_id: int, data: dict) -> bool:
        allowed = ["name", "url", "media_type", "category", "quality", "language", "enabled"]
        fields = []
        values = []
        for key in allowed:
            if key in data:
                fields.append(f"{key}=%s")
                values.append(data[key])
        if not fields:
            return False
        fields.append("updated_at=now()")
        values.append(source_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE ddunlimited_sources SET {', '.join(fields)} WHERE id=%s",
                values
            )
            self.conn.commit()
            return cur.rowcount > 0

    def delete_ddunlimited_source(self, source_id: int) -> bool:
        with self.conn.cursor() as cur:
            cur.execute(
                "DELETE FROM ddunlimited_sources WHERE id=%s",
                (source_id,)
            )
            self.conn.commit()
            return cur.rowcount > 0

    def get_ddunlimited_source(self, source_id: int) -> dict | None:
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT
                    id, name, url, media_type, category, quality, language,
                    enabled, last_count, last_checked, created_at, updated_at
                FROM ddunlimited_sources
                WHERE id = %s
            """, (source_id,))
            return cur.fetchone()

    def get_ddunlimited_source_by_url(self, url: str) -> dict | None:
        if not url:
            return None
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT
                    id, name, url, media_type, category, quality, language,
                    enabled, last_count, last_checked, created_at, updated_at
                FROM ddunlimited_sources
                WHERE url = %s
                LIMIT 1
            """, (url,))
            return cur.fetchone()

    def set_ddunlimited_source_stats(self, source_id: int, last_count: int) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("""
                UPDATE ddunlimited_sources
                SET last_count=%s, last_checked=now(), updated_at=now()
                WHERE id=%s
            """, (last_count, source_id))
            self.conn.commit()
            return cur.rowcount > 0

    def get_mircrew_sources(self, include_disabled: bool = False) -> list[dict]:
        query = """
            SELECT
                id, name, url, category_label, category_value,
                enabled, last_count, last_checked, created_at, updated_at
            FROM mircrew_sources
        """
        if not include_disabled:
            query += " WHERE enabled = TRUE"
        query += " ORDER BY name"
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query)
            return cur.fetchall()

    def add_mircrew_source(self, data: dict) -> int | None:
        with self.conn.cursor() as cur:
            cur.execute("""
                INSERT INTO mircrew_sources
                    (name, url, category_label, category_value, enabled)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
            """, (
                data.get("name"),
                data.get("url"),
                data.get("category_label"),
                data.get("category_value"),
                data.get("enabled", True),
            ))
            row = cur.fetchone()
            self.conn.commit()
            return row[0] if row else None

    def update_mircrew_source(self, source_id: int, data: dict) -> bool:
        allowed = ["name", "url", "category_label", "category_value", "enabled"]
        fields = []
        values = []
        for key in allowed:
            if key in data:
                fields.append(f"{key}=%s")
                values.append(data[key])
        if not fields:
            return False
        fields.append("updated_at=now()")
        values.append(source_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE mircrew_sources SET {', '.join(fields)} WHERE id=%s",
                values,
            )
            self.conn.commit()
            return cur.rowcount > 0

    def delete_mircrew_source(self, source_id: int) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM mircrew_sources WHERE id=%s", (source_id,))
            self.conn.commit()
            return cur.rowcount > 0

    def get_mircrew_source(self, source_id: int) -> dict | None:
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT
                    id, name, url, category_label, category_value,
                    enabled, last_count, last_checked, created_at, updated_at
                FROM mircrew_sources
                WHERE id = %s
            """, (source_id,))
            return cur.fetchone()

    def get_mircrew_source_by_url(self, url: str) -> dict | None:
        if not url:
            return None
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT
                    id, name, url, category_label, category_value,
                    enabled, last_count, last_checked, created_at, updated_at
                FROM mircrew_sources
                WHERE url = %s
                LIMIT 1
            """, (url,))
            return cur.fetchone()

    def set_mircrew_source_stats(self, source_id: int, last_count: int) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("""
                UPDATE mircrew_sources
                SET last_count=%s, last_checked=now(), updated_at=now()
                WHERE id=%s
            """, (last_count, source_id))
            self.conn.commit()
            return cur.rowcount > 0


class _ConnectionProxy:
    def __init__(self, db: 'MediaDB'):
        self._db = db

    def cursor(self, *args, **kwargs):
        return self._db._ensure_connection().cursor(*args, **kwargs)

    def commit(self):
        return self._db._ensure_connection().commit()

    def close(self):
        conn = self._db._conn
        if conn is not None and not getattr(conn, "closed", 1):
            return conn.close()
        return None

    @property
    def autocommit(self):
        return self._db._ensure_connection().autocommit

    @autocommit.setter
    def autocommit(self, value):
        self._db._ensure_connection().autocommit = value

    @property
    def closed(self):
        conn = self._db._conn
        return 1 if conn is None else conn.closed
