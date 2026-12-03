import os
from dotenv import load_dotenv

load_dotenv()
class Config:
    DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
    DB_PORT = int(os.getenv("DB_PORT", 3306))
    DB_USER = os.getenv("DB_USER", "root")
    DB_PASSWORD = os.getenv("DB_PASSWORD", "")
    DB_NAME = os.getenv("DB_NAME", "nlpilot")

    OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
    # Ollama 默认 num_ctx=2048：15 个工具 + 系统提示词 + 工具结果会撑爆窗口，
    # 模型看不到工具结果，只会回“请问你要查什么”。这里显式给大窗口。
    OLLAMA_NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", "8192"))

    PORT = int(os.getenv("FLASK_PORT", 5001))
    DEBUG = os.getenv("FLASK_DEBUG", "true").lower() == "true"
    # 多步循环开关：默认关，稳定后再打开
    CHAT_LOOP = os.getenv("CHAT_LOOP", "0") == "1"
    CHAT_MAX_STEPS = int(os.getenv("CHAT_MAX_STEPS", 3))
    CHAT_HISTORY_TURNS = int(os.getenv("CHAT_HISTORY_TURNS", 3))

    # 系统日志：LOG_TEE=0 关闭捕获；LOG_CONSOLE=0 不在终端打印
    LOG_TEE = os.getenv("LOG_TEE", "1") == "1"
    LOG_CONSOLE = os.getenv("LOG_CONSOLE", "1") == "1"
    # 放开纯文本回答：模型不调工具时，直接把它的话返回（默认开，观察效果）
    FREE_CHAT = os.getenv("FREE_CHAT", "1") == "1"
    # 知识通道：检索最高分达到阈值才走，否则落回工具
    KB_ROUTE = os.getenv("KB_ROUTE", "1") == "1"
    KB_ROUTE_THRESHOLD = float(os.getenv("KB_ROUTE_THRESHOLD", "0.6"))
    # 意图分类的"敢赌"阈值：kb 与 data 相似度差小于它就退回工具
    ROUTE_MARGIN = float(os.getenv("ROUTE_MARGIN", "0.02"))

    # ---------------- 语音识别（ASR，可选） ----------------
    ASR_ENABLED = os.getenv("ASR_ENABLED", "1") == "1"
    ASR_MODEL = os.getenv("ASR_MODEL", "F:/models/faster-whisper-small")
    ASR_DEVICE = os.getenv("ASR_DEVICE", "cpu")
    ASR_COMPUTE = os.getenv("ASR_COMPUTE", "int8")
    ASR_MAX_SECONDS = float(os.getenv("ASR_MAX_SECONDS", "30"))
    ASR_VAD = os.getenv("ASR_VAD", "1") == "1"
    ASR_MAX_BYTES = int(float(os.getenv("ASR_MAX_MB", "6")) * 1024 * 1024)