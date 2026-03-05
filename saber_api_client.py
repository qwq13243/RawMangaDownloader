import os
import base64
import requests
import time
from core.database import db
from PySide6.QtWidgets import QDialog, QVBoxLayout, QProgressBar, QLabel, QMessageBox, QPushButton
from PySide6.QtCore import Qt, QThread, Signal

class SaberAPI:
    def __init__(self, base_url=None):
        # 优先使用传入的 base_url，否则从数据库读取
        if base_url:
            self.base_url = base_url
        else:
            self.base_url = db.get_setting("saber_server_url", "http://127.0.0.1:5000")
            
        self.session = requests.Session()
        self.trans_config = self._fetch_server_settings()

    def _fetch_server_settings(self):
        config = {"model_provider": "siliconflow", "api_key": "", "model_name": "", "custom_base_url": ""}
        try:
            res = self.session.get(f"{self.base_url}/api/get_settings").json()
            if res.get("success"):
                settings = res.get("settings", {})
                config["model_provider"] = settings.get("modelProvider", "siliconflow")
                config["api_key"] = settings.get("apiKey", "")
                config["model_name"] = settings.get("modelName", "")
                config["custom_base_url"] = settings.get("customBaseUrl", "")

                if config["model_provider"] == "siliconflow" and not config["custom_base_url"]:
                    config["custom_base_url"] = "https://api.siliconflow.cn/v1"
        except Exception:
            pass
        return config

    def _encode_image(self, file_path):
        with open(file_path, "rb") as image_file:
            return base64.b64encode(image_file.read()).decode('utf-8')

    def _decode_image(self, base64_str, output_path):
        if ',' in base64_str:
            base64_str = base64_str.split(',')[1]
        image_data = base64.b64decode(base64_str)
        with open(output_path, "wb") as f:
            f.write(image_data)

    def process_single_image(self, image_path, output_path, max_retries=3):
        for attempt in range(max_retries):
            try:
                b64_image = self._encode_image(image_path)
                
                # 1. Detect
                res_detect = self.session.post(f"{self.base_url}/api/parallel/detect", json={"image": b64_image}).json()
                if not res_detect.get("success"): raise Exception(res_detect.get('error'))
                bubble_coords = res_detect.get("bubble_coords",[])
                raw_mask = res_detect.get("raw_mask")
                textlines_per_bubble = res_detect.get("textlines_per_bubble",[])
                # 新增获取自动排版方向
                auto_dirs_raw = res_detect.get("auto_directions",[])
                auto_directions = [
                    "vertical" if d == "v" else "horizontal" if d == "h" else "vertical"
                    for d in auto_dirs_raw
                ]
                if not bubble_coords:
                    self._decode_image(b64_image, output_path)
                    return True

                # 2. OCR
                res_ocr = self.session.post(f"{self.base_url}/api/parallel/ocr", json={"image": b64_image, "bubble_coords": bubble_coords, "textlines_per_bubble": textlines_per_bubble}).json()
                if not res_ocr.get("success"): raise Exception(res_ocr.get('error'))
                original_texts = res_ocr.get("original_texts",[])

                # 3. Color
                res_color = self.session.post(f"{self.base_url}/api/parallel/color", json={"image": b64_image, "bubble_coords": bubble_coords, "textlines_per_bubble": textlines_per_bubble}).json()
                if not res_color.get("success"): raise Exception(res_color.get('error'))
                colors = res_color.get("colors",[])

                # 4. Translate
                res_translate = self.session.post(f"{self.base_url}/api/parallel/translate", json={
                    "original_texts": original_texts,
                    "model_provider": self.trans_config["model_provider"],
                    "api_key": self.trans_config["api_key"],
                    "model_name": self.trans_config["model_name"],
                    "custom_base_url": self.trans_config["custom_base_url"]
                }).json()
                if not res_translate.get("success"): raise Exception(res_translate.get('error'))
                translated_texts = res_translate.get("translated_texts",[])

                # 5. Inpaint
                res_inpaint = self.session.post(f"{self.base_url}/api/parallel/inpaint", json={
                    "image": b64_image, 
                    "bubble_coords": bubble_coords, 
                    "raw_mask": raw_mask,
                    "method": "lama",
                    "mask_dilate_size": 20,           # 新增：掩膜膨胀像素，清理抗锯齿和残留边缘
                    "mask_box_expand_ratio": 5       # 新增：包围框扩大比例(%)，覆盖周边的注音(Furigana)及标点
                }).json()
                if not res_inpaint.get("success"): raise Exception(res_inpaint.get('error'))
                clean_image = res_inpaint.get("clean_image")

                # 6. Render
                bubble_states =[]
                for i in range(len(bubble_coords)):
                    bubble_states.append({
                        "coords": bubble_coords[i],
                        "originalText": original_texts[i] if i < len(original_texts) else "",
                        "translatedText": translated_texts[i] if i < len(translated_texts) else "",
                        "autoFgColor": colors[i].get("autoFgColor") if i < len(colors) else None,
                        "autoBgColor": colors[i].get("autoBgColor") if i < len(colors) else None,
                        # 新增参数如下
                        "textColor": colors[i].get("textColor") if i < len(colors) else "#000000",
                        "fillColor": colors[i].get("bgColor") if i < len(colors) else "#FFFFFF",
                        "textDirection": auto_directions[i] if i < len(auto_directions) else "vertical",
                        "autoTextDirection": auto_directions[i] if i < len(auto_directions) else "vertical"
                    })

                res_render = self.session.post(f"{self.base_url}/api/parallel/render", json={
                    "clean_image": clean_image, 
                    "bubble_states": bubble_states, 
                    "autoFontSize": True,
                    "strokeEnabled": True  # 启动文本描边
                }).json()
                if not res_render.get("success"): raise Exception(res_render.get('error'))
                
                self._decode_image(res_render.get("final_image"), output_path)
                return True

            except Exception as e:
                if attempt == max_retries - 1:
                    return False
                time.sleep(2)

