import sqlite3
import json
import os
import re
import secrets
import random
import threading
import time
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from functools import wraps
from pathlib import Path
from flask import Flask, Response, abort, g, jsonify, request, send_file, stream_with_context
from flask_cors import CORS
from werkzeug.security import check_password_hash, generate_password_hash
import httpx
from google import genai
from google.genai import types

app = Flask(__name__)
CORS(app)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "datapre" / "nihon_assistant_data.db"
ANNO_DIR = BASE_DIR / "datapre" / "grammar_annotate"


def load_local_env_file(path: Path) -> None:
    if not path.exists() or not path.is_file():
        return

    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or key in os.environ:
            continue

        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]

        os.environ[key] = value


def load_local_env() -> None:
    for candidate in (BASE_DIR / ".env", BASE_DIR / ".env.local"):
        load_local_env_file(candidate)


load_local_env()

GENAI_MODEL = os.getenv("GENAI_MODEL", "gemini-2.5-flash")
GENAI_API_VERSION = os.getenv("GENAI_API_VERSION", "v1beta")
GENAI_SSL_VERIFY = os.getenv("GENAI_SSL_VERIFY", "true").strip().lower() not in {"0", "false", "no", "off"}
GENAI_HTTP_PROXY = (
    os.getenv("GENAI_HTTP_PROXY")
    or os.getenv("HTTP_PROXY")
    or os.getenv("HTTPS_PROXY")
    or ""
).strip() or None

