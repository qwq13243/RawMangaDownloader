# config_manager.py
import json
import os

CONFIG_FILE = "config.json"
DEFAULT_CONFIG = {
    "default_save_path": os.path.join(os.getcwd(), "Downloads"),
    "headless_mode": True,
    "proxy": ""
}

def load_config():
    if not os.path.exists(CONFIG_FILE):
        save_config(DEFAULT_CONFIG)
        return DEFAULT_CONFIG
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except:
        return DEFAULT_CONFIG

def save_config(config):
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, indent=4, ensure_ascii=False)

def get_default_path():
    return load_config().get("default_save_path", DEFAULT_CONFIG["default_save_path"])

def set_default_path(path):
    config = load_config()
    config["default_save_path"] = path
    save_config(config)