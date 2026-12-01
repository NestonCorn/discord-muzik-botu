import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

DB_PATH = Path(__file__).resolve().parent / "music_data.db"


class MusicStorage:
    """Favoriler, özel oynatma listeleri ve sunucu ayarları için SQLite depolama."""

    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS guild_settings (
                    guild_id INTEGER PRIMARY KEY,
                    dj_role_id INTEGER
                );

                CREATE TABLE IF NOT EXISTS favorites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    duration INTEGER,
                    uploader TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, url)
                );

                CREATE TABLE IF NOT EXISTS playlists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, name)
                );

                CREATE TABLE IF NOT EXISTS playlist_tracks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    playlist_id INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    duration INTEGER,
                    uploader TEXT,
                    FOREIGN KEY(playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
                );
                """
            )

    # --- Sunucu DJ Rolü Ayarları ---

    def set_dj_role(self, guild_id: int, role_id: Optional[int]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO guild_settings (guild_id, dj_role_id)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET dj_role_id = excluded.dj_role_id
                """,
                (guild_id, role_id),
            )

    def get_dj_role(self, guild_id: int) -> Optional[int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT dj_role_id FROM guild_settings WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
            return row["dj_role_id"] if row else None

    # --- Favoriler ---

    def add_favorite(
        self,
        user_id: int,
        title: str,
        url: str,
        duration: Optional[int] = None,
        uploader: Optional[str] = None,
    ) -> bool:
        """Favori ekler. Zaten varsa False döner."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO favorites (user_id, title, url, duration, uploader)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, title, url, duration, uploader),
            )
            return cur.rowcount > 0

    def remove_favorite_by_index(self, user_id: int, index_1based: int) -> Optional[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, title FROM favorites WHERE user_id = ? ORDER BY id ASC",
                (user_id,),
            ).fetchall()
            if not 1 <= index_1based <= len(rows):
                return None
            target = rows[index_1based - 1]
            conn.execute("DELETE FROM favorites WHERE id = ?", (target["id"],))
            return target["title"]

    def get_favorites(self, user_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT title, url, duration, uploader FROM favorites WHERE user_id = ? ORDER BY id ASC",
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Özel Çalma Listeleri ---

    def save_playlist(self, user_id: int, name: str, tracks: list[dict]) -> int:
        clean_name = name.strip().lower()
        with self._connect() as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            existing = conn.execute(
                "SELECT id FROM playlists WHERE user_id = ? AND name = ?",
                (user_id, clean_name),
            ).fetchone()
            if existing:
                playlist_id = existing["id"]
                conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
            else:
                cur = conn.execute(
                    "INSERT INTO playlists (user_id, name) VALUES (?, ?)",
                    (user_id, clean_name),
                )
                playlist_id = cur.lastrowid

            for pos, track in enumerate(tracks, start=1):
                conn.execute(
                    """
                    INSERT INTO playlist_tracks (playlist_id, position, title, url, duration, uploader)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        playlist_id,
                        pos,
                        track["title"],
                        track["url"],
                        track.get("duration"),
                        track.get("uploader"),
                    ),
                )
            return len(tracks)

    def get_playlists(self, user_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.name, COUNT(pt.id) AS track_count
                FROM playlists p
                LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id
                WHERE p.user_id = ?
                GROUP BY p.id
                ORDER BY p.name ASC
                """,
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_playlist_tracks(self, user_id: int, name: str) -> Optional[list[dict]]:
        clean_name = name.strip().lower()
        with self._connect() as conn:
            playlist = conn.execute(
                "SELECT id FROM playlists WHERE user_id = ? AND name = ?",
                (user_id, clean_name),
            ).fetchone()
            if not playlist:
                return None
            rows = conn.execute(
                """
                SELECT title, url, duration, uploader
                FROM playlist_tracks
                WHERE playlist_id = ?
                ORDER BY position ASC
                """,
                (playlist["id"],),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_playlist(self, user_id: int, name: str) -> bool:
        clean_name = name.strip().lower()
        with self._connect() as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            cur = conn.execute(
                "DELETE FROM playlists WHERE user_id = ? AND name = ?",
                (user_id, clean_name),
            )
            return cur.rowcount > 0