GRAMMAR_SEARCH_CACHE_TTL_SECONDS = int(os.getenv("GRAMMAR_SEARCH_CACHE_TTL_SECONDS", "900"))
GRAMMAR_SEARCH_CACHE_MAX_SIZE = int(os.getenv("GRAMMAR_SEARCH_CACHE_MAX_SIZE", "300"))
GRAMMAR_SEARCH_CACHE: dict[str, dict] = {}
GRAMMAR_SEARCH_CACHE_LOCK = threading.Lock()


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    nickname TEXT NOT NULL DEFAULT '',
    -- 每日背单词数量（每次复习推送的上限），用户可在单词本页修改
    daily_word_limit INTEGER NOT NULL DEFAULT 30,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_element_mastery (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    element_type TEXT NOT NULL,
    element_id INTEGER NOT NULL,
    mastery REAL NOT NULL DEFAULT 50,
    correct_count INTEGER NOT NULL DEFAULT 0,
    wrong_count INTEGER NOT NULL DEFAULT 0,
    total_attempts INTEGER NOT NULL DEFAULT 0,
    streak INTEGER NOT NULL DEFAULT 0,
    last_reviewed_at TEXT,
    next_review_at TEXT,
    UNIQUE(user_id, element_type, element_id)
);
CREATE TABLE IF NOT EXISTS user_wordbook (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    word_id INTEGER NOT NULL,
    chapter INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE(user_id, word_id)
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_mastery_user ON user_element_mastery(user_id);
CREATE INDEX IF NOT EXISTS idx_wordbook_user ON user_wordbook(user_id);
-- 复习队列已并入 user_element_mastery（next_review_at + mastery 足以推导），
-- 这里保留 DROP 让旧库下次启动时自动清理遗留表（已备份，重复执行无副作用）
DROP TABLE IF EXISTS user_review_queue;
"""


def ensure_schema() -> None:
    """Create auth / learning-behavior tables idempotently at startup."""
    conn = get_db()
    try:
        conn.executescript(SCHEMA_SQL)
        # 旧库补列：CREATE TABLE IF NOT EXISTS 不会给已存在的表加字段，需显式迁移
        if not column_exists(conn, "users", "daily_word_limit"):
            conn.execute("ALTER TABLE users ADD COLUMN daily_word_limit INTEGER NOT NULL DEFAULT 30")
        conn.commit()
    finally:
        conn.close()


def table_exists(conn, table_name: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    )
    return cur.fetchone() is not None


def column_exists(conn, table_name: str, col_name: str) -> bool:
    cur = conn.execute(f"PRAGMA table_info({table_name})")
    return any(row[1] == col_name for row in cur.fetchall())


def pick_table(conn, primary: str, fallback: str | None = None) -> str:
    if table_exists(conn, primary):
        return primary
    if fallback and table_exists(conn, fallback):
        return fallback
    return primary


def sentence_cols(conn):
    table = "sentence"
    jp_col = "jp_sentence" if column_exists(conn, table, "jp_sentence") else "japanese"
    seg_col = "jp_sentence_seg" if column_exists(conn, table, "jp_sentence_seg") else "japanese_segmented"
    group_col = "group_id" if column_exists(conn, table, "group_id") else "grid"
    return jp_col, seg_col, group_col


def sentence_meta_select(conn, alias: str = "s"):
    jp_col, _, group_col = sentence_cols(conn)
    has_group_type = column_exists(conn, "sentence", "group_type")
    has_group_title = column_exists(conn, "sentence", "group_title")
    has_speaker = column_exists(conn, "sentence", "speaker")
    has_content = column_exists(conn, "sentence", "content")
    has_sentence_group_table = table_exists(conn, "sentence_group")
    sentence_group_key_col = (
        "group_id"
        if has_sentence_group_table and column_exists(conn, "sentence_group", "group_id")
        else "id"
    )
    has_sentence_group_title = has_sentence_group_table and column_exists(conn, "sentence_group", "title")
    has_sentence_group_type = has_sentence_group_table and column_exists(conn, "sentence_group", "type")

    speaker_case = (
        f"CASE "
        f"WHEN INSTR({alias}.{jp_col}, ':') > 0 THEN TRIM(SUBSTR({alias}.{jp_col}, 1, INSTR({alias}.{jp_col}, ':') - 1)) "
        f"WHEN INSTR({alias}.{jp_col}, '：') > 0 THEN TRIM(SUBSTR({alias}.{jp_col}, 1, INSTR({alias}.{jp_col}, '：') - 1)) "
        f"ELSE '' END"
    )
    content_case = (
        f"CASE "
        f"WHEN INSTR({alias}.{jp_col}, ':') > 0 THEN TRIM(SUBSTR({alias}.{jp_col}, INSTR({alias}.{jp_col}, ':') + 1)) "
        f"WHEN INSTR({alias}.{jp_col}, '：') > 0 THEN TRIM(SUBSTR({alias}.{jp_col}, INSTR({alias}.{jp_col}, '：') + 1)) "
        f"ELSE {alias}.{jp_col} END"
    )
    inferred_type = (
        f"CASE "
        f"WHEN INSTR({alias}.{jp_col}, ':') > 0 OR INSTR({alias}.{jp_col}, '：') > 0 THEN 'dialogue' "
        f"ELSE 'single' END"
    )

    sentence_type_expr = f"NULLIF({alias}.group_type, '')" if has_group_type else "NULL"
    group_table_type_expr = (
        f"(SELECT NULLIF(sg.type, '') FROM sentence_group sg WHERE sg.{sentence_group_key_col} = {alias}.{group_col} LIMIT 1)"
        if has_sentence_group_type
        else "NULL"
    )
    type_expr = f"COALESCE({group_table_type_expr}, {sentence_type_expr}, {inferred_type})"
    default_title_expr = f"CASE WHEN {type_expr} = 'dialogue' THEN '对话' WHEN {type_expr} = 'essay' THEN '短文' ELSE '例句' END"
    sentence_title_expr = f"NULLIF({alias}.group_title, '')" if has_group_title else "NULL"
    group_table_title_expr = (
        f"(SELECT NULLIF(sg.title, '') FROM sentence_group sg WHERE sg.{sentence_group_key_col} = {alias}.{group_col} LIMIT 1)"
        if has_sentence_group_title
        else "NULL"
    )
    title_expr = f"COALESCE({group_table_title_expr}, {sentence_title_expr}, {default_title_expr})"
    speaker_expr = f"COALESCE(NULLIF({alias}.speaker, ''), {speaker_case})" if has_speaker else speaker_case
    content_expr = f"COALESCE(NULLIF({alias}.content, ''), {content_case})" if has_content else content_case

    return (
        f"{alias}.{group_col} AS group_id",
        f"{type_expr} AS group_type",
        f"{title_expr} AS group_title",
        f"{speaker_expr} AS speaker",
        f"{content_expr} AS content",
    )


def token_select_sql(conn, word_table: str) -> str:
    has_pos = column_exists(conn, "sentence_word_grammar", "pos")
    pos_expr = "st.pos" if has_pos else "'' AS pos"
    return f"""
        SELECT st.token_index, st.surface, {pos_expr}, st.word_id, st.grammar_id,
               COALESCE(w.kana, '') as kana, COALESCE(w.kanji, '') as kanji, COALESCE(w.chinese, '') as chinese,
               COALESCE(w.english, '') as english
        FROM sentence_word_grammar st
        LEFT JOIN {word_table} w ON st.word_id = w.id
        WHERE st.sentence_id = ?
        ORDER BY st.token_index
    """


def split_segmented_tokens(segmented_text: str | None, fallback_text: str | None = None) -> list[str]:
    segmented = (segmented_text or "").replace("\u3000", " ")
    segmented = segmented.replace("/", " ").replace("／", " ")
    segmented = segmented.replace("|", " ").strip()
    if segmented:
        tokens = [part for part in segmented.split() if part]
        if tokens:
            return tokens
    fallback = (fallback_text or "").strip()
    return [fallback] if fallback else []


def build_sentence_tokens(segmented_text: str | None, japanese_text: str | None, mapped_rows: list[dict]) -> list[dict]:
    full_surfaces = split_segmented_tokens(segmented_text, japanese_text)
    mapped_by_index: dict[int, dict] = {}
    for row in mapped_rows:
        idx = row.get("token_index")
        if isinstance(idx, int):
            mapped_by_index[idx] = row

    if full_surfaces:
        merged = []
        for idx, surface in enumerate(full_surfaces):
            mapped = mapped_by_index.get(idx, {})
            merged.append(
                {
                    "token_index": idx,
                    "surface": mapped.get("surface") or surface,
                    "pos": mapped.get("pos", ""),
                    "word_id": mapped.get("word_id"),
                    "grammar_id": mapped.get("grammar_id"),
                    "kana": mapped.get("kana", ""),
                    "kanji": mapped.get("kanji", ""),
                    "chinese": mapped.get("chinese", ""),
                    "english": mapped.get("english", ""),
                }
            )
        return merged

    return mapped_rows


def tts_audio_id_expr(conn, entity_type: str, entity_id_expr: str) -> str:
    if not table_exists(conn, "tts_audio"):
        return "NULL"
    if not column_exists(conn, "tts_audio", "id"):
        return "NULL"
    return (
        "(SELECT ta.id FROM tts_audio ta "
        f"WHERE ta.entity_type = '{entity_type}' "
        f"AND ta.entity_id = {entity_id_expr} "
        "AND COALESCE(ta.status, 'done') = 'done' "
        "ORDER BY ta.updated_at DESC, ta.id DESC LIMIT 1)"
    )


def resolve_tts_file_path(raw_path: str | None, entity_type: str | None = None, entity_id: int | None = None) -> Path | None:
    base_audio_dir = DB_PATH.parent / "text2speech" / "audio"
    candidates: list[Path] = []

    if raw_path:
        p = Path(raw_path)
        candidates.append(p)

        normalized = str(raw_path).replace("\\", "/").strip()
        if normalized:
            if normalized.startswith("audio/"):
                candidates.append(base_audio_dir / normalized[len("audio/") :])

            normalized_lc = normalized.lower()
            marker_full = "datapre/text2speech/audio/"
            marker_full_lc = marker_full.lower()
            if marker_full_lc in normalized_lc:
                idx = normalized_lc.index(marker_full_lc)
                rel = normalized[idx + len(marker_full) :]
                candidates.append(base_audio_dir / rel)

            marker_audio = "/audio/"
            if marker_audio in normalized_lc:
                idx = normalized_lc.index(marker_audio)
                rel = normalized[idx + len(marker_audio) :]
                candidates.append(base_audio_dir / rel)

    if entity_type and entity_id and (base_audio_dir / entity_type).exists():
        pattern = f"{entity_type}_{entity_id}.mp3"
        candidates.extend(sorted((base_audio_dir / entity_type).glob(f"chapter_*/{pattern}")))

    seen = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if cand.exists() and cand.is_file():
            return cand

    return None


def llm_get_api_key() -> str:
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise ValueError("Missing GEMINI_API_KEY or GOOGLE_API_KEY. Set it in your environment or .env file.")
    return api_key


def llm_get_client() -> genai.Client:
    http_client_kwargs = {
        "verify": GENAI_SSL_VERIFY,
        "trust_env": True,
        "timeout": httpx.Timeout(60.0, connect=20.0),
    }
    if GENAI_HTTP_PROXY:
        http_client_kwargs["proxy"] = GENAI_HTTP_PROXY

    http_client = httpx.Client(**http_client_kwargs)
    http_options = types.HttpOptions(apiVersion=GENAI_API_VERSION, httpxClient=http_client)
    return genai.Client(api_key=llm_get_api_key(), http_options=http_options)


def llm_build_prompt(sentence: str) -> str:
    return (
        "你是日语语法分析助手。\n"
        "请根据输入句子，输出最核心的语法模板和语法解释。\n"
        "只输出严格 JSON，不要 markdown，不要额外文本。\n"
        "\n"
        "输出格式必须是：\n"
        "{\n"
        '  "grammar_pattern": "...",\n'
        '  "grammar_explanation": "..."\n'
        "}\n"
        "\n"
        "要求：\n"
        "1. grammar_pattern 用语法模板形式。\n"
        "2. grammar_explanation 用中文简洁解释。\n"
        "3. 若句子语法不明显，也必须返回两个字段。\n"
        "\n"
        f"句子：{sentence}"
    )


def llm_strip_code_fence(text: str) -> str:
    text = (text or "").strip()
    if not text.startswith("```"):
        return text

    lines = text.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    if lines and lines[0].strip().lower() == "json":
        lines = lines[1:]
    return "\n".join(lines).strip()


def llm_extract_json_block(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return text
    return text[start : end + 1]


def llm_parse_json_response(text: str) -> dict:
    cleaned = llm_strip_code_fence(text)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        data = json.loads(llm_extract_json_block(cleaned))

    if not isinstance(data, dict):
        raise ValueError("Model response is not a JSON object")

    return {
        "grammar_pattern": str(data.get("grammar_pattern", "")).strip(),
        "grammar_explanation": str(data.get("grammar_explanation", "")).strip(),
    }


def llm_call(sentence: str, model: str | None = None) -> dict:
    client = llm_get_client()
    prompt = llm_build_prompt(sentence)
    config_kwargs = {"temperature": 0}
    if GENAI_API_VERSION.lower() != "v1":
        config_kwargs["responseMimeType"] = "application/json"

    response = client.models.generate_content(
        model=model or GENAI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(**config_kwargs),
    )
    return llm_parse_json_response(response.text or "")


def normalize_text(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"[₁₂₃]", "", text)
    text = re.sub(r"[()（）\[\]【】{}〈〉《》]", "", text)
    text = re.sub(r"[〜~～]", "", text)
    text = re.sub(r"\s+", "", text)
    return text


def score_text_pair(left_text: str, right_text: str) -> float:
    left = normalize_text(left_text)
    right = normalize_text(right_text)
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right).ratio()


# 《大家的日语》原书单词表带音调核标注（アクセント核），如「飛ぶ10」「pamphlet14」
# 「体育館43」「目が覚める1-2」，显示时去除，保留干净词形。
# 数字块前不能是数字（保护多位数字词「10」）或「の」（保护分数词「4分の1」）。
WORD_TONE_RE = re.compile(r"(?<![0-9の])(?<=\S)[0-9]+(?:-[0-9]+)*$")


def clean_word_display(kanji: str | None, chinese: str | None) -> tuple[str, str]:
    kanji = (kanji or "").strip()
    chinese = (chinese or "").strip()

    # kanji 整条为纯数字且释义不含数字 → 音调标注（如 すると→'10'），
    # 而非数字词本身（きゅう→'9'、とお→'10、10个'）
    if re.fullmatch(r"[0-9]+", kanji) and not re.search(r"[0-9]", chinese):
        kanji = "/"
    else:
        kanji = WORD_TONE_RE.sub("", kanji)

    # 去掉词形（kanji）首尾的波浪标记：原书用「～弁」「～てもらう」「国際～」等
    # 表示接头/接尾词占位；中文释义里的 ～/~ 是语法占位符（如「～和～」「~左右」），保留。
    # U+FF5E 全角波浪、U+301C 波形 dash、U+007E 半角波浪均覆盖。
    kanji = kanji.strip("\uff5e\u301c\u007e")
    if not kanji:
        kanji = "/"
    return kanji, chinese


def clean_word_tokens(tokens: list[dict]) -> list[dict]:
    for token in tokens:
        token["kanji"], token["chinese"] = clean_word_display(
            token.get("kanji"), token.get("chinese")
        )
    return tokens


def attach_grammar_word(conn, tokens: list[dict]) -> list[dict]:
    """按 grammar_id 附加 grammar_word 词条信息（word + explain），供前端分词弹窗展示。

    词条匹配：优先与 token surface 精确相等；其次单/双字符前缀（如 お国→お）；
    都没有则取该语法第一个词条。
    """
    gids = {t["grammar_id"] for t in tokens if t.get("grammar_id") is not None}
    if not gids:
        return tokens
    placeholders = ",".join(["?"] * len(gids))
    rows = conn.execute(
        f"SELECT grammar_id, word, explain, english FROM grammar_word WHERE grammar_id IN ({placeholders})",
        tuple(gids),
    ).fetchall()
    by_gid: dict[int, list[tuple[str, str, str]]] = {}
    for gid, word, explain, english in rows:
        by_gid.setdefault(gid, []).append((word, explain or "", english or ""))
    for token in tokens:
        gid = token.get("grammar_id")
        if gid is None:
            continue
        cands = by_gid.get(gid) or []
        if not cands:
            continue
        surface = (token.get("surface") or "").strip()
        hit = None
        for w, ex, en in cands:
            if w == surface:
                hit = (w, ex, en)
                break
        if hit is None:
            for w, ex, en in cands:
                if len(w) <= 2 and surface.startswith(w):
                    hit = (w, ex, en)
                    break
        if hit is None:
            hit = cands[0]
        token["grammar_word"] = hit[0]
        token["grammar_explain"] = hit[1]
        token["grammar_explain_en"] = hit[2]
    return tokens


def load_grammar_index(chapters=range(1, 51)) -> list[dict]:
    conn = get_db()
    try:
        grammar_table = pick_table(conn, "grammar")
        if not table_exists(conn, grammar_table):
            return []

        if not column_exists(conn, grammar_table, "template") or not column_exists(conn, grammar_table, "explanation"):
            return []

        has_chapter = column_exists(conn, grammar_table, "chapter")
        chapter_values = list(chapters) if chapters is not None else []

        if has_chapter and chapter_values:
            placeholders = ",".join(["?"] * len(chapter_values))
            cur = conn.execute(
                f"""
                SELECT id, chapter, template, explanation
                FROM {grammar_table}
                WHERE chapter IN ({placeholders})
                ORDER BY chapter, id
                """,
                tuple(chapter_values),
            )
        elif has_chapter:
            cur = conn.execute(
                f"""
                SELECT id, chapter, template, explanation
                FROM {grammar_table}
                ORDER BY chapter, id
                """
            )
        else:
            cur = conn.execute(
                f"""
                SELECT id, NULL AS chapter, template, explanation
                FROM {grammar_table}
                ORDER BY id
                """
            )

        rows = []
        for row in cur.fetchall():
            grammar_id = row["id"]
            chapter = row["chapter"] if row["chapter"] is not None else 0
            template = str(row["template"] or "").strip()
            explanation = str(row["explanation"] or "").strip()

            if not template and not explanation:
                continue

            rows.append(
                {
                    "unique_id": f"{chapter}:{grammar_id}",
                    "chapter": chapter,
                    "grammar_id": grammar_id,
                    "template": template,
                    "explanation": explanation,
                }
            )
        return rows
    finally:
        conn.close()


def retrieve_top_grammar(grammar_pattern: str, grammar_explanation: str, top_k: int = 3) -> list[dict]:
    template_weight = 0.6
    explanation_weight = 0.4
    template_min = 0.2
    explanation_min = 0.1

    index = load_grammar_index()
    results = []
    for item in index:
        t_score = score_text_pair(grammar_pattern, item["template"])
        e_score = score_text_pair(grammar_explanation, item["explanation"])

        if t_score < template_min and e_score < explanation_min:
            continue

        final_score = t_score * template_weight + e_score * explanation_weight
        results.append(
            {
                "unique_id": item["unique_id"],
                "chapter": item["chapter"],
                "grammar_id": item["grammar_id"],
                "template": item["template"],
                "explanation": item["explanation"],
                "template_score": t_score,
                "explanation_score": e_score,
                "final_score": final_score,
            }
        )

    results.sort(key=lambda x: x["final_score"], reverse=True)
    return results[:top_k]


def grammar_search_cache_key(sentence: str) -> str:
    return re.sub(r"\s+", " ", (sentence or "").strip())


def grammar_search_cache_get(sentence: str) -> dict | None:
    key = grammar_search_cache_key(sentence)
    now = time.time()
    with GRAMMAR_SEARCH_CACHE_LOCK:
        entry = GRAMMAR_SEARCH_CACHE.get(key)
        if not entry:
            return None
        if entry["expires_at"] <= now:
            GRAMMAR_SEARCH_CACHE.pop(key, None)
            return None

        # Keep recently used entries newer in insertion order.
        GRAMMAR_SEARCH_CACHE.pop(key, None)
        GRAMMAR_SEARCH_CACHE[key] = entry
        return entry["value"]


def grammar_search_cache_set(sentence: str, value: dict) -> None:
    key = grammar_search_cache_key(sentence)
    now = time.time()
    expires_at = now + max(1, GRAMMAR_SEARCH_CACHE_TTL_SECONDS)

    with GRAMMAR_SEARCH_CACHE_LOCK:
        # Drop expired entries first.
        expired_keys = [
            cache_key for cache_key, cache_entry in GRAMMAR_SEARCH_CACHE.items() if cache_entry["expires_at"] <= now
        ]
        for expired_key in expired_keys:
            GRAMMAR_SEARCH_CACHE.pop(expired_key, None)

        GRAMMAR_SEARCH_CACHE.pop(key, None)
        GRAMMAR_SEARCH_CACHE[key] = {
            "expires_at": expires_at,
            "value": value,
        }

        while len(GRAMMAR_SEARCH_CACHE) > max(1, GRAMMAR_SEARCH_CACHE_MAX_SIZE):
            oldest_key = next(iter(GRAMMAR_SEARCH_CACHE), None)
            if oldest_key is None:
                break
            GRAMMAR_SEARCH_CACHE.pop(oldest_key, None)


@app.route("/api/words", methods=["GET"])
def get_words():
    """Get all words, optionally filtered by chapter and/or keyword search"""
    conn = get_db()
    chapter = request.args.get("chapter", type=int)
    search = request.args.get("search", "").strip()
    word_table = pick_table(conn, "words", "word")
    has_chapter = column_exists(conn, word_table, "chapter")
    tts_expr = tts_audio_id_expr(conn, "word", f"{word_table}.id")

    where = []
    params = []
    if chapter and has_chapter:
        where.append("chapter = ?")
        params.append(chapter)
    if search:
        like = f"%{search}%"
        where.append("(kana LIKE ? OR kanji LIKE ? OR chinese LIKE ? OR english LIKE ?)")
        params.extend([like, like, like, like])
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    select_cols = "id, kana, kanji, chinese, english, chapter" if has_chapter else "id, kana, kanji, chinese, english"
    cur = conn.execute(
        f"SELECT {select_cols}, {tts_expr} AS tts_audio_id FROM {word_table}{where_sql} ORDER BY id",
        params,
    )
    words = [dict(row) for row in cur.fetchall()]
    for word in words:
        word["kanji"], word["chinese"] = clean_word_display(word.get("kanji"), word.get("chinese"))
    conn.close()
    return jsonify(words)


@app.route("/api/word/<int:word_id>/sentences", methods=["GET"])
def get_word_sentences(word_id):
    """Get sentences containing a specific word"""
    conn = get_db()
    jp_col, seg_col, group_col = sentence_cols(conn)
    group_id_expr, group_type_expr, group_title_expr, speaker_expr, content_expr = sentence_meta_select(conn, "s")
    sentence_tts_expr = tts_audio_id_expr(conn, "sentence", "s.id")
    word_table = pick_table(conn, "words", "word")
    
    # Get sentences where this word appears in tokens
    cur = conn.execute(
        f"""
         SELECT DISTINCT s.id, s.chapter, s.{group_col} AS grid,
             {group_id_expr}, {group_type_expr}, {group_title_expr}, {speaker_expr}, {content_expr}, {sentence_tts_expr} AS tts_audio_id,
             s.{jp_col} AS japanese, s.{seg_col} AS japanese_segmented, s.chinese, s.english
        FROM sentence s
        JOIN sentence_word_grammar st ON s.id = st.sentence_id
        WHERE st.word_id = ?
        ORDER BY s.id
        """,
        (word_id,),
    )
    sentences = [dict(row) for row in cur.fetchall()]
    
    # For each sentence, get all tokens with word details
    for sentence in sentences:
        cur = conn.execute(token_select_sql(conn, word_table), (sentence["id"],))
        mapped_tokens = [dict(row) for row in cur.fetchall()]
        sentence["tokens"] = attach_grammar_word(
            conn,
            clean_word_tokens(
                build_sentence_tokens(
                    sentence.get("japanese_segmented"),
                    sentence.get("japanese"),
                    mapped_tokens,
                )
            ),
        )
    
    conn.close()
    return jsonify(sentences)


@app.route("/api/sentences", methods=["GET"])
def get_sentences():
    """Get all sentences with their tokens"""
    chapter = request.args.get("chapter", type=int)
    
    conn = get_db()
    jp_col, seg_col, group_col = sentence_cols(conn)
    group_id_expr, group_type_expr, group_title_expr, speaker_expr, content_expr = sentence_meta_select(conn, "sentence")
    sentence_tts_expr = tts_audio_id_expr(conn, "sentence", "sentence.id")
    word_table = pick_table(conn, "words", "word")
    
    if chapter:
        cur = conn.execute(
            f"SELECT id, chapter, {group_col} AS grid, {group_id_expr}, {group_type_expr}, {group_title_expr}, {speaker_expr}, {content_expr}, {sentence_tts_expr} AS tts_audio_id, {jp_col} AS japanese, {seg_col} AS japanese_segmented, chinese, english FROM sentence WHERE chapter = ? ORDER BY id",
            (chapter,),
        )
    else:
        cur = conn.execute(
            f"SELECT id, chapter, {group_col} AS grid, {group_id_expr}, {group_type_expr}, {group_title_expr}, {speaker_expr}, {content_expr}, {sentence_tts_expr} AS tts_audio_id, {jp_col} AS japanese, {seg_col} AS japanese_segmented, chinese, english FROM sentence ORDER BY id"
        )
    
    sentences = [dict(row) for row in cur.fetchall()]
    
    has_sentence_grammar = table_exists(conn, "sentence_grammar")

    # Get tokens and grammar matches for each sentence
    for sentence in sentences:
        cur = conn.execute(token_select_sql(conn, word_table), (sentence["id"],))
        mapped_tokens = [dict(row) for row in cur.fetchall()]
        sentence["tokens"] = attach_grammar_word(
            conn,
            clean_word_tokens(
                build_sentence_tokens(
                    sentence.get("japanese_segmented"),
                    sentence.get("japanese"),
                    mapped_tokens,
                )
            ),
        )

        if has_sentence_grammar:
            cur = conn.execute(
                """
                SELECT sg.grammar_id, sg.start_char, sg.end_char, sg.start_token_index, sg.end_token_index,
                       sg.matched_text, sg.source, sg.confidence, sg.reason,
                       g.template AS grammar_template
                FROM sentence_grammar sg
                LEFT JOIN grammar g ON g.id = sg.grammar_id
                WHERE sg.sentence_id = ?
                ORDER BY sg.start_char, sg.end_char
                """,
                (sentence["id"],),
            )
            sentence["grammar_matches"] = [dict(row) for row in cur.fetchall()]
        else:
            sentence["grammar_matches"] = []
    
    conn.close()
    return jsonify(sentences)


@app.route("/api/grammar", methods=["GET"])
def get_grammar():
    """Get all grammar points with their example sentences"""
    chapter = request.args.get("chapter", type=int)
    
    conn = get_db()
    jp_col, seg_col, group_col = sentence_cols(conn)
    sentence_tts_expr = tts_audio_id_expr(conn, "sentence", "s.id")
    word_table = pick_table(conn, "words", "word")
    
    if chapter:
        cur = conn.execute(
            "SELECT id, chapter, template, explanation, template_en, explanation_en FROM grammar WHERE chapter = ? ORDER BY id",
            (chapter,),
        )
    else:
        cur = conn.execute(
            "SELECT id, chapter, template, explanation, template_en, explanation_en FROM grammar ORDER BY id"
        )
    
    grammar_points = [dict(row) for row in cur.fetchall()]
    
    # Get example sentences for each grammar point
    for point in grammar_points:
        group_id_expr, group_type_expr, group_title_expr, speaker_expr, content_expr = sentence_meta_select(conn, "s")
        if table_exists(conn, "grammar_examples"):
            cur = conn.execute(
                f"""
                SELECT s.id, s.chapter, s.{group_col} AS grid,
                      {group_id_expr}, {group_type_expr}, {group_title_expr}, {speaker_expr}, {content_expr}, {sentence_tts_expr} AS tts_audio_id,
                       s.{jp_col} AS japanese, s.{seg_col} AS japanese_segmented, s.chinese, s.english
                FROM sentence s
                JOIN grammar_examples ge ON s.id = ge.sentence_id
                WHERE ge.grammar_id = ?
                ORDER BY s.id
                """,
                (point["id"],),
            )
        else:
            cur = conn.execute(
                f"""
                  SELECT s.id, s.chapter, s.{group_col} AS grid,
                      {group_id_expr}, {group_type_expr}, {group_title_expr}, {speaker_expr}, {content_expr}, {sentence_tts_expr} AS tts_audio_id,
                       s.{jp_col} AS japanese, s.{seg_col} AS japanese_segmented, s.chinese, s.english
                FROM sentence s
                JOIN grammar_group_sentence ggs ON s.group_id = ggs.group_id
                WHERE ggs.grammar_id = ?
                ORDER BY s.id
                """,
                (point["id"],),
            )
        
        examples = [dict(row) for row in cur.fetchall()]
        
        # Get tokens for each example sentence
        for example in examples:
            cur = conn.execute(token_select_sql(conn, word_table), (example["id"],))
            mapped_tokens = [dict(row) for row in cur.fetchall()]
            example["tokens"] = attach_grammar_word(
                conn,
                clean_word_tokens(
                    build_sentence_tokens(
                        example.get("japanese_segmented"),
                        example.get("japanese"),
                        mapped_tokens,
                    )
                ),
            )
        
        point["examples"] = examples
    
    conn.close()
    return jsonify(grammar_points)


@app.route("/api/tts/audio", methods=["GET"])
def get_tts_audio():
    """Stream TTS audio by tts_audio_id or by (entity_type, entity_id)."""
    conn = get_db()
    try:
        if not table_exists(conn, "tts_audio"):
            abort(404, description="tts_audio table not found")

        tts_audio_id = request.args.get("tts_audio_id", type=int)
        entity_type = request.args.get("entity_type", default="", type=str).strip().lower()
        entity_id = request.args.get("entity_id", type=int)

        if tts_audio_id:
            row = conn.execute(
                """
                SELECT id, file_path, audio_encoding, status, entity_type, entity_id
                FROM tts_audio
                WHERE id = ?
                LIMIT 1
                """,
                (tts_audio_id,),
            ).fetchone()
        elif entity_type and entity_id is not None:
            row = conn.execute(
                """
                SELECT id, file_path, audio_encoding, status, entity_type, entity_id
                FROM tts_audio
                WHERE entity_type = ? AND entity_id = ?
                ORDER BY updated_at DESC, id DESC
                LIMIT 1
                """,
                (entity_type, entity_id),
            ).fetchone()
        else:
            abort(400, description="Provide tts_audio_id or (entity_type and entity_id)")

        if not row:
            abort(404, description="TTS audio not found")

        if row["status"] and row["status"] != "done":
            abort(404, description="TTS audio is not ready")

        file_path = resolve_tts_file_path(
            row["file_path"],
            row["entity_type"],
            row["entity_id"],
        )
        if not file_path:
            abort(404, description="Audio file not found")

        audio_encoding = (row["audio_encoding"] or "MP3").upper()
        mimetype = "audio/mpeg" if audio_encoding == "MP3" else "application/octet-stream"
        return send_file(file_path, mimetype=mimetype, conditional=True)
    finally:
        conn.close()


@app.route("/api/grammar-search", methods=["POST"])
def grammar_search():
    payload = request.get_json(silent=True) or {}
    sentence = str(payload.get("sentence", "")).strip()
    if not sentence:
        return jsonify({"error": "sentence is required"}), 400

    try:
        cached_value = grammar_search_cache_get(sentence)
        if cached_value is not None:
            return jsonify(cached_value)

        llm_result = llm_call(sentence)
        grammar_pattern = llm_result.get("grammar_pattern", "")
        grammar_explanation = llm_result.get("grammar_explanation", "")
        matches = retrieve_top_grammar(grammar_pattern, grammar_explanation, top_k=3)
        response_data = {
            "sentence": sentence,
            "llm": llm_result,
            "results": matches,
        }
        grammar_search_cache_set(sentence, response_data)
        return jsonify(response_data)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ---------- 认证（邮箱登录注册，游客可浏览公开内容） ----------
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SESSION_TTL_DAYS = 30


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_current_user() -> dict | None:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[len("Bearer "):].strip()
    if not token:
        return None
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT u.id, u.email, u.nickname, u.created_at, s.expires_at "
            "FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token = ? LIMIT 1",
            (token,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    if row["expires_at"] and row["expires_at"] <= now_str():
        return None
    return {
        "id": row["id"],
        "email": row["email"],
        "nickname": row["nickname"],
        "created_at": row["created_at"],
    }


def require_auth(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "请先登录后再使用该功能"}), 401
        g.user = user
        return f(*args, **kwargs)
    return wrapper


def create_session(conn, user_id: int) -> str:
    token = secrets.token_hex(32)
    expires = (datetime.now() + timedelta(days=SESSION_TTL_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
        (token, user_id, now_str(), expires),
    )
    return token


@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    payload = request.get_json(silent=True) or {}
    email = str(payload.get("email", "")).strip().lower()
    password = str(payload.get("password", ""))
    nickname = str(payload.get("nickname", "")).strip()

    if not EMAIL_RE.match(email):
        return jsonify({"error": "邮箱格式不正确"}), 400
    if len(password) < 6:
        return jsonify({"error": "密码至少 6 位"}), 400
    if not nickname:
        nickname = email.split("@")[0]

    conn = get_db()
    try:
        if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            return jsonify({"error": "该邮箱已注册，请直接登录"}), 409
        conn.execute(
            "INSERT INTO users (email, password_hash, nickname, created_at, updated_at) VALUES (?,?,?,?,?)",
            (email, generate_password_hash(password), nickname, now_str(), now_str()),
        )
        user_id = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()["id"]
        token = create_session(conn, user_id)
        conn.commit()
        return jsonify({
            "token": token,
            "user": {"id": user_id, "email": email, "nickname": nickname, "created_at": now_str()},
        }), 201
    finally:
        conn.close()


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    payload = request.get_json(silent=True) or {}
    email = str(payload.get("email", "")).strip().lower()
    password = str(payload.get("password", ""))

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id, email, nickname, password_hash, created_at FROM users WHERE email = ?",
            (email,),
        ).fetchone()
        if not row or not check_password_hash(row["password_hash"], password):
            return jsonify({"error": "邮箱或密码错误"}), 401
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now_str(),))
        token = create_session(conn, row["id"])
        conn.commit()
        return jsonify({
            "token": token,
            "user": {"id": row["id"], "email": row["email"], "nickname": row["nickname"], "created_at": row["created_at"]},
        })
    finally:
        conn.close()


@app.route("/api/auth/logout", methods=["POST"])
@require_auth
def auth_logout():
    auth = request.headers.get("Authorization", "")
    token = auth[len("Bearer "):].strip()
    conn = get_db()
    try:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/auth/me", methods=["GET"])
@require_auth
def auth_me():
    return jsonify({"user": g.user})


@app.route("/api/auth/me", methods=["PUT"])
@require_auth
def auth_update_me():
    payload = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        if "nickname" in payload:
            nickname = str(payload.get("nickname", "")).strip()
            if not nickname or len(nickname) > 30:
                return jsonify({"error": "昵称长度需在 1-30 个字符内"}), 400
            conn.execute(
                "UPDATE users SET nickname = ?, updated_at = ? WHERE id = ?",
                (nickname, now_str(), g.user["id"]),
            )
            g.user["nickname"] = nickname
        if payload.get("new_password"):
            old_password = str(payload.get("old_password", ""))
            new_password = str(payload.get("new_password", ""))
            if len(new_password) < 6:
                return jsonify({"error": "新密码至少 6 位"}), 400
            row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (g.user["id"],)).fetchone()
            if not row or not check_password_hash(row["password_hash"], old_password):
                return jsonify({"error": "原密码错误"}), 400
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (generate_password_hash(new_password), now_str(), g.user["id"]),
            )
        conn.commit()
        return jsonify({"user": g.user})
    finally:
        conn.close()


# ---------- 测试与复习（掌握度闭环） ----------

MASTERY_INIT = 50.0
MASTERY_GAIN = 10.0
MASTERY_GAIN_STREAK = 15.0
MASTERY_PENALTY = 25.0
MASTERY_LOW = 60.0


def review_days_for_mastery(mastery: float) -> int:
    if mastery < 60:
        return 1
    if mastery < 80:
        return 3
    return 7


@app.route("/api/test/submit", methods=["POST"])
@require_auth
def test_submit():
    payload = request.get_json(silent=True) or {}
    element_type = str(payload.get("element_type", "")).strip().lower()
    element_id = payload.get("element_id")
    correct_raw = payload.get("correct")
    duration_ms = payload.get("duration_ms", 0)
    chapter = payload.get("chapter")

    if element_type not in ("word", "grammar"):
        return jsonify({"error": "element_type 只能是 word 或 grammar"}), 400
    if not isinstance(element_id, int) or element_id <= 0:
        return jsonify({"error": "element_id 无效"}), 400
    if correct_raw not in (True, False, 0, 1):
        return jsonify({"error": "correct 必须是布尔值"}), 400
    correct_flag = 1 if correct_raw in (True, 1) else 0

    conn = get_db()
    try:
        table = "word" if element_type == "word" else "grammar"
        if not table_exists(conn, table):
            return jsonify({"error": f"数据表 {table} 不存在"}), 500
        if not conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (element_id,)).fetchone():
            return jsonify({"error": "元素不存在"}), 404

        now = now_str()

        mrow = conn.execute(
            "SELECT * FROM user_element_mastery WHERE user_id=? AND element_type=? AND element_id=?",
            (g.user["id"], element_type, element_id),
        ).fetchone()

        if mrow:
            mastery = float(mrow["mastery"])
            streak = int(mrow["streak"])
            correct_count = int(mrow["correct_count"])
            wrong_count = int(mrow["wrong_count"])
            total = int(mrow["total_attempts"])
        else:
            mastery, streak, correct_count, wrong_count, total = MASTERY_INIT, 0, 0, 0, 0

        if correct_flag:
            new_streak = streak + 1
            gain = MASTERY_GAIN_STREAK if new_streak >= 3 else MASTERY_GAIN
            new_mastery = min(100.0, mastery + gain)
            correct_count += 1
        else:
            new_streak = 0
            new_mastery = max(0.0, mastery - MASTERY_PENALTY)
            wrong_count += 1
        total += 1

        if correct_flag:
            # 间隔递增复习：连续答对 streak 次 → 下次间隔 2^streak 天，封顶 30 天
            # （越熟练，间隔越长；达到长期记忆后不再频繁打扰）
            gap_days = min(2 ** new_streak, 30)
            next_review = (datetime.now() + timedelta(days=gap_days)).strftime("%Y-%m-%d %H:%M:%S")
        else:
            # 忘记 → 次日立即再出现一次，streak 已清零，间隔从 2 天重新开始
            next_review = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")

        if mrow:
            conn.execute(
                "UPDATE user_element_mastery SET mastery=?, correct_count=?, wrong_count=?, total_attempts=?, streak=?, last_reviewed_at=?, next_review_at=? WHERE id=?",
                (new_mastery, correct_count, wrong_count, total, new_streak, now, next_review, mrow["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO user_element_mastery (user_id, element_type, element_id, mastery, correct_count, wrong_count, total_attempts, streak, last_reviewed_at, next_review_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (g.user["id"], element_type, element_id, new_mastery, correct_count, wrong_count, total, new_streak, now, next_review),
            )

        # 单一数据源：作答只写 mastery 表。
        # “要不要复习”看 next_review_at 是否到期，“先复习谁”看 mastery 大小。
        conn.commit()
        return jsonify({
            "mastery": round(new_mastery, 1),
            "correct_count": correct_count,
            "wrong_count": wrong_count,
            "total_attempts": total,
            "streak": new_streak,
            "next_review_at": next_review,
        })
    finally:
        conn.close()


@app.route("/api/review/recommendations", methods=["GET"])
@require_auth
def review_recommendations():
    limit = request.args.get("limit", type=int) or 30
    conn = get_db()
    try:
        now = now_str()
        items = []

        # 测试页的"复习推荐"：没掌握（mastery<60）或已到期的元素都算候选，
        # 排序与单词本一致：熟练度低的优先，其次到期早的优先。
        rows = conn.execute(
            "SELECT element_type, element_id, mastery FROM user_element_mastery "
            "WHERE user_id=? AND (mastery<? OR next_review_at<=?) "
            "ORDER BY mastery ASC, next_review_at ASC",
            (g.user["id"], MASTERY_LOW, now),
        ).fetchall()
        for r in rows:
            items.append({
                "element_type": r["element_type"],
                "element_id": r["element_id"],
                "source": "due",
                "reason": "掌握度较低，优先复习" if float(r["mastery"]) < MASTERY_LOW else "到期复习",
                "mastery": round(float(r["mastery"]), 1),
            })

        return jsonify(items[:limit])
    finally:
        conn.close()


def pick_word_example(conn, word_id: int) -> dict | None:
    """Return one random example sentence containing the given word."""
    jp_col, _, _ = sentence_cols(conn)
    row = conn.execute(
        f"SELECT s.id, s.{jp_col} AS japanese, s.chinese, s.english "
        "FROM sentence_word_grammar st JOIN sentence s ON s.id = st.sentence_id "
        "WHERE st.word_id = ? AND s.english IS NOT NULL AND s.english != '' "
        "ORDER BY RANDOM() LIMIT 1",
        (word_id,),
    ).fetchone()
    if not row:
        return None
    return {
        "japanese": row["japanese"],
        "chinese": row["chinese"],
        "english": row["english"],
    }


@app.route("/api/wordbook", methods=["GET"])
@require_auth
def get_wordbook():
    """List the current user's saved words, grouped client-side by chapter.
    Pass ?examples=1 to attach one random example sentence per word."""
    user_id = g.user["id"]
    with_examples = request.args.get("examples", type=int) == 1
    conn = get_db()
    try:
        word_table = pick_table(conn, "words", "word")
        tts_expr = tts_audio_id_expr(conn, "word", "w.id")
        rows = conn.execute(
            f"SELECT w.id, w.kana, w.kanji, w.chinese, w.english, w.chapter, {tts_expr} AS tts_audio_id "
            f"FROM {word_table} w JOIN user_wordbook uw ON uw.word_id = w.id "
            "WHERE uw.user_id = ? ORDER BY w.chapter, w.id",
            (user_id,),
        ).fetchall()
        words = []
        for row in rows:
            item = dict(row)
            item["kanji"], item["chinese"] = clean_word_display(item.get("kanji"), item.get("chinese"))
            if with_examples:
                item["example"] = pick_word_example(conn, item["id"])
            words.append(item)
        return jsonify(words)
    finally:
        conn.close()


@app.route("/api/wordbook/review", methods=["GET"])
@require_auth
def get_wordbook_review():
    """每日推送取词：只推到期的词，按"熟练度低优先 → 到期早优先"排序。

    数据源只有 user_element_mastery：
      到期   = next_review_at 的日期 <= 今天（按日期比较，今天任何时刻都算到期）
      排序   = mastery ASC（越小越优先）, next_review_at ASC（越早越优先）
      数量   = limit 参数优先，否则取用户设置 users.daily_word_limit
    新加入单词本的词以 mastery=0、next_review_at=今天 入表，当天即可被推送。
    """
    limit_arg = request.args.get("limit", type=int)
    user_id = g.user["id"]
    conn = get_db()
    try:
        word_table = pick_table(conn, "words", "word")
        tts_expr = tts_audio_id_expr(conn, "word", "w.id")

        # 每日数量：请求参数优先，否则读用户设置
        urow = conn.execute("SELECT daily_word_limit FROM users WHERE id = ?", (user_id,)).fetchone()
        default_limit = int(urow["daily_word_limit"]) if urow and urow["daily_word_limit"] else 30
        limit = max(1, min(limit_arg or default_limit, 100))

        # 用户词本全部单词
        rows = conn.execute(
            f"SELECT w.id, w.kana, w.kanji, w.chinese, w.english, w.chapter, {tts_expr} AS tts_audio_id "
            f"FROM {word_table} w JOIN user_wordbook uw ON uw.word_id = w.id "
            "WHERE uw.user_id = ? ORDER BY w.chapter, w.id",
            (user_id,),
        ).fetchall()
        if not rows:
            return jsonify([])

        book = [dict(r) for r in rows]
        for item in book:
            item["kanji"], item["chinese"] = clean_word_display(item.get("kanji"), item.get("chinese"))

        # 取词规则（单一数据源 = user_element_mastery）：
        #   只取已到期的（next_review_at 的日期 <= 今天）
        #   排序：熟练度低的最优先，其次是到期时间更早的
        #   截断：每日数量 limit
        picked_rows = conn.execute(
            f"SELECT w.id, m.mastery FROM {word_table} w "
            "JOIN user_wordbook uw ON uw.word_id = w.id AND uw.user_id = ? "
            "LEFT JOIN user_element_mastery m ON m.user_id = uw.user_id "
            "  AND m.element_type = 'word' AND m.element_id = w.id "
            "WHERE m.id IS NULL "
            "  OR date(m.next_review_at) <= date('now','localtime') "
            "ORDER BY COALESCE(m.mastery, 0) ASC, COALESCE(m.next_review_at, '') ASC, w.id ASC "
            "LIMIT ?",
            (user_id, limit),
        ).fetchall()

        book_by_id = {b["id"]: b for b in book}
        picked = []
        for r in picked_rows:
            item = book_by_id.get(r["id"])
            if not item:
                continue
            item["reason"] = (
                "掌握度较低，优先复习" if float(r["mastery"]) < MASTERY_LOW else "到期复习"
            )
            item["example"] = pick_word_example(conn, item["id"])
            picked.append(item)
        return jsonify(picked)
    finally:
        conn.close()


@app.route("/api/wordbook/settings", methods=["GET"])
@require_auth
def get_wordbook_settings():
    """单词本复习设置：每日背单词数量 + 今日到期数量（供页面展示）。"""
    user_id = g.user["id"]
    conn = get_db()
    try:
        urow = conn.execute("SELECT daily_word_limit FROM users WHERE id = ?", (user_id,)).fetchone()
        daily = int(urow["daily_word_limit"]) if urow and urow["daily_word_limit"] else 30
        word_table = pick_table(conn, "words", "word")
        stat = conn.execute(
            f"SELECT count(*) AS total, "
            "sum(CASE WHEN m.id IS NULL OR (m.next_review_at IS NOT NULL "
            "  AND date(m.next_review_at) <= date('now','localtime')) THEN 1 ELSE 0 END) AS due "
            f"FROM {word_table} w JOIN user_wordbook uw ON uw.word_id = w.id AND uw.user_id = ? "
            "LEFT JOIN user_element_mastery m ON m.user_id = uw.user_id "
            "  AND m.element_type = 'word' AND m.element_id = w.id",
            (user_id,),
        ).fetchone()
        return jsonify({
            "daily_word_limit": daily,
            "due_count": int(stat["due"] or 0),
            "total_count": int(stat["total"] or 0),
        })
    finally:
        conn.close()


@app.route("/api/wordbook/settings", methods=["PUT"])
@require_auth
def update_wordbook_settings():
    """修改每日背单词数量（1-100），该值同时是每次复习推送的词数上限。"""
    payload = request.get_json(silent=True) or {}
    try:
        value = int(payload.get("daily_word_limit"))
    except (TypeError, ValueError):
        return jsonify({"error": "daily_word_limit 需要是整数"}), 400
    if not 1 <= value <= 100:
        return jsonify({"error": "每日背单词数量需要在 1-100 之间"}), 400
    conn = get_db()
    try:
        conn.execute(
            "UPDATE users SET daily_word_limit = ?, updated_at = ? WHERE id = ?",
            (value, now_str(), g.user["id"]),
        )
        conn.commit()
        return jsonify({"ok": True, "daily_word_limit": value})
    finally:
        conn.close()


@app.route("/api/wordbook", methods=["POST"])
@require_auth
def add_wordbook():
    """Add a word to the current user's wordbook (idempotent)."""
    payload = request.get_json(silent=True) or {}
    try:
        word_id = int(payload.get("word_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "缺少有效的 word_id"}), 400
    conn = get_db()
    try:
        word_table = pick_table(conn, "words", "word")
        row = conn.execute(
            f"SELECT id, chapter FROM {word_table} WHERE id = ? LIMIT 1",
            (word_id,),
        ).fetchone()
        if not row:
            return jsonify({"error": "单词不存在"}), 404
        now = now_str()
        conn.execute(
            "INSERT OR IGNORE INTO user_wordbook (user_id, word_id, chapter, created_at) VALUES (?,?,?,?)",
            (g.user["id"], word_id, row["chapter"], now),
        )
        # 新加入的词立刻进入复习池：熟练度 0、今天到期 → 当天就能出现在每日推送里。
        # INSERT OR IGNORE 保证重复加入不会覆盖已有学习进度。
        conn.execute(
            "INSERT OR IGNORE INTO user_element_mastery "
            "(user_id, element_type, element_id, mastery, next_review_at) VALUES (?, 'word', ?, 0, ?)",
            (g.user["id"], word_id, now),
        )
        conn.commit()
        return jsonify({"ok": True, "word_id": word_id})
    finally:
        conn.close()


@app.route("/api/wordbook/<int:word_id>", methods=["DELETE"])
@require_auth
def remove_wordbook(word_id):
    """Remove a word from the current user's wordbook."""
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM user_wordbook WHERE user_id = ? AND word_id = ?",
            (g.user["id"], word_id),
        )
        conn.commit()
        return jsonify({"ok": True, "word_id": word_id})
    finally:
        conn.close()


# ---------- AI 学习助手：/api/chat（Gemini function calling） ----------
# 三条约定：
# 1. 模型只负责“挑工具 + 组织语言”，课本数据和用户数据一律由下面的工具函数查库后回填；
# 2. 工具结果必须带 chapter / grammar_id / word_id，前端据此跳详情页，也让模型有据可依；
# 3. 任何写操作只生成“待确认”提案，绝不在这里落库。
CHAT_MODEL = os.getenv("GENAI_CHAT_MODEL", "gemini-3.8-flash")
CHAT_MAX_ROUNDS = 3               # 一次提问最多几轮工具调用
CHAT_HISTORY_LIMIT = 8            # 客户端最多携带的历史轮数
CHAT_MAX_MESSAGE_CHARS = 800      # 单条用户消息长度上限
CHAT_RATE_LIMIT = 20              # 每个身份每分钟最多请求次数
CHAT_RATE_WINDOW_SECONDS = 60
CHAT_RATE_BUCKETS: dict[str, list[float]] = {}
CHAT_RATE_LOCK = threading.Lock()

CHAT_SYSTEM_PROMPT = (
    "你是「NihonGo Assistant」里的日语学习助手，服务对象是正在学《大家的日语》初级1、2册的学习者。\n"
    "\n"
    "【铁律】\n"
    "1. 语法、单词、课文、学习进度这类问题，只能依据工具返回的数据回答；工具没查到就直说"
    "「课本里没查到」，绝不编造语法点、章节号或例句。\n"
    "2. 引用课本语法时必须带上章节与编号，例如「第12章 · Grammar 3」。\n"
    "3. 你可以在课本结论之上补充讲解、对比、举例，但核心结论必须和工具结果一致，"
    "补充内容要显式标注为「补充说明」。\n"
    "4. 修改设置只能调用 set_daily_limit 生成待确认提案，禁止声称已经改好，要提示用户去点确认。\n"
    "5. 用户用中文提问就用中文答，用英文提问就用英文答；回答简洁、分点。\n"
    "6. 与日语学习或本应用无关的请求，礼貌拒绝并把话题拉回学习。\n"
    "7. 一次回答通常只调用 1 次工具，最多 2 次；拿到工具结果后必须直接作答，"
    "不要为了补充细节反复调用同一个工具。\n"
    "\n"
    "【应用功能清单】\n"
    "- 课本：初级1/2 共 50 章，每章分「单词 / 语法 / 课文」三部分。\n"
    "- 单词本：在章节里收藏单词，按掌握度与到期时间排复习队列。\n"
    "- 复习：翻卡自测，「记得 / 忘记」会更新掌握度和下次复习时间。\n"
    "- 单词本设置：可设置「每日背单词数量」，也就是每次推送的复习词数上限（1-100）。\n"
    "- 语法查询：输入日语句子，返回课本中最相关的语法点。\n"
    "- 单词检索：按假名 / 汉字 / 中文 / 英文查单词。\n"
    "- 多语言：界面支持中文 / English 切换。\n"
)

CHAT_TOOL_DECLARATIONS = [
    types.FunctionDeclaration(
        name="analyze_sentence",
        description=(
            "分析一句日语的语法，并返回《大家的日语》初级1/2 课本里最相关的语法点。"
            "用户给出日语句子、要求语法分解或判断用了什么句型时调用。"
            "调用时请同时给出你自己判断的核心句型 grammar_pattern（日文模板，如「名詞(場所)へ 行きます」）"
            "和 grammar_explanation（一句中文解释），工具会据此检索课本，省去二次解析。"
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "sentence": types.Schema(type="STRING", description="要分析的日语句子原文"),
                "grammar_pattern": types.Schema(
                    type="STRING", description="你判断的核心句型模板（日文），可为空"
                ),
                "grammar_explanation": types.Schema(
                    type="STRING", description="你判断的语法功能说明（中文一句话），可为空"
                ),
            },
            required=["sentence"],
        ),
    ),
    types.FunctionDeclaration(
        name="search_grammar",
        description=(
            "按关键词或中文描述检索课本语法点（如「て形」「表示请求」「第12章的语法」）。"
            "用户问某个语法是什么、在哪一章、怎么用，且没有给出具体句子时调用。"
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "keyword": types.Schema(type="STRING", description="语法关键词或中文描述"),
            },
            required=["keyword"],
        ),
    ),
    types.FunctionDeclaration(
        name="search_word",
        description="按假名、汉字、中文或英文检索课本单词，返回词条与所属章节。",
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "term": types.Schema(type="STRING", description="要查的单词（假名/汉字/中文均可）"),
            },
            required=["term"],
        ),
    ),
    types.FunctionDeclaration(
        name="today_summary",
        description=(
            "读取当前用户的学习数据，总结今天复习了多少词、还有多少到期、哪些词最容易忘。"
            "用户问今日学习情况、复习进度时调用；未登录时不可用。"
        ),
        parameters=types.Schema(type="OBJECT", properties={}),
    ),
    types.FunctionDeclaration(
        name="get_settings",
        description="读取当前用户的单词本设置（每日背单词数量）以及词本总数、今日到期数。",
        parameters=types.Schema(type="OBJECT", properties={}),
    ),
    types.FunctionDeclaration(
        name="set_daily_limit",
        description=(
            "当用户要求修改「每日背单词数量」时调用。只生成待确认提案，不会真的写入；"
            "必须提示用户在界面上点击确认后才会生效。"
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "limit": types.Schema(type="INTEGER", description="新的每日背单词数量，取值 1-100"),
            },
            required=["limit"],
        ),
    ),
]