class TranslationWorker(QThread):
    # 发送日志消息，格式如: (----- 5/20) 或 错误信息
    log_signal = Signal(str)
    # 章节翻译完成，回传章节 ID 供数据库更新
    chapter_finished = Signal(int)
    # 所有任务完成
    finished_all = Signal()

    def __init__(self, tasks):
        super().__init__()
        # tasks 结构:[{"cap_id": int, "base_dir": str, "ch_title": str}, ...]
        self.tasks = tasks
        self.api_client = None # 延迟到 run 中初始化
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def find_actual_image_folder(self, root_path):
        """寻找包含图片的深层子目录"""
        valid_exts = ('.png', '.jpg', '.jpeg', '.webp')
        for dirpath, _, filenames in os.walk(root_path):
            if any(f.lower().endswith(valid_exts) for f in filenames):
                return dirpath
        return root_path

    def run(self):
        try:
            self.api_client = SaberAPI()
            
            for task in self.tasks:
                if self._is_cancelled:
                    break
                
                cap_id = task["cap_id"]
                ch_title = task["ch_title"]
                level_1_dir = os.path.join(task["base_dir"], ch_title)
                manga_title = task.get("manga_title", "")
                prefix = f"[{manga_title}] " if manga_title else ""
                
                if not os.path.exists(level_1_dir):
                    self.log_signal.emit(f"{prefix}[{ch_title}] 未找到本地文件夹，已跳过")
                    continue

                actual_img_dir = self.find_actual_image_folder(level_1_dir)
                valid_exts = ('.png', '.jpg', '.jpeg', '.webp')
                images =[f for f in os.listdir(actual_img_dir) if f.lower().endswith(valid_exts)]
                total = len(images)

                if total == 0:
                    self.log_signal.emit(f"{prefix}[{ch_title}] 文件夹为空")
                    continue
                
                trans_dir = os.path.join(level_1_dir, f"Trans_{ch_title}")
                os.makedirs(trans_dir, exist_ok=True)
                
                self.log_signal.emit(f"{prefix}[{ch_title}] 开始翻译...")
                success_count = 0
                
                for i, img_name in enumerate(images):
                    if self._is_cancelled:
                        break
                    
                    in_path = os.path.join(actual_img_dir, img_name)
                    out_path = os.path.join(trans_dir, img_name)
                    
                    if os.path.exists(out_path):
                        success_count += 1
                        continue
                    
                    if self.api_client.process_single_image(in_path, out_path):
                        success_count += 1
                    
                    bar = '-' * (i + 1)
                    space = ' ' * (total - i - 1)
                    self.log_signal.emit(f"{prefix}[{ch_title}] 进度: ({bar}{space} {i+1}/{total})")

                if not self._is_cancelled:
                    self.chapter_finished.emit(cap_id)
                    self.log_signal.emit(f"{prefix}[{ch_title}] 翻译完成!")

            self.finished_all.emit()

        except Exception as e:
            self.log_signal.emit(f"线程发生致命错误: {str(e)}")


