import os
import sys
import time
import sqlite3
import shutil
import subprocess
from pathlib import Path
import re
from PySide6.QtWidgets import QSizePolicy

# PySide6 导入修复：QUrl, QThread, Signal 必须在 QtCore 中
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, 
                               QHBoxLayout, QPushButton, QLineEdit, QLabel, 
                               QGridLayout, QScrollArea, QDialog, QListWidget, 
                               QListWidgetItem, QMessageBox, QFileDialog, 
                               QCheckBox, QComboBox, QProgressBar, QTextEdit, 
                               QFormLayout, QGroupBox, QFrame)
from PySide6.QtCore import Qt, QThread, Signal, QObject, QStandardPaths, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtGui import QPixmap, QColor, QFont, QIcon

# 导入本地爬虫模块
from scrapers import KlMangaScraper, NicoMangaScraper, RawkumaScraper, clean_filename
from playwright.sync_api import sync_playwright

# ================= 配置与常量 =================
DB_NAME = "manga_manager.db"

# ================= 数据层 (SQLite) =================
class DBHelper:
    def __init__(self, db_name=DB_NAME):
        self.db_path = db_name
        # 注意：在多线程环境下访问 SQLite 需要小心，这里简单处理，生产环境建议加锁
        self.conn = sqlite3.connect(db_name, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.init_db()

    def init_db(self):
        cursor = self.conn.cursor()
        cursor.execute('''CREATE TABLE IF NOT EXISTS settings (
                            key TEXT PRIMARY KEY, value TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS manga (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            title_zh TEXT, title_jp TEXT, title_romaji TEXT,
                            cover_path TEXT, folder_name TEXT, source_url TEXT,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS chapters (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            manga_id INTEGER, 
                            chapter_num REAL, 
                            chapter_str TEXT, 
                            title_original TEXT, 
                            url TEXT, 
                            dl_url TEXT,
                            source_site TEXT,
                            is_downloaded INTEGER DEFAULT 0,
                            local_path TEXT,
                            UNIQUE(manga_id, chapter_str))''')
        
        defaults = {
            'base_dir': os.path.join(QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation), "MangaDownloads"),
            'translator_path': '',
            'translator_args': '-input {path}',
            'proxy_enable': '0',
            'proxy_addr': '',
            'headless': '1',
            'max_workers': '1', # 爬虫通常单线程稳定，如需并发需复杂改造
            'retry_count': '3',
            'timeout': '60'
        }
        for k, v in defaults.items():
            cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
        self.conn.commit()

    def get_setting(self, key, default=""):
        cursor = self.conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key=?", (key,))
        res = cursor.fetchone()
        return res[0] if res else default

    def set_setting(self, key, value):
        self.conn.cursor().execute("REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
        self.conn.commit()

    def add_manga(self, data):
        cursor = self.conn.cursor()
        cursor.execute('''INSERT INTO manga (title_zh, title_jp, title_romaji, cover_path, folder_name, source_url)
                          VALUES (?, ?, ?, ?, ?, ?)''', 
                       (data.get('zh',''), data.get('jp',''), data.get('romaji',''), 
                        data.get('cover',''), data.get('folder',''), data.get('url','')))
        self.conn.commit()
        return cursor.lastrowid

    def update_manga_info(self, manga_id, data):
        cursor = self.conn.cursor()
        cursor.execute('''UPDATE manga SET title_zh=?, title_jp=?, title_romaji=?, cover_path=? WHERE id=?''',
                       (data.get('zh'), data.get('jp'), data.get('romaji'), data.get('cover'), manga_id))
        self.conn.commit()

    def get_all_manga(self):
        cursor = self.conn.cursor()
        # 将查询字段补充完整并按 中文、日文、罗马音 顺序提取
        cursor.execute("SELECT id, title_zh, title_jp, title_romaji, cover_path FROM manga ORDER BY id DESC")
        return cursor.fetchall()

    def get_manga_detail(self, manga_id):
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM manga WHERE id=?", (manga_id,))
        return cursor.fetchone()

    def save_chapters(self, manga_id, chapters_data, source_name):
        cursor = self.conn.cursor()
        for cap in chapters_data:
            title = cap.get('title', '')
            if not title: continue
            
            ch_num = 0.0
            ch_str = "Ch.0"
            clean_title = title # 默认使用原标题
            
            # --- 步骤 1: 尝试从标题中提取纯净的章节号 ---
            
            # 模式 A: 匹配各种括号的 "第 X 話/话" (优先级最高)
            # 匹配 【第 11 話】, [第 11 話], (第 11 話), 第 11 話
            match_jp_cn = re.search(r'[【\[(]?第\s*(\d+(?:\.\d+)?)\s*[話话][\])】]?', title)
            
            if match_jp_cn:
                ch_num = float(match_jp_cn.group(1))
                ch_str = f"Ch.{match_jp_cn.group(1)}"
                # 优化：如果匹配成功，尝试清洗标题，只保留 "第 X 話" 部分，去除前面的漫画名
                # 例如："Manga Name ... [第 11 話]" -> "第 11 話"
                clean_title = f"第{match_jp_cn.group(1)}話" 
            
            # 模式 B: 匹配英文 "Chapter X", "Ch.X"
            elif re.search(r'(?:Chapter|Ch\.?)\s*(\d+(?:\.\d+)?)', title, re.IGNORECASE):
                match_en = re.search(r'(?:Chapter|Ch\.?)\s*(\d+(?:\.\d+)?)', title, re.IGNORECASE)
                ch_num = float(match_en.group(1))
                ch_str = f"Ch.{match_en.group(1)}"
                clean_title = f"Chapter {match_en.group(1)}"

            # 模式 C: 匹配末尾数字 (针对没有明确章节标识的)
            elif re.search(r'(\d+(?:\.\d+)?)\s*(?:$|\[|$|\(|Raw|Free)', title):
                match_end = re.search(r'(\d+(?:\.\d+)?)\s*(?:$|\[|$|\(|Raw|Free)', title)
                ch_num = float(match_end.group(1))
                ch_str = f"Ch.{match_end.group(1)}"
            
            # 模式 D: 保底 (仅在以上都失败时使用，容易误判漫画名中的数字)
            else:
                match_any = re.search(r'(\d+(?:\.\d+)?)', title)
                if match_any:
                    ch_num = float(match_any.group(1))
                    ch_str = f"Ch.{match_any.group(1)}"
            
            # --- 步骤 2: 执行插入 ---
            try:
                # 注意：这里我们存入了 clean_title，这样列表显示会更干净
                cursor.execute('''INSERT OR IGNORE INTO chapters 
                                  (manga_id, chapter_num, chapter_str, title_original, url, dl_url, source_site)
                                  VALUES (?, ?, ?, ?, ?, ?, ?)''',
                               (manga_id, ch_num, ch_str, clean_title, cap.get('url',''), cap.get('dl_url',''), source_name))
            except Exception as e:
                print(f"保存章节失败：{e}, 标题：{title}")
        
        self.conn.commit()

    def get_chapters(self, manga_id):
        cursor = self.conn.cursor()
        cursor.execute("""SELECT id, chapter_str, title_original, url, is_downloaded, local_path, source_site 
                          FROM chapters WHERE manga_id=? ORDER BY chapter_num DESC""", (manga_id,))
        return cursor.fetchall()

    def mark_chapter_downloaded(self, chapter_id, local_path):
        self.conn.cursor().execute("UPDATE chapters SET is_downloaded=1, local_path=? WHERE id=?", (local_path, chapter_id))
        self.conn.commit()

    def delete_manga(self, manga_id):
        self.conn.cursor().execute("DELETE FROM chapters WHERE manga_id=?", (manga_id,))
        self.conn.cursor().execute("DELETE FROM manga WHERE id=?", (manga_id,))
        self.conn.commit()

    def update_manga_cover(self, manga_id, cover_path):
        cursor = self.conn.cursor()
        cursor.execute("UPDATE manga SET cover_path=? WHERE id=?", (cover_path, manga_id))
        self.conn.commit()

db = DBHelper()

# ================= 工具函数 =================
def generate_white_cover(path, size=(200, 300)):
    from PySide6.QtGui import QImage, QPainter
    img = QImage(size[0], size[1], QImage.Format_RGB32)
    img.fill(QColor("#FFFFFF"))
    painter = QPainter(img)
    painter.setPen(QColor("#EEEEEE"))
    painter.drawRect(0, 0, size[0]-1, size[1]-1)
    painter.end()
    img.save(path, "PNG")
    return path

# 注册爬虫实例
SCRAPERS = {
    "klmanga": KlMangaScraper(),
    "nicomanga": NicoMangaScraper(),
    "rawkuma": RawkumaScraper()
}

# ================= 后台任务线程 =================
class WorkerThread(QThread):
    finished_signal = Signal(object)
    error_signal = Signal(str)
    progress_signal = Signal(str)

    def __init__(self, task_type, kwargs):
        super().__init__()
        self.task_type = task_type
        self.kwargs = kwargs
        self.is_cancelled = False  # [新增] 取消标志

    def cancel(self):
        self.is_cancelled = True   # [新增] 取消方法


    def run(self):
        try:
            with sync_playwright() as p:
                headless = db.get_setting('headless', '1') == '1'
                proxy = None
                if db.get_setting('proxy_enable') == '1':
                    addr = db.get_setting('proxy_addr')
                    if addr: proxy = {"server": addr}
                
                browser = p.chromium.launch(headless=headless, proxy=proxy)
                # 【修改点】：直接使用默认的最新指纹，仅保留开启下载权限，移除被拦截的老旧 User-Agent
                context = browser.new_context(accept_downloads=True)
                
                # 临时页面用于搜索和获取列表
                page = context.new_page()

                if self.task_type == "search":
                    source_key = self.kwargs.get("source", "rawkuma")
                    scraper = SCRAPERS.get(source_key)
                    if not scraper:
                        self.error_signal.emit(f"未知的源: {source_key}")
                        return
                    
                    self.progress_signal.emit(f"正在 {source_key} 搜索: {self.kwargs['keyword']}...")
                    res = scraper.search(page, self.kwargs["keyword"])
                    
                    # 遍历搜索结果并同步获取章节信息，逐条通过信号发送
                    for item in res:
                        if self.is_cancelled:
                            break
                        try:
                            chapters = scraper.get_chapters(page, item["url"])
                            item["chapters_raw"] = chapters
                            item["chapter_count"] = len(chapters)
                            
                            nums =[]
                            for cap in chapters:
                                match = re.search(r'(\d+(?:\.\d+)?)', cap.get("title", ""))
                                if match: nums.append(float(match.group(1)))
                            
                            if nums:
                                min_num = int(min(nums)) if min(nums).is_integer() else min(nums)
                                max_num = int(max(nums)) if max(nums).is_integer() else max(nums)
                                item["chapter_range"] = f"{min_num}-{max_num}"
                            else:
                                item["chapter_range"] = f"共{len(chapters)}章"
                        except Exception:
                            item["chapters_raw"] = []
                            item["chapter_count"] = 0
                            item["chapter_range"] = "无章节"
                            
                        self.finished_signal.emit({"type": "search_item", "item": item, "source": source_key})
                    
                    self.finished_signal.emit({"type": "search_done", "source": source_key})
                    
                elif self.task_type == "download_cover":
                    source_key = self.kwargs.get("source")
                    manga_url = self.kwargs.get("url")
                    save_dir = self.kwargs.get("save_dir")
                    manga_id = self.kwargs.get("manga_id")
                    
                    os.makedirs(save_dir, exist_ok=True)
                    scraper = SCRAPERS.get(source_key)
                    if scraper:
                        cover_path = scraper.download_manga_cover(context, manga_url, save_dir)
                        if cover_path and os.path.exists(cover_path):
                            
                            # --- 新增：针对 klmanga 的封面进行 B6 比例拉伸覆盖 ---
                            if source_key == "klmanga":
                                from PySide6.QtGui import QImage
                                from PySide6.QtCore import Qt
                                
                                img = QImage(cover_path)
                                if not img.isNull():
                                    target_width = img.width()
                                    target_height = int(target_width * 1.414) # B6 比例
                                    
                                    # 忽略原图比例，宽度不变，强行拉伸高度
                                    scaled_img = img.scaled(
                                        target_width, 
                                        target_height, 
                                        Qt.IgnoreAspectRatio, 
                                        Qt.SmoothTransformation
                                    )
                                    # 覆盖保存回原路径
                                    scaled_img.save(cover_path)
                            # ----------------------------------------------------

                            # 仅更新这一本漫画的封面路径，并发送完成信号
                            db.update_manga_cover(manga_id, cover_path)
                            self.finished_signal.emit({"type": "cover_downloaded", "manga_id": manga_id})
                
                elif self.task_type == "download":
                    chapter_list = self.kwargs["chapters"]
                    base_dir = self.kwargs["base_dir"]
                    
                    for idx, cap in enumerate(chapter_list):
                        if self.is_cancelled:  # [新增] 检测取消
                            self.progress_signal.emit("[中断] 下载任务已被用户取消")
                            break
                            
                        cap_id, ch_str, orig_title, chapter_url, is_dl, local_path, source_site = cap
                        
                        # 跳过已下载且存在的
                        if is_dl == 1 and local_path and os.path.exists(local_path):
                            self.progress_signal.emit(f"[跳过] {ch_str} 已存在")
                            continue
                        
                        if not chapter_url:
                            self.progress_signal.emit(f"[错误] {ch_str} 无有效链接")
                            continue

                        # 确定使用哪个爬虫
                        scraper = SCRAPERS.get(source_site, RawkumaScraper())
                        
                        safe_title = clean_filename(orig_title)
                        save_dir = os.path.join(base_dir, safe_title)
                        
                        self.progress_signal.emit(f"[开始] {ch_str} - {source_site}")
                        
                        # [修改] 调用外部 scraper 的 download_chapter 方法，新增 cancel_check 参数
                        success, saved_path = scraper.download_chapter(
                            context=context,
                            manga_save_path=save_dir,
                            chapter_title=safe_title,
                            chapter_url=chapter_url,
                            progress_callback=lambda curr, total, msg: self.progress_signal.emit(f"[{ch_str}] {msg}"),
                            cancel_check=lambda: self.is_cancelled  # [新增] 传递取消回调给爬虫底层
                        )
                        
                        if success and saved_path:
                            db.mark_chapter_downloaded(cap_id, saved_path)
                            self.finished_signal.emit({"type": "progress", "id": cap_id})
                            self.progress_signal.emit(f"[成功] {ch_str} 保存至: {saved_path}")
                        else:
                            self.error_signal.emit(f"[失败] {ch_str} 下载或处理失败")

                    self.finished_signal.emit({"type": "done"})

                browser.close()
        except Exception as e:
            import traceback
            self.error_signal.emit(f"临界错误: {str(e)}\n{traceback.format_exc()}")

# ================= UI 组件 =================

class SettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("系统设置")
        self.setFixedSize(500, 550)
        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        form = QFormLayout(content)
        
        self.dir_input = QLineEdit(db.get_setting("base_dir"))
        btn_browse = QPushButton("浏览...")
        btn_browse.clicked.connect(lambda: self.browse_dir(self.dir_input))
        h1 = QHBoxLayout(); h1.addWidget(self.dir_input); h1.addWidget(btn_browse)
        form.addRow("默认下载根目录", h1)

        self.trans_input = QLineEdit(db.get_setting("translator_path"))
        btn_trans = QPushButton("浏览...")
        btn_trans.clicked.connect(lambda: self.browse_file(self.trans_input, "Exe (*.exe)"))
        h2 = QHBoxLayout(); h2.addWidget(self.trans_input); h2.addWidget(btn_trans)
        form.addRow("机翻程序路径", h2)
        
        self.trans_args = QLineEdit(db.get_setting("translator_args"))
        form.addRow("机翻参数模板", self.trans_args)

        cb_proxy = QCheckBox("启用代理")
        cb_proxy.setChecked(db.get_setting("proxy_enable") == "1")
        self.proxy_addr = QLineEdit(db.get_setting("proxy_addr"))
        form.addRow(cb_proxy, self.proxy_addr)
        
        cb_headless = QCheckBox("无头模式 (后台运行，不显示浏览器)")
        cb_headless.setChecked(db.get_setting("headless") == "1")
        form.addRow(cb_headless, QWidget())

        self.retry = QLineEdit(db.get_setting("retry_count"))
        form.addRow("失败重试次数 (部分爬虫内置)", self.retry)

        btn_save = QPushButton("保存并关闭")
        btn_save.clicked.connect(lambda: self.save_settings(cb_proxy.isChecked(), cb_headless.isChecked()))
        form.addRow(btn_save, QWidget())

        scroll.setWidget(content)
        layout.addWidget(scroll)

    def browse_dir(self, line_edit):
        d = QFileDialog.getExistingDirectory(self, "选择文件夹")
        if d: line_edit.setText(d)
    def browse_file(self, line_edit, filter_str):
        f, _ = QFileDialog.getOpenFileName(self, "选择文件", filter=filter_str)
        if f: line_edit.setText(f)

    def save_settings(self, proxy_en, headless_en):
        db.set_setting("base_dir", self.dir_input.text())
        db.set_setting("translator_path", self.trans_input.text())
        db.set_setting("translator_args", self.trans_args.text())
        db.set_setting("proxy_enable", "1" if proxy_en else "0")
        db.set_setting("proxy_addr", self.proxy_addr.text())
        db.set_setting("headless", "1" if headless_en else "0")
        db.set_setting("retry_count", self.retry.text())
        self.accept()

class DetailDialog(QDialog):
    def __init__(self, manga_id, parent=None):
        super().__init__(parent)
        self.manga_id = manga_id
        self.manga_info = db.get_manga_detail(manga_id)
        self.setWindowTitle(f"详情: {self.manga_info['title_romaji']}")
        self.setModal(True)
        self.resize(900, 650)
        self.init_ui()
        self.load_chapters()

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # --- 顶部区域 ---
        top_frame = QFrame()
        top_layout = QHBoxLayout(top_frame)
        
        self.lbl_cover = QLabel()
        self.lbl_cover.setFixedSize(150, 220)
        self.lbl_cover.setStyleSheet("background: #EEE; border: 1px solid #DDD;")
        self.update_cover_display()
        
        info_group = QGroupBox("元数据编辑")
        info_layout = QFormLayout()
        
        # 【修改】调整输入框定义顺序，虽然后面 addRow 顺序才是关键，但保持一致更好
        self.edit_zh = QLineEdit(self.manga_info['title_zh'] or "")
        self.edit_jp = QLineEdit(self.manga_info['title_jp'] or "")
        self.edit_romaji = QLineEdit(self.manga_info['title_romaji'] or "")
        
        btn_upload = QPushButton("上传封面")
        btn_upload.clicked.connect(self.upload_cover)
        
        btn_save_info = QPushButton("💾 保存修改")
        btn_save_info.setStyleSheet("background: #E8F5E9; font-weight: bold; color: #2E7D32;")
        btn_save_info.clicked.connect(self.save_manga_info)
        
        btn_hbox = QHBoxLayout()
        btn_hbox.addWidget(btn_upload)
        btn_hbox.addWidget(btn_save_info)
        
        # 【修改】严格按照 中文 > 日文 > 罗马音 的顺序添加行
        info_layout.addRow("中文名", self.edit_zh)
        info_layout.addRow("日文名", self.edit_jp)
        info_layout.addRow("罗马音", self.edit_romaji)
        info_layout.addRow(btn_hbox)
        
        btn_layout = QVBoxLayout()
        btn_refresh = QPushButton("🔄 更新章节")
        btn_refresh.clicked.connect(self.refresh_chapters)
        btn_trans = QPushButton("🤖 启动机翻")
        btn_trans.clicked.connect(self.run_translator)
        btn_folder = QPushButton("📂 打开目录")
        btn_folder.clicked.connect(self.open_folder)
        btn_delete = QPushButton("❌ 删除记录")
        btn_delete.setStyleSheet("color: red;")
        btn_delete.clicked.connect(self.delete_manga_confirm)
        
        for btn in [btn_refresh, btn_trans, btn_folder, btn_delete]:
            btn_layout.addWidget(btn)
        btn_layout.addStretch()

        info_group.setLayout(info_layout)
        top_layout.addWidget(self.lbl_cover)
        top_layout.addWidget(info_group, 1)
        top_layout.addLayout(btn_layout) 
        

        # --- 中部：章节列表 ---
        list_group = QGroupBox("章节列表")
        list_layout = QVBoxLayout(list_group)
        
        self.list_widget = QListWidget()
        self.list_widget.setAlternatingRowColors(True)
        
        ctrl_layout = QHBoxLayout()
        self.chk_auto_update = QCheckBox("下载前自动检查更新")
        btn_dl_sel = QPushButton("下载选中")
        btn_dl_sel.clicked.connect(self.download_selected)
        btn_dl_all = QPushButton("一键下载未下载")
        btn_dl_all.clicked.connect(self.download_pending)

        self.btn_cancel = QPushButton("⏹ 取消下载")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setStyleSheet("color: red;")
        self.btn_cancel.clicked.connect(self.cancel_download)
        
        ctrl_layout.addWidget(self.chk_auto_update)
        ctrl_layout.addStretch()
        ctrl_layout.addWidget(self.btn_cancel) # [新增] 加入布局
        ctrl_layout.addWidget(btn_dl_sel)
        ctrl_layout.addWidget(btn_dl_all)
        
        ctrl_layout.addWidget(self.chk_auto_update)
        ctrl_layout.addStretch()
        ctrl_layout.addWidget(btn_dl_sel)
        ctrl_layout.addWidget(btn_dl_all)

        list_layout.addWidget(self.list_widget)
        list_layout.addLayout(ctrl_layout)

        # --- 底部：日志 ---
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setMaximumHeight(120)
        self.log_output.setStyleSheet("background: #F5F5F5; font-family: Consolas; font-size: 11px;")

        layout.addWidget(top_frame)
        layout.addWidget(list_group, 1)
        layout.addWidget(self.log_output)

    def update_cover_display(self):
        path = self.manga_info['cover_path']
        if path and os.path.exists(path):
            pixmap = QPixmap(path).scaled(150, 220, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.lbl_cover.setPixmap(pixmap)
        else:
            temp_path = os.path.join(os.getcwd(), "temp_cover.png")
            generate_white_cover(temp_path)
            self.lbl_cover.setPixmap(QPixmap(temp_path))

    def upload_cover(self):
        f, _ = QFileDialog.getOpenFileName(self, "选择封面", filter="Images (*.png *.jpg *.jpeg)")
        if f:
            dest_dir = os.path.join(os.getcwd(), "covers")
            os.makedirs(dest_dir, exist_ok=True)
            ext = os.path.splitext(f)[1]
            dest_path = os.path.join(dest_dir, f"manga_{self.manga_id}{ext}")
            shutil.copy(f, dest_path)
            db.update_manga_cover(self.manga_id, dest_path)
            self.manga_info = db.get_manga_detail(self.manga_id)
            self.update_cover_display()
            self.log("封面已更新")
    
    def save_manga_info(self):
        # 收集当前文本框中的数据
        data = {
            'zh': self.edit_zh.text().strip(),
            'jp': self.edit_jp.text().strip(),
            'romaji': self.edit_romaji.text().strip(),
            'cover': self.manga_info['cover_path']
        }
        # 写入数据库
        db.update_manga_info(self.manga_id, data)
        # 更新类中缓存的信息
        self.manga_info = db.get_manga_detail(self.manga_id)
        
        self.log("✅ 漫画元数据已保存！")
        
        # 刷新主界面的卡片信息（如果主界面存在的话）
        if self.parent():
            self.parent().refresh_grid()

    def load_chapters(self):
        self.list_widget.clear()
        chapters = db.get_chapters(self.manga_id)
        
        for cap in chapters:
            cap_id, ch_str, orig_title, url, is_dl, local_path, source_site = cap
            
            # 校验本地文件
            if is_dl == 1:
                if not local_path or not os.path.exists(local_path):
                    db.conn.cursor().execute("UPDATE chapters SET is_downloaded=0, local_path=NULL WHERE id=?", (cap_id,))
                    db.conn.commit()
                    is_dl = 0
            
            status_icon = "✅" if is_dl else "⬜"
            source_tag = f"[{source_site}]" if source_site else ""
            text = f"{status_icon} {ch_str} - {orig_title} {source_tag}"
            
            item = QListWidgetItem(text)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked if not is_dl else Qt.Checked)
            if is_dl:
                item.setForeground(QColor("#888888"))
            item.setData(Qt.UserRole, cap)
            self.list_widget.addItem(item)

    def log(self, msg):
        timestamp = time.strftime("%H:%M:%S")
        self.log_output.append(f"[{timestamp}] {msg}")
        self.log_output.verticalScrollBar().setValue(self.log_output.verticalScrollBar().maximum())

    def refresh_chapters(self):
        url = self.manga_info['source_url']
        if not url:
            self.log("错误：该漫画没有关联源 URL。")
            return
        
        # 简单推断源，实际应存储 source_site 在 manga 表
        source = "rawkuma" 
        if "nicomanga" in url: source = "nicomanga"
        elif "klmanga" in url: source = "klmanga"
        
        self.log(f"开始更新章节 ({source})...")
        self.thread = WorkerThread("get_chapters", {"url": url, "source": source})
        self.thread.finished_signal.connect(self.on_refresh_done)
        self.thread.error_signal.connect(lambda e: self.log(f"错误: {e}"))
        self.thread.start()

    def on_refresh_done(self, result):
        if result['type'] == 'chapters':
            db.save_chapters(self.manga_id, result['data'], result['source'])
            self.log(f"更新完成。")
            self.load_chapters()

    def run_translator(self):
        exe = db.get_setting("translator_path")
        args_tpl = db.get_setting("translator_args", "-input {path}")
        base_dir = db.get_setting("base_dir")
        folder = self.manga_info['folder_name'] or self.manga_info['title_romaji']
        target = os.path.join(base_dir, folder)
        
        if not exe or not os.path.exists(exe):
            QMessageBox.warning(self, "错误", "请先在设置中配置机翻程序路径")
            return
        
        try:
            cmd_args = args_tpl.replace("{path}", f'"{target}"')
            full_cmd = f'"{exe}" {cmd_args}'
            self.log(f"启动机翻: {full_cmd}")
            subprocess.Popen(full_cmd, shell=True)
        except Exception as e:
            self.log(f"启动失败: {e}")

    def open_folder(self):
        base_dir = db.get_setting("base_dir")
        folder = self.manga_info['folder_name'] or self.manga_info['title_romaji']
        path = os.path.join(base_dir, folder)
        os.makedirs(path, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def delete_manga_confirm(self):
        if QMessageBox.question(self, "确认", "确定要删除该漫画的记录吗？\n(本地文件不会被删除)") == QMessageBox.Yes:
            db.delete_manga(self.manga_id)
            self.accept()
            if self.parent(): self.parent().refresh_grid()

    def execute_download(self, tasks):
        if not tasks:
            self.log("没有需要下载的章节。")
            return
        
        base_dir = db.get_setting("base_dir")
        folder = self.manga_info['folder_name'] or self.manga_info['title_romaji']
        full_path = os.path.join(base_dir, folder)
        
        # 1. 创建线程
        self.thread = WorkerThread("download", {"chapters": tasks, "base_dir": full_path})
        
        # 2. 连接信号
        self.thread.finished_signal.connect(self.on_download_event)
        self.thread.error_signal.connect(lambda e: self.log(e))
        self.thread.progress_signal.connect(self.log)
        
        # 3. [新增] 启动前启用取消按钮
        self.btn_cancel.setEnabled(True) 
        
        # 4. 启动线程
        self.thread.start()
        self.log("下载任务已启动...")

    def on_download_event(self, data):
        if data.get("type") == "progress":
            self.load_chapters()
        elif data.get("type") == "done":
            # [新增] 完成后禁用取消按钮
            self.btn_cancel.setEnabled(False) 
            self.log("所有任务完成。")
            self.load_chapters()

    def download_selected(self):
        tasks = []
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            if item.checkState() == Qt.Checked:
                cap = item.data(Qt.UserRole)
                if cap[4] == 0:
                    tasks.append(cap)
        self.execute_download(tasks)

    def download_pending(self):
        tasks = []
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            cap = item.data(Qt.UserRole)
            if cap[4] == 0:
                tasks.append(cap)
        self.execute_download(tasks)

    def cancel_download(self):
        if hasattr(self, 'thread') and self.thread.isRunning():
            self.thread.cancel()
            self.log("正在停止下载任务，请稍候...")
            self.btn_cancel.setEnabled(False)

    # [新增] 拦截关闭窗口事件
    def closeEvent(self, event):
        if hasattr(self, 'thread') and self.thread.isRunning() and self.thread.task_type == "download":
            reply = QMessageBox.question(self, '确认退出', '下载正在进行中，是否确认取消并退出？',
                                         QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if reply == QMessageBox.Yes:
                self.thread.cancel()
                self.thread.wait() # 阻塞等待线程安全释放Playwright资源
                event.accept()
            else:
                event.ignore()
        else:
            event.accept()


# 需要引入 QThread 的变体或者使用多个 WorkerThread 实例
# 原有的 WorkerThread 是单任务的，我们需要在 AddMangaDialog 中管理多个线程

class AddMangaDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("新建漫画")
        self.setModal(True)
        self.resize(700, 500)
        self.results_data = [] # 存储所有源的搜索结果
        self.search_threads = [] # 存储当前的搜索线程列表
        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout(self)
        
        # 【修改】移除源站选择下拉框，只保留搜索框
        input_layout = QHBoxLayout()
        self.input_keyword = QLineEdit()
        self.input_keyword.setPlaceholderText("输入日文名或罗马音搜索 (将同时搜索所有源站)...")
        self.input_keyword.returnPressed.connect(self.do_search) # 支持回车搜索
        
        btn_search = QPushButton("🔍 全站搜索")
        btn_search.setStyleSheet("background: #E3F2FD; font-weight: bold;")
        btn_search.clicked.connect(self.do_search)
        
        input_layout.addWidget(self.input_keyword, 1)
        input_layout.addWidget(btn_search)
        
        self.list_results = QListWidget()
        self.list_results.itemClicked.connect(self.on_result_click)
        # 增加提示标签
        self.lbl_status = QLabel("就绪")
        self.lbl_status.setStyleSheet("color: #666; font-style: italic;")
        
        preview_frame = QFrame()
        preview_frame.setEnabled(False) # 初始禁用，直到选择结果
        preview_layout = QFormLayout(preview_frame)
        self.preview_title = QLabel("-")
        self.preview_title.setWordWrap(True)
        self.edit_zh = QLineEdit()
        self.edit_jp = QLineEdit()
        self.edit_romaji = QLineEdit()
        
        preview_layout.addRow("标题", self.preview_title)
        preview_layout.addRow("中文名", self.edit_zh)
        preview_layout.addRow("日文名", self.edit_jp)
        preview_layout.addRow("罗马音", self.edit_romaji)
        
        btn_confirm = QPushButton("确认添加并获取章节")
        btn_confirm.clicked.connect(self.confirm_add)
        btn_confirm.setEnabled(False)
        self.btn_confirm = btn_confirm

        layout.addLayout(input_layout)
        layout.addWidget(self.lbl_status)
        layout.addWidget(self.list_results, 1)
        layout.addWidget(preview_frame)
        layout.addWidget(btn_confirm)

    def do_search(self):
        kw = self.input_keyword.text().strip()
        if not kw: 
            QMessageBox.warning(self, "提示", "请输入搜索关键词")
            return
        
        # 中止之前未完成的搜索线程
        for t in getattr(self, 'search_threads',[]):
            if t.isRunning():
                t.cancel()
        self.search_threads =[]
        
        self.list_results.clear()
        self.results_data =[]
        self.preview_title.setText("-")
        self.btn_confirm.setEnabled(False)
        self.lbl_status.setText("正在并发搜索并获取章节统计，请稍候...")
        
        sources =["klmanga", "nicomanga", "rawkuma"]
        for source in sources:
            thread = WorkerThread("search", {"keyword": kw, "source": source})
            thread.finished_signal.connect(self.on_single_search_done)
            thread.error_signal.connect(lambda e, s=source: self.log_error(s, e))
            thread.start()
            self.search_threads.append(thread)

    def log_error(self, source, error_msg):
        # 简单的错误记录，不弹窗打断，只在状态栏或日志体现，因为是多线程
        print(f"[{source}] 搜索错误: {error_msg}")

    def on_single_search_done(self, result):
        if result.get('type') == 'search_item':
            item = result.get('item')
            src = result.get('source')
            item['source_key'] = src
            self.results_data.append(item)
            
            # 显示格式: Title[source]1-56
            display_text = f"{item['title']}[{src}]{item.get('chapter_range', '')}"
            self.list_results.addItem(display_text)
            
        elif result.get('type') == 'search_done':
            src = result.get('source')
            self.lbl_status.setText(f"{src} 节点数据处理完成。")

    def on_result_click(self, item):
        row = self.list_results.row(item)
        if 0 <= row < len(self.results_data):
            data = self.results_data[row]
            self.show_preview(data)


    def show_preview(self, data):
        """填充预览区域"""
        self.preview_title.setText(f"{data['title']} ({data['source_key']})")
        self.edit_romaji.setText(data['title']) # 默认填入
        self.edit_zh.setText("")
        self.edit_jp.setText("")
        
        # 保存当前选中的 URL 和源到实例变量供 confirm_add 使用
        self.selected_url = data['url']
        self.selected_source = data['source_key']
        self.selected_chapters = data.get('chapters_raw') # 如果上面加载了，可以直接用
        
        # 启用确认按钮
        self.btn_confirm.setEnabled(True)
        # 启用预览框控件
        for child in self.findChildren(QWidget):
            if child.parent() == self.findChild(QFrame): # 粗略判断在 preview_frame 内
                child.setEnabled(True)

    def confirm_add(self):
        if not hasattr(self, 'selected_url'):
            return
            
        romaji = self.edit_romaji.text() or self.preview_title.text().split(' [')[0]
        folder_name = clean_filename(romaji)
        
        # 1. 先写入 manga 表
        manga_id = db.add_manga({
            "zh": self.edit_zh.text(),
            "jp": self.edit_jp.text(),
            "romaji": romaji,
            "cover": "",
            "folder": folder_name,
            "url": self.selected_url
        })
        
        # 新增下面两行代码存储状态供主窗口调用
        self.new_manga_id = manga_id
        self.new_folder = folder_name

        self.btn_confirm.setEnabled(False)
        self.lbl_status.setText("正在保存章节数据到数据库...")
        
        # 2. 保存章节
        # 如果之前预加载过 chapters_raw，直接用；否则需要重新跑一遍 get_chapters (这里假设预加载成功了)
        if hasattr(self, 'selected_chapters') and self.selected_chapters:
            db.save_chapters(manga_id, self.selected_chapters, self.selected_source)
            QMessageBox.information(self, "成功", f"漫画已添加！\n来源：{self.selected_source}\n章节数：{len(self.selected_chapters)}")
            self.accept()
        else:
            # 兜底：如果没预加载（理论上不会，因为按钮是加载完才启用的），则再跑一次
            thread = WorkerThread("get_chapters", {"url": self.selected_url, "source": self.selected_source})
            thread.finished_signal.connect(lambda r: self.on_final_save_done(manga_id, r))
            thread.start()

    def on_final_save_done(self, manga_id, result):
        if result['type'] == 'chapters':
            db.save_chapters(manga_id, result['data'], result['source'])
            QMessageBox.information(self, "成功", "漫画已添加！")
            self.accept()
        else:
            QMessageBox.warning(self, "失败", "获取章节失败，添加取消。")
            # 这里可能需要回滚 manga 记录，简单起见暂不回滚，用户可手动删除
            self.reject()

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("RawMangaDownloader")
        self.resize(1000, 700)
        self.setStyleSheet("""
            QMainWindow { background-color: #FAFAFA; }
            QPushButton { background: #FFF; border: 1px solid #DDD; padding: 6px 12px; border-radius: 4px; }
            QPushButton:hover { background: #F0F0F0; border-color: #BBB; }
            QLineEdit { padding: 6px; border: 1px solid #DDD; border-radius: 4px; background: #FFF; }
        """)
        self.init_ui()
        self.refresh_grid()

    def init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(15, 15, 15, 15)

        header = QHBoxLayout()
        lbl_title = QLabel("📚 我的漫画库")
        lbl_title.setFont(QFont("Segoe UI", 16, QFont.Bold))
        
        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("搜索本地漫画...")
        
        btn_new = QPushButton("➕ 新建漫画")
        btn_new.setStyleSheet("background: #E3F2FD; border-color: #90CAF9; font-weight: bold;")
        btn_new.clicked.connect(self.open_add)
        
        btn_settings = QPushButton("⚙️ 设置")
        btn_settings.clicked.connect(self.open_settings)
        
        header.addWidget(lbl_title)
        header.addWidget(self.search_box, 1)
        header.addWidget(btn_new)
        header.addWidget(btn_settings)
        
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.container = QWidget()
        self.grid_layout = QGridLayout(self.container)
        self.grid_layout.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.scroll.setWidget(self.container)
        
        layout.addLayout(header)
        layout.addWidget(self.scroll)

    def refresh_grid(self):
    # 1. 清空现有布局
        while self.grid_layout.count():
            item = self.grid_layout.takeAt(0)
            if item.widget(): 
                item.widget().deleteLater()
        
        mangas = db.get_all_manga()
        col_count = 6
        
        # 设定 B6 比例参数 (宽 : 高 = 1 : 1.414)
        target_width = 130
        target_height = int(target_width * 1.414) # 约 184px
        
        for idx, (m_id, zh, jp, romaji, cover) in enumerate(mangas):
            title = zh if zh else (jp if jp else romaji)
            
            # --- 创建卡片容器 ---
            card = QPushButton()
            card.setFixedWidth(150)
            # 移除自适应高度，改为固定宽度且根据内容最小化高度
            card.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Minimum)
            card.setStyleSheet("""
                QPushButton {
                    background: #FFF; 
                    border: 1px solid #EEE; 
                    border-radius: 8px; 
                    padding: 5px; 
                    text-align: center;
                }
            """)
            
            v_layout = QVBoxLayout(card)
            v_layout.setContentsMargins(10, 10, 10, 10)
            v_layout.setSpacing(8)
            
            # --- 图片处理 (强制 B6 比例) ---
            lbl_img = QLabel()
            lbl_img.setAlignment(Qt.AlignCenter)
            lbl_img.setFixedSize(target_width, target_height) # 强制 Label 容器为 B6 尺寸
            
            if cover and os.path.exists(cover):
                pixmap = QPixmap(cover)
            else:
                temp = os.path.join(os.getcwd(), "temp.png")
                if not os.path.exists(temp): 
                    generate_white_cover(temp)
                pixmap = QPixmap(temp)
            
            # 使用 Qt.IgnoreAspectRatio 强制拉伸图片填充 B6 矩形
            scaled_pixmap = pixmap.scaled(
                target_width, 
                target_height, 
                Qt.IgnoreAspectRatio, 
                Qt.SmoothTransformation
            )
            lbl_img.setPixmap(scaled_pixmap)
            
            # --- 标题处理 ---
            lbl_title = QLabel(title)
            lbl_title.setWordWrap(True)
            lbl_title.setAlignment(Qt.AlignCenter)
            lbl_title.setStyleSheet("font-weight: bold; color: #333;")
            
            # 组装布局
            v_layout.addWidget(lbl_img)
            v_layout.addWidget(lbl_title)
            
            # 添加到栅格布局
            row = idx // col_count
            col = idx % col_count
            self.grid_layout.addWidget(card, row, col)
        
        mangas = db.get_all_manga()
        col_count = 6
        # 接收5个参数，并实现 中文＞日文＞罗马音 的优先级显示
        for idx, (m_id, zh, jp, romaji, cover) in enumerate(mangas):
            title = zh if zh else (jp if jp else romaji)
            
            card = QPushButton()
            card.setFixedSize(140, 200)
            card.setStyleSheet("QPushButton {background: #FFF; border: 1px solid #EEE; border-radius: 8px; padding: 5px; text-align: center;}")
            
            v_layout = QVBoxLayout(card)
            lbl_img = QLabel()
            lbl_img.setFixedSize(130, 170)
            lbl_img.setAlignment(Qt.AlignCenter)
            if cover and os.path.exists(cover):
                pixmap = QPixmap(cover).scaled(130, 170, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                lbl_img.setPixmap(pixmap)
            else:
                temp = os.path.join(os.getcwd(), "temp.png")
                generate_white_cover(temp)
                lbl_img.setPixmap(QPixmap(temp))
            
            lbl_name = QLabel(title)
            lbl_name.setWordWrap(True)
            lbl_name.setAlignment(Qt.AlignCenter)
            lbl_name.setFont(QFont("Segoe UI", 10))
            
            v_layout.addWidget(lbl_img)
            v_layout.addWidget(lbl_name)
            card.clicked.connect(lambda checked, mid=m_id: self.open_detail(mid))
            
            row = idx // col_count
            col = idx % col_count
            self.grid_layout.addWidget(card, row, col)

    def open_add(self):
        dlg = AddMangaDialog(self)
        if dlg.exec() == QDialog.Accepted:
            self.refresh_grid()
            # 从外部触发完全独立的封面获取逻辑
            if hasattr(dlg, 'new_manga_id'):
                self.start_cover_download(dlg.new_manga_id, dlg.selected_url, dlg.selected_source, dlg.new_folder)

    def open_settings(self):
        SettingsDialog(self).exec()

    def open_detail(self, manga_id):
        dlg = DetailDialog(manga_id, self)
        dlg.exec()
        self.refresh_grid()

    def start_cover_download(self, manga_id, url, source, folder_name):
        base_dir = db.get_setting("base_dir")
        save_dir = os.path.join(base_dir, folder_name)
        
        self.cover_thread = WorkerThread("download_cover", {
            "source": source, 
            "url": url, 
            "save_dir": save_dir, 
            "manga_id": manga_id
        })
        self.cover_thread.finished_signal.connect(self.on_cover_downloaded)
        self.cover_thread.start()

    def on_cover_downloaded(self, result):
        if result.get("type") == "cover_downloaded":
            self.refresh_grid()

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setFont(QFont("Segoe UI", 10))
    window = MainWindow()
    window.show()
    sys.exit(app.exec())