def chat_rate_allow(identity: str) -> bool:
    """简单的滑动窗口限流，防止一次会话把接口打爆。"""
    now = time.time()
    with CHAT_RATE_LOCK:
        bucket = [t for t in CHAT_RATE_BUCKETS.get(identity, []) if t > now - CHAT_RATE_WINDOW_SECONDS]
        if len(bucket) >= CHAT_RATE_LIMIT:
            CHAT_RATE_BUCKETS[identity] = bucket
            return False
        bucket.append(now)
        CHAT_RATE_BUCKETS[identity] = bucket
        # 顺手清理过期身份，避免字典无限增长
        if len(CHAT_RATE_BUCKETS) > 2000:
            cutoff = now - CHAT_RATE_WINDOW_SECONDS
            for key in [k for k, v in CHAT_RATE_BUCKETS.items() if not v or v[-1] <= cutoff]:
                CHAT_RATE_BUCKETS.pop(key, None)
        return True


def chat_tool_analyze_sentence(
    user: dict | None,
    sentence: str,
    grammar_pattern: str = "",
    grammar_explanation: str = "",
) -> dict:
    """优先命中课本原句（零 LLM、最可靠）；否则用主模型给出的句型线索检索课本语法。

    只有主模型没给线索时，才退回“自己调一次 LLM 解析”的老链路。
    """
    sentence = (sentence or "").strip()
    if not sentence:
        return {"error": "句子为空"}
    if len(sentence) > 300:
        return {"error": "句子太长，请控制在 300 字以内"}

    conn = get_db()
    try:
        jp_col, _seg_col, _group_col = sentence_cols(conn)
        row = conn.execute(
            f"SELECT id, chapter, {jp_col} AS japanese FROM sentence WHERE {jp_col} = ? LIMIT 1",
            (sentence,),
        ).fetchone()
        if row:
            grammar_rows = conn.execute(
                "SELECT DISTINCT g.id, g.chapter, g.template, g.explanation "
                "FROM sentence_word_grammar st JOIN grammar g ON g.id = st.grammar_id "
                "WHERE st.sentence_id = ? ORDER BY g.chapter, g.id LIMIT 5",
                (row["id"],),
            ).fetchall()
            matches = [
                {
                    "chapter": r["chapter"],
                    "grammar_id": r["id"],
                    "template": r["template"],
                    "explanation": r["explanation"],
                    "final_score": 1.0,
                }
                for r in grammar_rows
            ]
            return {
                "source": "textbook_sentence",
                "sentence": sentence,
                "sentence_id": row["id"],
                "chapter": row["chapter"],
                "analysis": {"grammar_pattern": "", "grammar_explanation": ""},
                "matches": matches,
                "note": "这句是课本原句，matches 来自该句的分词语法标注",
            }
    finally:
        conn.close()

    pattern = (grammar_pattern or "").strip()
    explanation = (grammar_explanation or "").strip()
    if pattern or explanation:
        # 主模型已经给出句型判断，这里只做课本检索（毫秒级）
        results = retrieve_top_grammar(pattern, explanation, top_k=3)
        return {
            "source": "model_analysis",
            "sentence": sentence,
            "analysis": {"grammar_pattern": pattern, "grammar_explanation": explanation},
            "matches": results,
            "note": "句型由主模型判断，matches 是课本中template/explanation 最接近的语法点",
        }

    cached = grammar_search_cache_get(sentence)
    if cached:
        payload = cached
    else:
        llm_result = llm_call(sentence, model=CHAT_MODEL)
        payload = {
            "sentence": sentence,
            "llm": llm_result,
            "results": retrieve_top_grammar(
                llm_result.get("grammar_pattern", ""),
                llm_result.get("grammar_explanation", ""),
                top_k=3,
            ),
        }
        grammar_search_cache_set(sentence, payload)

    return {
        "source": "llm_analysis",
        "sentence": sentence,
        "analysis": payload.get("llm") or {},
        "matches": payload.get("results") or [],
        "note": "句子不在课本原文里，analysis 是模型解析，matches 是课本中语义最接近的语法点",
    }


