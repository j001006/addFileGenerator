# -*- coding: utf-8 -*-
"""
hwp_template_report_api.py

목적
- 사용자가 업로드한 회의요약본 양식(.hwp 또는 .hwpx)을 HWPX로 변환/파싱한다.
- backend/data/{room_name}/sessions/{session_id}/live_recordings.sqlite3 에 저장된 회의 STT를 읽는다.
- 로컬 Ollama GEMMA(gemma3:27b 등)에 양식 항목별 작성 내용을 요청한다.
- 원본 HWP/HWPX 양식의 레이아웃을 최대한 유지하면서 텍스트 내용만 채운 HWP/HWPX 파일을 생성한다.

필수 환경
- Windows + 한글(HWP) 설치 + pywin32
- pip install pywin32 psutil requests fastapi python-multipart
- Ollama 실행: ollama serve
- 모델 설치: ollama pull gemma3:27b

FastAPI 연결
1) 이 파일을 backend/hwp_template_report_api.py 로 저장
2) backend/main.py 에 추가
   from hwp_template_report_api import router as hwp_template_report_router
   app.include_router(hwp_template_report_router)

CLI 테스트
python hwp_template_report_api.py --template "C:\\path\\회의요약본.hwp" --room "테스트룸" --session "SESSION_ID" --format hwp
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests

try:
    import psutil
except Exception:  # pragma: no cover
    psutil = None

try:
    import winreg
    import win32com.client
except Exception:  # pragma: no cover
    winreg = None
    win32com = None

try:
    from fastapi import APIRouter, File, Form, HTTPException, UploadFile
    from fastapi.responses import FileResponse
except Exception:  # pragma: no cover
    APIRouter = None
    File = Form = UploadFile = None
    FileResponse = None


# ============================================================
# 기본 경로/모델 설정
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
OUTPUT_ROOT = DATA_DIR / "filled_hwp_reports"

# HWP 양식 작성용 모델
# 프로젝트 내부 SLM_Loader의 qwen alias를 우선 사용한다.
HWP_REPORT_MODEL = (
    os.getenv("HWP_REPORT_MODEL")
    or os.getenv("REPORT_CHUNK_MODEL")
    or os.getenv("REALTIME_SLM_MODEL")
    or "Qwen2.5:3B"
)

try:
    from SLM_Loader import generate_ollama_chat_response
except Exception as e:
    generate_ollama_chat_response = None
    SLM_LOADER_IMPORT_ERROR = e
    
HWP_EXE_PATH = os.getenv(
    "HWP_EXE_PATH",
    r"C:\Program Files (x86)\Hnc\Office 2024\HOffice130\Bin\Hwp.exe",
)

RESERVED_ROOM_NAMES = {"_users", "sessions", "global_library"}
ROOM_NAME_PATTERN = re.compile(r"^[0-9A-Za-z가-힣ㄱ-ㅎㅏ-ㅣ _().-]{1,60}$")

COMMON_FIELD_HINTS = [
    "회의 제목", "회의명", "제목", "회의 일시", "일시", "장소", "참석자", "작성자",
    "회의 목적", "목적", "안건", "논의 안건", "주요 안건", "회의 내용", "주요 내용",
    "논의 내용", "결정 사항", "의사결정", "결론", "향후 계획", "후속 조치",
    "액션 아이템", "Action Item", "To-Do", "TODO", "담당자", "기한", "리스크", "특이사항",
]

PLACEHOLDER_PATTERNS = [
    re.compile(r"\{\{\s*([^{}\n]{1,40})\s*\}\}"),
    re.compile(r"\[\[\s*([^\[\]\n]{1,40})\s*\]\]"),
    re.compile(r"\$\{\s*([^{}\n]{1,40})\s*\}"),
]


@dataclass
class ParagraphRef:
    section_path: Path
    elem: Any
    text_nodes: List[Any]
    text: str
    index: int


# ============================================================
# HWP COM 유틸
# ============================================================

def kill_hwp_processes() -> None:
    """실행 중인 HWP 프로세스를 종료한다. COM 변환 충돌 방지용."""
    if psutil is None:
        return
    for proc in psutil.process_iter(["name"]):
        try:
            name = proc.info.get("name") or ""
            if "hwp" in name.lower():
                print(f"[HWP] 실행 중인 HWP 종료: {name}")
                proc.terminate()
                proc.wait(timeout=5)
        except Exception as e:
            print(f"[WARN] HWP 프로세스 종료 실패: {e}")


def check_hwp_com_registration() -> bool:
    """HWPFrame.HwpObject COM 등록 여부를 확인하고, 없으면 /regserver 등록을 시도한다."""
    if winreg is None:
        raise RuntimeError("winreg를 사용할 수 없습니다. Windows 환경에서 실행하세요.")
    try:
        key = winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"HWPFrame.HwpObject\CLSID")
        winreg.CloseKey(key)
        return True
    except FileNotFoundError:
        if not Path(HWP_EXE_PATH).exists():
            raise RuntimeError(f"HWP 실행 파일을 찾을 수 없습니다: {HWP_EXE_PATH}")
        subprocess.run([HWP_EXE_PATH, "/regserver"], check=False)
        return False


def _new_hwp_object():
    if win32com is None:
        raise RuntimeError("pywin32가 필요합니다. `pip install pywin32` 후 Windows에서 실행하세요.")
    check_hwp_com_registration()
    hwp = win32com.client.DispatchEx("HWPFrame.HwpObject")
    try:
        hwp.RegisterModule("FilePathCheckDLL", "SecurityModule")
    except Exception:
        # 일부 환경에서는 보안 모듈 등록이 실패해도 Open/SaveAs가 동작한다.
        pass
    return hwp


def convert_hwp_to_hwpx(hwp_path: str | Path, hwpx_path: str | Path) -> Path:
    hwp_path = Path(hwp_path).resolve()
    hwpx_path = Path(hwpx_path).resolve()
    hwpx_path.parent.mkdir(parents=True, exist_ok=True)

    hwp = _new_hwp_object()
    try:
        hwp.Open(str(hwp_path), "HWP", "")
        hwp.SaveAs(str(hwpx_path), "HWPX", "")
    finally:
        try:
            hwp.Quit()
        except Exception:
            pass
    return hwpx_path


def convert_hwpx_to_hwp(hwpx_path: str | Path, hwp_path: str | Path) -> Path:
    hwpx_path = Path(hwpx_path).resolve()
    hwp_path = Path(hwp_path).resolve()
    hwp_path.parent.mkdir(parents=True, exist_ok=True)

    hwp = _new_hwp_object()
    try:
        hwp.Open(str(hwpx_path), "HWPX", "")
        hwp.SaveAs(str(hwp_path), "HWP", "")
    finally:
        try:
            hwp.Quit()
        except Exception:
            pass
    return hwp_path


# ============================================================
# 룸/세션 transcript 읽기
# ============================================================

def sanitize_room_name(room_name: str) -> str:
    room_name = (room_name or "").strip()
    if not room_name:
        raise ValueError("room_name이 필요합니다.")
    if room_name in RESERVED_ROOM_NAMES:
        raise ValueError(f"예약된 룸 이름은 사용할 수 없습니다: {room_name}")
    if "/" in room_name or "\\" in room_name or ".." in room_name:
        raise ValueError("room_name에 경로 문자를 사용할 수 없습니다.")
    if not ROOM_NAME_PATTERN.match(room_name):
        raise ValueError("room_name은 한글, 영어, 숫자, 공백, _, -, ., 괄호만 사용할 수 있습니다.")
    return room_name


def validate_session_id(session_id: str) -> str:
    session_id = (session_id or "").strip()
    if not session_id or "/" in session_id or "\\" in session_id or ".." in session_id:
        raise ValueError("잘못된 session_id입니다.")
    return session_id


def get_live_db_path(room_name: str, session_id: str) -> Path:
    room_name = sanitize_room_name(room_name)
    session_id = validate_session_id(session_id)
    return DATA_DIR / room_name / "sessions" / session_id / "live_recordings.sqlite3"


def find_live_db_path_by_session_id(session_id: str) -> Optional[Path]:
    """room_name을 모를 때 backend/data/*/sessions/{session_id}/live_recordings.sqlite3를 검색."""
    session_id = validate_session_id(session_id)
    if not DATA_DIR.exists():
        return None
    for room_dir in DATA_DIR.iterdir():
        if not room_dir.is_dir():
            continue
        if room_dir.name.startswith("_") or room_dir.name in RESERVED_ROOM_NAMES:
            continue
        candidate = room_dir / "sessions" / session_id / "live_recordings.sqlite3"
        if candidate.exists():
            return candidate
    return None


def _format_sec(sec: float | int | None) -> str:
    sec_int = int(sec or 0)
    mm = sec_int // 60
    ss = sec_int % 60
    return f"{mm:02d}:{ss:02d}"


def read_session_transcript(room_name: Optional[str], session_id: str) -> str:
    """
    현재 프로젝트의 실제 저장 구조를 우선 사용한다.

    1순위: backend/data/meeting_app.sqlite3 의 transcript_lines
    2순위: backend/data/{room}/sessions/{session_id}/live_recordings.sqlite3 의 live_transcripts
    """
    session_id = validate_session_id(session_id)

    # ============================================================
    # 1. 현재 실제 저장 구조: meeting_app.sqlite3 / transcript_lines
    # ============================================================
    meeting_app_db = DATA_DIR / "meeting_app.sqlite3"

    if meeting_app_db.exists():
        conn = sqlite3.connect(str(meeting_app_db))
        conn.row_factory = sqlite3.Row

        try:
            rows = conn.execute(
                """
                SELECT speaker, start_sec, end_sec, text, created_at
                FROM transcript_lines
                WHERE session_id = ?
                ORDER BY start_sec ASC, end_sec ASC, created_at ASC
                """,
                (session_id,),
            ).fetchall()
        finally:
            conn.close()

        lines = []
        for row in rows:
            text = (row["text"] or "").strip()
            if not text:
                continue

            speaker = row["speaker"] or "익명1"
            start = _format_sec(row["start_sec"])
            end = _format_sec(row["end_sec"] or row["start_sec"])
            lines.append(f"[{start}~{end}] {speaker}: {text}")

        if lines:
            return "\n".join(lines).strip()

    # ============================================================
    # 2. 예전 구조 fallback: live_recordings.sqlite3 / live_transcripts
    # ============================================================
    if room_name:
        db_path = get_live_db_path(room_name, session_id)
    else:
        db_path = find_live_db_path_by_session_id(session_id)

    if db_path is None or not db_path.exists():
        raise FileNotFoundError(
            "회의 STT를 찾지 못했습니다. "
            f"meeting_app.sqlite3 transcript_lines와 live_recordings.sqlite3 모두 비어 있습니다. "
            f"session_id={session_id}, room_name={room_name or ''}"
        )

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    try:
        rows = conn.execute(
            """
            SELECT speaker, start_sec, end_sec, text, created_at
            FROM live_transcripts
            WHERE session_id = ?
            ORDER BY start_sec ASC, created_at ASC
            """,
            (session_id,),
        ).fetchall()
    finally:
        conn.close()

    lines = []
    for row in rows:
        text = (row["text"] or "").strip()
        if not text:
            continue

        speaker = row["speaker"] or "익명1"
        start = _format_sec(row["start_sec"])
        end = _format_sec(row["end_sec"] or row["start_sec"])
        lines.append(f"[{start}~{end}] {speaker}: {text}")

    return "\n".join(lines).strip()


# ============================================================
# Ollama GEMMA 호출
# ============================================================

def extract_json_object(text: str) -> dict:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?", "", cleaned).strip()
    cleaned = re.sub(r"```$", "", cleaned).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"JSON object를 찾을 수 없습니다: {cleaned[:500]}")
    return json.loads(cleaned[start : end + 1])


def call_qwen_chat_json(
    system_prompt: str,
    user_prompt: str,
    model_name: str = HWP_REPORT_MODEL,
    timeout: int = 900,
    temperature: float = 0.1,
    num_predict: int = 4096,
) -> dict:
    """
    프로젝트 내부 SLM_Loader를 통해 Qwen/Ollama를 호출하고 JSON 객체로 파싱한다.
    직접 requests.post('/api/chat')를 호출하지 않는다.
    """
    if generate_ollama_chat_response is None:
        raise RuntimeError(
            f"SLM_Loader.generate_ollama_chat_response import 실패: "
            f"{SML_LOADER_IMPORT_ERROR if 'SML_LOADER_IMPORT_ERROR' in globals() else SLM_LOADER_IMPORT_ERROR}"
        )

    content = generate_ollama_chat_response(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        model_name=model_name,
        max_new_tokens=num_predict,
        temperature=temperature,
        top_p=0.9,
        format_json=True,
    )

    if not content or not str(content).strip():
        raise RuntimeError("Qwen 응답이 비어 있습니다.")

    return extract_json_object(str(content))

def detect_fields_with_qwen(template_text: str) -> List[str]:
    system = """
너는 HWP 회의요약본 양식에서 사용자가 채워야 하는 항목명을 추출하는 파서다.
반드시 JSON 하나만 출력한다. 설명하지 마라.
""".strip()

    user = f"""
아래는 회의요약본 양식에서 추출한 텍스트다.

사용자가 회의 내용을 기반으로 작성해야 하는 항목명만 추출하라.
로고, 회사명, 고정 안내문, 문서번호, 페이지 번호처럼 채우는 항목이 아닌 것은 제외하라.

출력 JSON schema:
{{"fields": ["회의 제목", "회의 내용", "향후 계획"]}}

[양식 텍스트]
{template_text[:12000]}
""".strip()

    data = call_qwen_chat_json(
        system,
        user,
        model_name=HWP_REPORT_MODEL,
        num_predict=1024,
        temperature=0.1,
    )

    fields = data.get("fields", [])
    if not isinstance(fields, list):
        return []

    return normalize_fields([str(x).strip() for x in fields if str(x).strip()])

def normalize_field_key(value: str) -> str:
    """
    필드명 비교용 정규화.
    예:
    '의결 사항(요약)' -> '의결사항요약'
    '소집 및 발안자' -> '소집및발안자'
    """
    return re.sub(r"[^0-9a-zA-Z가-힣]", "", str(value or "")).lower()


def get_value_by_fuzzy_key(data: dict, field: str) -> str:
    """
    Qwen이 JSON key를 살짝 다르게 내보내도 최대한 원래 필드와 매칭한다.
    """
    if field in data:
        return data.get(field, "")

    target = normalize_field_key(field)

    for key, value in data.items():
        if normalize_field_key(key) == target:
            return value

    for key, value in data.items():
        nk = normalize_field_key(key)
        if target in nk or nk in target:
            return value

    return ""


def generate_field_values(fields: List[str], transcript: str, template_text: str = "") -> Dict[str, str]:
    if not fields:
        raise ValueError("채울 필드가 없습니다.")
    if not transcript:
        raise ValueError("회의 transcript가 비어 있습니다.")

    system = """
너는 회사 공식 회의요약본을 작성하는 로컬 회의록 작성 AI다.

규칙:
1. 반드시 회의 STT에 근거해서만 작성한다.
2. 모르는 사실은 만들지 않는다.
3. 각 항목은 공식 문서체 한국어로 작성한다.
4. 출력은 반드시 JSON 하나만 한다.
5. JSON key는 사용자가 준 항목명과 최대한 정확히 일치시킨다.
6. 값은 문자열만 사용한다. 배열/객체를 값으로 쓰지 않는다.
7. 내용이 불확실한 항목도 빈 문자열로 두지 말고, STT에서 추론 가능한 최소 내용을 작성한다.
""".strip()

    schema_example = {field: "작성 내용" for field in fields}

    user = f"""
아래 회의 STT를 바탕으로 회의요약본 양식의 각 항목을 작성하라.

[양식 항목]
{json.dumps(fields, ensure_ascii=False)}

[출력 JSON 예시]
{json.dumps(schema_example, ensure_ascii=False, indent=2)}

[작성 지침]
- 부서명: STT에서 명확하지 않으면 "미기재"라고 작성한다.
- 건명: 회의의 핵심 주제를 한 줄 제목으로 작성한다.
- 장소: STT에서 명확하지 않으면 "미기재"라고 작성한다.
- 소집 및 발안자: STT에서 명확하지 않으면 "미기재"라고 작성한다.
- 의결 사항 또는 요약: 결정 사항, 논의 결과, 후속 조치를 공식 문서체로 요약한다.
- 참석자: STT에서 명확하지 않으면 "미기재"라고 작성한다.

[양식 전체 텍스트 참고]
{template_text[:5000] if template_text else "(없음)"}

[회의 STT]
{transcript[-30000:]}
""".strip()

    data = call_qwen_chat_json(
        system,
        user,
        model_name=HWP_REPORT_MODEL,
        num_predict=4096,
        temperature=0.1,
    )

    values: Dict[str, str] = {}

    for field in fields:
        value = get_value_by_fuzzy_key(data, field)

        if isinstance(value, (list, tuple)):
            value = "\n".join(str(x) for x in value)
        elif isinstance(value, dict):
            value = json.dumps(value, ensure_ascii=False)
        else:
            value = str(value or "")

        values[field] = value.strip()

    non_empty_count = sum(1 for v in values.values() if v.strip())
    if non_empty_count == 0:
        raise RuntimeError(
            f"Qwen이 양식 항목 값을 생성하지 못했습니다. fields={fields}, raw={data}"
        )

    return values

# ============================================================
# HWPX 파싱/수정
# ============================================================

def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def register_xml_namespaces(xml_path: Path) -> None:
    try:
        for _, ns in __import__("xml.etree.ElementTree").ElementTree.iterparse(str(xml_path), events=("start-ns",)):
            prefix, uri = ns
            if prefix is None:
                prefix = ""
            __import__("xml.etree.ElementTree").ElementTree.register_namespace(prefix, uri)
    except Exception:
        pass


def iter_section_xml_files(extract_dir: Path) -> List[Path]:
    contents_dir = extract_dir / "Contents"
    if not contents_dir.exists():
        raise FileNotFoundError(f"HWPX Contents 폴더를 찾지 못했습니다: {contents_dir}")
    return sorted(contents_dir.glob("section*.xml"))


def get_text_nodes(elem: Any) -> List[Any]:
    return [node for node in elem.iter() if local_name(str(node.tag)) == "t"]


def paragraph_text(p_elem: Any) -> str:
    return "".join((node.text or "") for node in get_text_nodes(p_elem))


def load_paragraph_refs(section_files: List[Path]) -> Tuple[List[ParagraphRef], Dict[Path, Any]]:
    import xml.etree.ElementTree as ET

    refs: List[ParagraphRef] = []
    trees: Dict[Path, Any] = {}
    idx = 0
    for section_path in section_files:
        register_xml_namespaces(section_path)
        tree = ET.parse(str(section_path))
        trees[section_path] = tree
        root = tree.getroot()
        for elem in root.iter():
            if local_name(str(elem.tag)) == "p":
                text_nodes = get_text_nodes(elem)
                text = "".join((n.text or "") for n in text_nodes)
                refs.append(ParagraphRef(section_path, elem, text_nodes, text, idx))
                idx += 1
    return refs, trees


def extract_visible_template_text(paragraphs: List[ParagraphRef]) -> str:
    lines = []
    for ref in paragraphs:
        text = re.sub(r"\s+", " ", ref.text or "").strip()
        if text:
            lines.append(text)
    return "\n".join(lines)


def normalize_fields(fields: Iterable[str]) -> List[str]:
    seen = set()
    normalized: List[str] = []
    for field in fields:
        f = re.sub(r"[\s:：]+$", "", str(field or "").strip())
        f = re.sub(r"^[-•*\s]+", "", f)
        if not f or len(f) > 40:
            continue
        key = f.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(f)
    return normalized


def extract_placeholder_fields(template_text: str) -> List[str]:
    fields: List[str] = []
    for pattern in PLACEHOLDER_PATTERNS:
        fields.extend(m.group(1).strip() for m in pattern.finditer(template_text or ""))
    return normalize_fields(fields)


def detect_fields_heuristically(template_text: str) -> List[str]:
    found = []
    for hint in COMMON_FIELD_HINTS:
        if re.search(re.escape(hint), template_text, flags=re.IGNORECASE):
            found.append(hint)

    # "항목명:" 패턴도 후보로 추출
    for line in template_text.splitlines():
        line = line.strip()
        m = re.match(r"^([가-힣A-Za-z0-9 ()/_-]{2,30})\s*[:：]", line)
        if m:
            found.append(m.group(1).strip())
    return normalize_fields(found)


def is_blank_like(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return True
    t2 = re.sub(r"[\s_\-—–=ㆍ·\.。:：/\\|]+", "", t)
    return len(t2) == 0


def replace_placeholders(paragraphs: List[ParagraphRef], field_values: Dict[str, str]) -> int:
    replaced = 0

    for ref in paragraphs:
        for node in ref.text_nodes:
            original = node.text or ""
            updated = original

            for field, value in field_values.items():
                value = str(value or "").strip()

                # 빈 값이면 placeholder를 지우지 않는다.
                if not value:
                    continue

                placeholder_candidates = [
                    "{{" + field + "}}",
                    "{{ " + field + " }}",
                    "[[" + field + "]]",
                    "[[ " + field + " ]]",
                    "${" + field + "}",
                    "${ " + field + " }",
                ]

                for ph in placeholder_candidates:
                    if ph in updated:
                        updated = updated.replace(ph, value)

            if updated != original:
                node.text = updated
                replaced += 1

    return replaced

def field_in_text(field: str, text: str) -> bool:
    compact_field = re.sub(r"\s+", "", field).lower()
    compact_text = re.sub(r"\s+", "", text or "").lower()
    return compact_field in compact_text


def replace_after_label_in_same_paragraph(ref: ParagraphRef, field: str, value: str) -> bool:
    """'회의 제목: ____' 같은 문단이면 콜론 뒤를 교체."""
    full = ref.text or ""
    if not field_in_text(field, full):
        return False
    pattern = re.compile(rf"({re.escape(field)}\s*[:：]\s*)(.*)$", flags=re.IGNORECASE)
    m = pattern.search(full)
    if not m:
        return False

    new_text = full[: m.start()] + m.group(1) + value
    if ref.text_nodes:
        ref.text_nodes[0].text = new_text
        for node in ref.text_nodes[1:]:
            node.text = ""
        return True
    return False


def find_next_blank_paragraph(paragraphs: List[ParagraphRef], start_index: int, max_scan: int = 8) -> Optional[ParagraphRef]:
    for ref in paragraphs[start_index + 1 : start_index + 1 + max_scan]:
        if ref.text_nodes and is_blank_like(ref.text):
            return ref
    return None


def append_value_to_label_paragraph(ref: ParagraphRef, field: str, value: str) -> bool:
    if not ref.text_nodes:
        return False
    # 마지막 텍스트 노드에 붙인다. 별도 blank cell이 없는 양식의 fallback.
    suffix = "\n" + value if value else ""
    ref.text_nodes[-1].text = (ref.text_nodes[-1].text or "") + suffix
    return True


def fill_by_label_proximity(paragraphs: List[ParagraphRef], field_values: Dict[str, str]) -> int:
    changed = 0
    used_blank_indexes = set()

    for field, value in field_values.items():
        if not value:
            continue
        candidates = [ref for ref in paragraphs if field_in_text(field, ref.text)]
        if not candidates:
            continue

        target_label = candidates[0]

        # 1) 같은 문단의 콜론 뒤 내용 교체
        if replace_after_label_in_same_paragraph(target_label, field, value):
            changed += 1
            continue

        # 2) 라벨 다음의 빈 문단/빈 셀에 삽입
        blank = find_next_blank_paragraph(paragraphs, target_label.index, max_scan=10)
        if blank is not None and blank.index not in used_blank_indexes:
            blank.text_nodes[0].text = value
            for node in blank.text_nodes[1:]:
                node.text = ""
            used_blank_indexes.add(blank.index)
            changed += 1
            continue

        # 3) fallback: 라벨 문단 자체에 줄바꿈 후 내용 추가
        if append_value_to_label_paragraph(target_label, field, value):
            changed += 1

    return changed


def write_xml_trees(trees: Dict[Path, Any]) -> None:
    for path, tree in trees.items():
        tree.write(str(path), encoding="utf-8", xml_declaration=True)


def unzip_hwpx(hwpx_path: Path, extract_dir: Path) -> None:
    with zipfile.ZipFile(str(hwpx_path), "r") as zipf:
        zipf.extractall(str(extract_dir))


def zip_hwpx_dir(extract_dir: Path, output_hwpx: Path) -> Path:
    output_hwpx.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(output_hwpx), "w", compression=zipfile.ZIP_DEFLATED) as zipf:
        for file_path in sorted(extract_dir.rglob("*")):
            if file_path.is_file():
                arcname = file_path.relative_to(extract_dir).as_posix()
                zipf.write(str(file_path), arcname)
    return output_hwpx


# ============================================================
# 전체 파이프라인
# ============================================================

def prepare_template_as_hwpx(template_path: Path, work_dir: Path) -> Path:
    ext = template_path.suffix.lower()
    temp_hwpx = work_dir / f"template_{uuid.uuid4().hex}.hwpx"

    if ext == ".hwpx":
        shutil.copy2(str(template_path), str(temp_hwpx))
        return temp_hwpx
    if ext == ".hwp":
        return convert_hwp_to_hwpx(template_path, temp_hwpx)
    raise ValueError(f"지원하지 않는 양식 파일 형식입니다: {ext}")


def determine_fields(template_text: str, use_llm_field_detection: bool = True) -> List[str]:
    placeholder_fields = extract_placeholder_fields(template_text)
    if placeholder_fields:
        return placeholder_fields

    if use_llm_field_detection:
        try:
            fields = detect_fields_with_qwen(template_text)
            if fields:
                return fields
        except Exception as e:
            print(f"[WARN] QWEN 필드 감지 실패, 휴리스틱으로 전환: {e}")

    return detect_fields_heuristically(template_text)


def generate_report_from_hwp_template(
    template_path: str | Path,
    session_id: str,
    room_name: Optional[str] = None,
    output_format: str = "hwp",
    output_dir: str | Path | None = None,
    use_llm_field_detection: bool = True,
) -> Dict[str, Any]:
    """
    HWP/HWPX 양식 + 회의 세션 STT → 채워진 회의요약본 생성.

    output_format: "hwp" 또는 "hwpx"
    """
    template_path = Path(template_path).resolve()
    if not template_path.exists():
        raise FileNotFoundError(f"양식 파일이 없습니다: {template_path}")

    output_format = (output_format or "hwp").lower().strip()
    if output_format not in {"hwp", "hwpx"}:
        raise ValueError("output_format은 'hwp' 또는 'hwpx'만 가능합니다.")

    transcript = read_session_transcript(room_name, session_id)
    if not transcript:
        raise ValueError("해당 세션의 회의 STT가 비어 있습니다.")

    out_dir = Path(output_dir).resolve() if output_dir else OUTPUT_ROOT / datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="hwp_template_fill_") as tmp:
        work_dir = Path(tmp)
        template_hwpx = prepare_template_as_hwpx(template_path, work_dir)
        extract_dir = work_dir / "unzipped"
        unzip_hwpx(template_hwpx, extract_dir)

        section_files = iter_section_xml_files(extract_dir)
        paragraphs, trees = load_paragraph_refs(section_files)
        template_text = extract_visible_template_text(paragraphs)

        fields = determine_fields(template_text, use_llm_field_detection=use_llm_field_detection)
        if not fields:
            raise ValueError(
                "양식에서 채울 항목을 찾지 못했습니다. "
                "양식에 {{회의 제목}}, {{회의 내용}} 같은 placeholder를 넣으면 가장 안정적입니다."
            )

        field_values = generate_field_values(fields, transcript, template_text=template_text)

        changed = replace_placeholders(paragraphs, field_values)
        if changed == 0:
            changed = fill_by_label_proximity(paragraphs, field_values)

        if changed == 0:
            raise RuntimeError(
                "양식 항목은 감지했지만 실제 HWPX 위치에 내용을 삽입하지 못했습니다. "
                "라벨 다음 칸에 빈 텍스트 영역을 만들거나 {{항목명}} placeholder를 넣어 주세요."
            )

        write_xml_trees(trees)

        stem = template_path.stem
        output_hwpx = out_dir / f"{stem}_filled_{session_id[:8]}.hwpx"
        zip_hwpx_dir(extract_dir, output_hwpx)

        if output_format == "hwpx":
            final_path = output_hwpx
        else:
            final_path = out_dir / f"{stem}_filled_{session_id[:8]}.hwp"
            convert_hwpx_to_hwp(output_hwpx, final_path)

    return {
        "ok": True,
        "templatePath": str(template_path),
        "roomName": room_name or "",
        "sessionId": session_id,
        "fields": fields,
        "fieldValues": field_values,
        "changedCount": changed,
        "outputPath": str(final_path),
        "outputHwpxPath": str(output_hwpx),
        "model": HWP_REPORT_MODEL,
    }


# ============================================================
# FastAPI Router
# ============================================================

if APIRouter is not None:
    router = APIRouter(prefix="/meeting-report-template", tags=["Meeting Report Template"])

    @router.post("/generate")
    async def generate_template_report_api(
        template: UploadFile = File(...),
        sessionId: str = Form(...),
        roomName: str = Form(""),
        outputFormat: str = Form("hwp"),
        useLlmFieldDetection: bool = Form(True),
    ):
        """
        multipart/form-data:
        - template: .hwp 또는 .hwpx 파일
        - sessionId: 회의 세션 ID
        - roomName: 룸 이름. 비워도 sessionId로 backend/data 내부 검색 시도
        - outputFormat: hwp 또는 hwpx
        """
        ext = Path(template.filename or "").suffix.lower()
        if ext not in {".hwp", ".hwpx"}:
            raise HTTPException(status_code=400, detail="template은 .hwp 또는 .hwpx만 가능합니다.")

        req_id = uuid.uuid4().hex
        upload_dir = OUTPUT_ROOT / "uploads" / req_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        saved_template = upload_dir / f"template{ext}"

        try:
            content = await template.read()
            saved_template.write_bytes(content)

            result = generate_report_from_hwp_template(
                template_path=saved_template,
                session_id=sessionId,
                room_name=roomName or None,
                output_format=outputFormat,
                output_dir=OUTPUT_ROOT / req_id,
                use_llm_field_detection=useLlmFieldDetection,
            )
            output_path = Path(result["outputPath"])
            if not output_path.exists():
                raise RuntimeError(f"생성 결과 파일을 찾을 수 없습니다: {output_path}")

            return FileResponse(
                path=str(output_path),
                filename=output_path.name,
                media_type="application/octet-stream",
            )
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"회의요약본 양식 작성 실패: {str(e)}")
else:
    router = None


# ============================================================
# CLI
# ============================================================

def main() -> None:
    parser = argparse.ArgumentParser(description="HWP 회의요약본 양식을 회의 세션 STT 기반으로 자동 작성")
    parser.add_argument("--template", required=True, help="회의요약본 양식 .hwp 또는 .hwpx 경로")
    parser.add_argument("--session", required=True, help="session_id")
    parser.add_argument("--room", default="", help="room_name. 비우면 session_id로 backend/data 전체 검색")
    parser.add_argument("--format", default="hwp", choices=["hwp", "hwpx"], help="출력 형식")
    parser.add_argument("--output-dir", default="", help="출력 폴더")
    parser.add_argument("--no-llm-field-detect", action="store_true", help="양식 필드 감지에 GEMMA를 쓰지 않고 휴리스틱만 사용")
    args = parser.parse_args()

    kill_hwp_processes()
    result = generate_report_from_hwp_template(
        template_path=args.template,
        session_id=args.session,
        room_name=args.room or None,
        output_format=args.format,
        output_dir=args.output_dir or None,
        use_llm_field_detection=not args.no_llm_field_detect,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
