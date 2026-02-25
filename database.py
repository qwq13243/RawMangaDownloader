import sqlite3
import os

class DatabaseManager:
    def __init__(self, db_name="manga_data.db"):
        self.conn = sqlite3.connect(db_name, check_same_thread=False)
        self.create_tables()

    def create_tables(self):
        cursor = self.conn.cursor()
        # 漫画主表
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mangas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title_cn TEXT, title_jp TEXT, title_rm TEXT,
                cover_path TEXT, save_path TEXT
            )
        ''')
        # 章节表
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS chapters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                manga_id INTEGER, title TEXT, url TEXT,
                source TEXT, is_downloaded INTEGER DEFAULT 0,
                FOREIGN KEY(manga_id) REFERENCES mangas(id)
            )
        ''')
        self.conn.commit()

    def add_manga(self, title_cn, title_jp, title_rm, save_path):
        cursor = self.conn.cursor()
        cursor.execute('''
            INSERT INTO mangas (title_cn, title_jp, title_rm, save_path)
            VALUES (?, ?, ?, ?)
        ''', (title_cn, title_jp, title_rm, save_path))
        self.conn.commit()
        return cursor.lastrowid
        
    def get_all_mangas(self):
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM mangas")
        return cursor.fetchall()

    # ... (原有代码) ...

    def get_manga_by_id(self, manga_id):
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM mangas WHERE id = ?", (manga_id,))
        return cursor.fetchone()

    def add_chapter_if_not_exists(self, manga_id, title, url, source):
        cursor = self.conn.cursor()
        # 检查是否已存在
        cursor.execute("SELECT id FROM chapters WHERE manga_id = ? AND url = ?", (manga_id, url))
        if not cursor.fetchone():
            cursor.execute('''
                INSERT INTO chapters (manga_id, title, url, source, is_downloaded)
                VALUES (?, ?, ?, ?, 0)
            ''', (manga_id, title, url, source))
            self.conn.commit()

    def get_chapters(self, manga_id):
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT id, title, url, source, is_downloaded, local_path 
            FROM chapters 
            WHERE manga_id = ? 
            ORDER BY id DESC 
        ''', (manga_id,))
        return cursor.fetchall()

    def update_chapter_status(self, chapter_id, is_downloaded, local_path=None):
        cursor = self.conn.cursor()
        if local_path:
            cursor.execute('''
                UPDATE chapters 
                SET is_downloaded = ?, local_path = ? 
                WHERE id = ?
            ''', (is_downloaded, local_path, chapter_id))
        else:
            cursor.execute('''
                UPDATE chapters 
                SET is_downloaded = ? 
                WHERE id = ?
            ''', (is_downloaded, chapter_id))
        self.conn.commit()

# database.py (在原有基础上追加)
    def get_chapter_by_id(self, chapter_id):
        cursor = self.conn.cursor()
        cursor.execute("SELECT id, title, url, source, is_downloaded, local_path FROM chapters WHERE id = ?", (chapter_id,))
        return cursor.fetchone()