def chat_tool_search_grammar(user: dict | None, keyword: str) -> dict:
    keyword = (keyword or "").strip()
    if not keyword:
        return {"error": "关键词为空"}
    like = f"%{keyword}%"
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT id, chapter, template, explanation, template_en, explanation_en FROM grammar "
            "WHERE template LIKE ? OR explanation LIKE ? OR template_en LIKE ? OR explanation_en LIKE ? "
            "ORDER BY chapter, id LIMIT 6",
            (like, like, like, like),
        ).fetchall()
        seen = {r["id"]: dict(r) for r in rows}
        if len(seen) < 3:
            # 关键词可能是分词表里的语法词（如「て形」），再用 grammar_word 补一轮
            extra = conn.execute(
                "SELECT DISTINCT g.id, g.chapter, g.template, g.explanation, g.template_en, g.explanation_en "
                "FROM grammar_word gw JOIN grammar g ON g.id = gw.grammar_id "
                "WHERE gw.word LIKE ? ORDER BY g.chapter, g.id LIMIT 6",
                (like,),
            ).fetchall()
            for r in extra:
                seen.setdefault(r["id"], dict(r))
    finally:
        conn.close()

    items = [
        {
            "chapter": r["chapter"],
            "grammar_id": r["id"],
            "template": r["template"],
            "explanation": r["explanation"],
            "template_en": r.get("template_en"),
            "explanation_en": r.get("explanation_en"),
            "final_score": None,
        }
        for r in list(seen.values())[:6]
    ]
    return {"keyword": keyword, "count": len(items), "items": items}