class TranslationProgressDialog(QDialog):
    """
    提供给外部调用的进度条弹窗 UI
    """
    def __init__(self, input_folder, output_folder, parent=None):
        super().__init__(parent)
        self.setWindowTitle("图片翻译中...")
        self.setFixedSize(400, 150)
        self.setModal(True)
        
        self.input_folder = input_folder
        self.output_folder = output_folder
        
        self.init_ui()
        self.start_translation()

    def init_ui(self):
        layout = QVBoxLayout(self)
        
        self.lbl_status = QLabel("准备开始翻译...")
        self.lbl_status.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.lbl_status)
        
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)
        
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.cancel_translation)
        layout.addWidget(self.btn_cancel)

    def start_translation(self):
        # 修正：构造 TranslationWorker 需要的任务格式
        # 这里的 input_folder 是要翻译的章节/文件夹路径
        # TranslationWorker 期望 tasks 是一个 list[dict]
        # dict 结构: {"cap_id": int, "base_dir": str, "ch_title": str, "manga_title": str}
        # 对于独立调用，我们可以伪造一个任务
        
        # 假设 self.input_folder 是类似 ".../MangaName/Chapter1"
        base_dir = os.path.dirname(self.input_folder)
        ch_title = os.path.basename(self.input_folder)
        
        # 如果是顶层目录，可能需要调整
        if not base_dir:
            base_dir = os.path.abspath(os.path.join(self.input_folder, ".."))
            ch_title = os.path.basename(os.path.abspath(self.input_folder))

        task = {
            "cap_id": 0, # 独立模式下没有 ID
            "base_dir": base_dir,
            "ch_title": ch_title,
            "manga_title": "Local Task"
        }
        
        self.worker = TranslationWorker([task])
        self.worker.log_signal.connect(self.update_log) # TranslationWorker 使用 log_signal(str)
        self.worker.finished_all.connect(self.on_finished)
        # TranslationWorker 没有 error_occurred，它使用 log_signal 报告错误
        # self.worker.error_occurred.connect(self.on_error) 
        self.worker.start()

    def update_log(self, msg):
        # 解析 msg 来更新进度条
        # 格式: [Title] 进度: (---- 5/20)
        self.lbl_status.setText(msg)
        if "进度:" in msg and "/" in msg:
            try:
                # 提取 5/20
                parts = msg.split("/")
                current = int(parts[0].split()[-1])
                total = int(parts[1].replace(")", "").strip())
                percent = int((current / total) * 100)
                self.progress_bar.setValue(percent)
            except:
                pass
        elif "完成!" in msg:
            self.progress_bar.setValue(100)

    def on_finished(self): # TranslationWorker finished_all 是无参数信号
        self.lbl_status.setText("处理完成！")
        self.btn_cancel.setText("关闭")
        QMessageBox.information(self, "翻译完成", "所有任务已完成。")

    # def on_error(self, err_msg): ... (不再需要，合并到 update_log)

    def cancel_translation(self):
        if hasattr(self, 'worker') and self.worker.isRunning():
            self.worker.cancel()
            self.lbl_status.setText("正在取消...")
            self.btn_cancel.setEnabled(False)
            self.worker.wait() # 等待线程安全结束
        self.accept()
        
    def closeEvent(self, event):
        self.cancel_translation()
        event.accept()