def chat_tool_search_word(user: dict | None, term: str) -> dict:
    term = (term or "").strip()
    if not term:
        return {"error": "关键词为空"}
    like = f"%{term}%"
    conn = get_db()
    try:
        word_table = pick_table(conn, "words", "word")
        rows = conn.execute(
            f"SELECT id, kana, kanji, chinese, english, chapter FROM {word_table} "
            "WHERE kana LIKE ? OR kanji LIKE ? OR chinese LIKE ? OR english LIKE ? "
            "ORDER BY chapter, id LIMIT 6",
            (like, like, like, like),
        ).fetchall()
    finally:
        conn.close()

    items = []
    for r in rows:
        kanji, chinese = clean_word_display(r["kanji"], r["chinese"])
        items.append(
            {
                "word_id": r["id"],
                "kana": r["kana"],
                "kanji": kanji,
                "chinese": chinese,
                "english": r["english"],
                "chapter": r["chapter"],
            }
        )
    return {"term": term, "count": len(items), "items": items}


def chat_tool_today_summary(user: dict | None) -> dict:
    if not user:
        return {"error": "需要登录后才能读取学习进度"}
    uid = user["id"]
    conn = get_db()
    try:
        word_table = pick_table(conn, "words", "word")
        stat = conn.execute(
            f"SELECT count(*) AS total, "
            "sum(CASE WHEN m.id IS NULL OR (m.next_review_at IS NOT NULL "
            "  AND date(m.next_review_at) <= date('now','localtime')) THEN 1 ELSE 0 END) AS due "
            f"FROM {word_table} w JOIN user_wordbook uw ON uw.word_id = w.id AND uw.user_id = ? "
            "LEFT JOIN user_element_mastery m ON m.user_id = uw.user_id "
            "  AND m.element_type = 'word' AND m.element_id = w.id",
            (uid,),
        ).fetchone()
        reviewed_today = conn.execute(
            "SELECT count(*) AS n FROM user_element_mastery m "
            "JOIN user_wordbook uw ON uw.user_id = m.user_id AND uw.word_id = m.element_id "
            "WHERE m.user_id = ? AND m.element_type = 'word' "
            "AND date(m.last_reviewed_at) = date('now','localtime')",
            (uid,),
        ).fetchone()
        weak_rows = conn.execute(
            f"SELECT w.id, w.kana, w.kanji, w.chinese, w.english, m.mastery, m.wrong_count, m.next_review_at "
            f"FROM {word_table} w JOIN user_element_mastery m "
            "  ON m.element_type = 'word' AND m.element_id = w.id AND m.user_id = ? "
            "WHERE w.id IN (SELECT word_id FROM user_wordbook WHERE user_id = ?) "
            "ORDER BY m.wrong_count DESC, m.mastery ASC, m.next_review_at ASC LIMIT 5",
            (uid, uid),
        ).fetchall()
    finally:
        conn.close()

    weak = []
    for r in weak_rows:
        kanji, chinese = clean_word_display(r["kanji"], r["chinese"])
        weak.append(
            {
                "word_id": r["id"],
                "kana": r["kana"],
                "kanji": kanji,
                "chinese": chinese,
                "english": r["english"],
                "mastery": r["mastery"],
                "wrong_count": r["wrong_count"],
                "next_review_at": r["next_review_at"],
            }
        )

    return {
        "total_words": int(stat["total"] or 0),
        "due_count": int(stat["due"] or 0),
        "reviewed_today": int(reviewed_today["n"] or 0),
        "weak_words": weak,
        "today": datetime.now().strftime("%Y-%m-%d"),
    }


def chat_tool_get_settings(user: dict | None) -> dict:
    if not user:
        return {"error": "需要登录后才能读取设置"}
    uid = user["id"]
    conn = get_db()
    try:
        urow = conn.execute("SELECT daily_word_limit FROM users WHERE id = ?", (uid,)).fetchone()
        daily = int(urow["daily_word_limit"]) if urow and urow["daily_word_limit"] else 30
        word_table = pick_table(conn, "words", "word")
        stat = conn.execute(
            f"SELECT count(*) AS total, "
            "sum(CASE WHEN m.id IS NULL OR (m.next_review_at IS NOT NULL "
            "  AND date(m.next_review_at) <= date('now','localtime')) THEN 1 ELSE 0 END) AS due "
            f"FROM {word_table} w JOIN user_wordbook uw ON uw.word_id = w.id AND uw.user_id = ? "
            "LEFT JOIN user_element_mastery m ON m.user_id = uw.user_id "
            "  AND m.element_type = 'word' AND m.element_id = w.id",
            (uid,),
        ).fetchone()
    finally:
        conn.close()
    return {
        "daily_word_limit": daily,
        "total_words": int(stat["total"] or 0),
        "due_count": int(stat["due"] or 0),
    }


def chat_tool_set_daily_limit(user: dict | None, limit) -> dict:
    """只产出提案：真正的写入由前端确认后走 PUT /api/wordbook/settings。"""
    if not user:
        return {"error": "需要登录后才能修改设置"}
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return {"error": "limit 需要是 1-100 的整数"}
    if not 1 <= value <= 100:
        return {"error": "每日背单词数量需要在 1-100 之间"}
    return {
        "needs_confirmation": True,
        "field": "daily_word_limit",
        "value": value,
        "note": "尚未写入，必须由用户在界面上确认",
        "_card": {"type": "confirm_limit", "value": value},
        "_action": {"type": "set_daily_limit", "value": value},
    }


CHAT_TOOL_HANDLERS = {
    "analyze_sentence": chat_tool_analyze_sentence,
    "search_grammar": chat_tool_search_grammar,
    "search_word": chat_tool_search_word,
    "today_summary": chat_tool_today_summary,
    "get_settings": chat_tool_get_settings,
    "set_daily_limit": chat_tool_set_daily_limit,
}


def chat_run_tool(name: str, args: dict, user: dict | None) -> tuple[dict, dict | None, dict | None]:
    """执行工具，返回 (给模型看的结果, 前端卡片, 待确认动作)。"""
    handler = CHAT_TOOL_HANDLERS.get(name)
    if not handler:
        return {"error": f"未知工具 {name}"}, None, None
    try:
        raw = handler(user, **args)
    except TypeError:
        # 模型偶尔会漏参数或给错类型，退化成不带参数调用
        try:
            raw = handler(user)
        except Exception as exc:  # noqa: BLE001 - 工具失败不应中断整轮对话
            return {"error": f"工具执行失败：{exc}"}, None, None
    except Exception as exc:  # noqa: BLE001
        return {"error": f"工具执行失败：{exc}"}, None, None

    card = raw.pop("_card", None) if isinstance(raw, dict) else None
    action = raw.pop("_action", None) if isinstance(raw, dict) else None

    # 按工具类型生成前端结构化卡片（结果里已带 chapter/grammar_id/word_id，可直接跳详情）
    if card is None and isinstance(raw, dict):
        items = raw.get("items") or []
        if name == "analyze_sentence" and raw.get("matches"):
            card = {"type": "grammar", "title": "课本语法匹配", "items": raw["matches"]}
        elif name == "search_grammar" and items:
            card = {"type": "grammar", "title": "课本语法检索", "items": items}
        elif name == "search_word" and items:
            card = {"type": "word", "title": "课本单词检索", "items": items}
        elif name == "today_summary" and "total_words" in raw:
            card = {
                "type": "summary",
                "title": "今日学习总结",
                "data": {k: raw.get(k) for k in ("total_words", "due_count", "reviewed_today", "today")},
            }
        elif name == "get_settings" and "daily_word_limit" in raw:
            card = {"type": "settings", "title": "单词本设置", "data": raw}

    return raw, card, action


def chat_generate(contents: list, user: dict | None):
    """一次问答的生成器：边调模型边产出事件，流式与非流式接口共用。

    事件：("delta", 文本片段) / ("tool", 工具名) / ("final", 收尾数据)
    """
    client = llm_get_client()
    config = types.GenerateContentConfig(
        system_instruction=CHAT_SYSTEM_PROMPT,
        tools=[types.Tool(function_declarations=CHAT_TOOL_DECLARATIONS)],
    )
    final_config = types.GenerateContentConfig(
        system_instruction=CHAT_SYSTEM_PROMPT,
        tools=[types.Tool(function_declarations=CHAT_TOOL_DECLARATIONS)],
        tool_config=types.ToolConfig(
            function_calling_config=types.FunctionCallingConfig(mode="NONE")
        ),
    )

    seen_calls: dict[str, dict] = {}
    tool_names: list[str] = []
    cards: list[dict] = []
    action = None
    reply_parts: list[str] = []

    for _round in range(CHAT_MAX_ROUNDS):
        round_text = ""
        streamed_parts = []
        calls = []
        call_keys = []
        for chunk in client.models.generate_content_stream(model=CHAT_MODEL, contents=contents, config=config):
            candidate = chunk.candidates[0] if getattr(chunk, "candidates", None) else None
            content = candidate.content if candidate else None
            if content and content.parts:
                # 原样保留 part（含 thought_signature），构造新 Part 会导致下一轮 400
                streamed_parts.extend(content.parts)
            piece = getattr(chunk, "text", None)
            if piece:
                round_text += piece
                reply_parts.append(piece)
                yield ("delta", piece)
            for fc in (getattr(chunk, "function_calls", None) or []):
                if not getattr(fc, "name", None):
                    continue
                key = f"{fc.name}:{json.dumps(dict(fc.args or {}), ensure_ascii=False, sort_keys=True)}"
                if key in call_keys:
                    continue
                call_keys.append(key)
                calls.append(fc)

        if not calls:
            break

        # 把本轮模型内容回填进对话，再追加工具结果
        if streamed_parts:
            contents.append(types.Content(role="model", parts=streamed_parts))
        else:
            parts = [types.Part(text=round_text)] if round_text else []
            parts.extend(types.Part(function_call=fc) for fc in calls)
            contents.append(types.Content(role="model", parts=parts))

        response_parts = []
        for fc in calls:
            call_args = dict(fc.args or {})
            call_key = f"{fc.name}:{json.dumps(call_args, ensure_ascii=False, sort_keys=True)}"
            tool_names.append(fc.name)
            yield ("tool", fc.name)
            if call_key in seen_calls:
                # 同一工具同一参数重复调用：不再执行，直接告诉模型“查过了”
                result = {
                    "note": "相同参数的查询刚刚已经做过，请不要重复调用，直接用已有结果回答用户",
                }
            else:
                result, card, act = chat_run_tool(fc.name, call_args, user)
                seen_calls[call_key] = result
                if card:
                    cards.append(card)
                if act:
                    action = act
            response_parts.append(
                types.Part(
                    function_response=types.FunctionResponse(name=fc.name, response=result)
                )
            )
        contents.append({"role": "user", "parts": response_parts})
    else:
        # 工具轮次用尽：关闭工具再问一次，强制它用已有结果作答
        contents.append({
            "role": "user",
            "parts": [{"text": "请不要调用工具，直接根据上面查到的结果回答用户的问题。"}],
        })
        for chunk in client.models.generate_content_stream(model=CHAT_MODEL, contents=contents, config=final_config):
            piece = getattr(chunk, "text", None)
            if piece:
                reply_parts.append(piece)
                yield ("delta", piece)

    reply = "".join(reply_parts).strip() or "没查到可用信息，可以换一种说法再问一次。"
    yield ("final", {"reply": reply, "tools": tool_names, "cards": cards, "action": action})


def chat_sse(data: dict) -> str:
    """把一条事件序列化成 SSE 帧。"""
    return "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"


@app.route("/api/chat", methods=["POST"])
def chat():
    """AI 学习助手：一次请求内完成“模型思考 → 调工具 → 组织回答”。

    body 带 stream=true（或 Accept: text/event-stream）时按 SSE 逐字返回。
    """
    payload = request.get_json(silent=True) or {}
    message = str(payload.get("message") or "").strip()[:CHAT_MAX_MESSAGE_CHARS]
    if not message:
        return jsonify({"error": "message is required"}), 400

    user = get_current_user()
    identity = f"user:{user['id']}" if user else f"ip:{request.remote_addr or 'unknown'}"
    if not chat_rate_allow(identity):
        return jsonify({"error": "提问太快了，请稍等一会儿再试"}), 429

    contents = []
    for item in (payload.get("history") or [])[-CHAT_HISTORY_LIMIT:]:
        role = "model" if str(item.get("role")) == "model" else "user"
        text = str(item.get("text") or "").strip()[:CHAT_MAX_MESSAGE_CHARS]
        if text:
            contents.append({"role": role, "parts": [{"text": text}]})
    contents.append({"role": "user", "parts": [{"text": message}]})

    accept = request.headers.get("Accept") or ""
    want_stream = str(payload.get("stream") or "").lower() in ("1", "true", "yes") or "text/event-stream" in accept

    if want_stream:
        def generate():
            yield chat_sse({"type": "meta", "model": CHAT_MODEL, "logged_in": bool(user)})
            try:
                for event, data in chat_generate(contents, user):
                    if event == "delta":
                        yield chat_sse({"type": "delta", "text": data})
                    elif event == "tool":
                        yield chat_sse({"type": "tool", "name": data})
                    else:
                        yield chat_sse({
                            "type": "done",
                            "model": CHAT_MODEL,
                            "logged_in": bool(user),
                            **data,
                        })
            except Exception as exc:  # noqa: BLE001 - 流已开始，只能把错误写进流里
                yield chat_sse({"type": "error", "message": f"AI 服务暂时不可用：{exc}"})

        return Response(
            stream_with_context(generate()),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",  # 让 nginx 不要缓冲，否则前端拿不到逐字效果
            },
        )

    # 兼容老客户端：同一套生成逻辑，收齐后一次性返回
    try:
        result = {"reply": "", "tools": [], "cards": [], "action": None}
        for event, data in chat_generate(contents, user):
            if event == "final":
                result = data
    except Exception as exc:  # noqa: BLE001 - 上游模型错误统一转成 502
        return jsonify({"error": f"AI 服务暂时不可用：{exc}"}), 502

    return jsonify({
        "reply": result["reply"],
        "tools": result["tools"],
        "cards": result["cards"],
        "action": result["action"],
        "model": CHAT_MODEL,
        "logged_in": bool(user),
    })


if __name__ == "__main__":
    ensure_schema()
    app.run(debug=True, port=5000)
