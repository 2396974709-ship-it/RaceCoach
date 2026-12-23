"""把原始训练笔记与可选的整理目录转换成保留原文行号的入库资料。"""

import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from racecoach.domain.knowledge import target_events

HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+?)\s*$")
ORIGINAL_LINES = re.compile(r"^> 原笔记第 (\d+)[–-](\d+) 行。")
IMAGE = re.compile(r"^\s*!\[[^\]]*\]\(.*\)\s*$")
TARGET_CHARS = 500


@dataclass(frozen=True)
class Section:
    """笔记的一节，first 与 last 是原文件中包含首尾的行号。"""

    heading: str
    first: int
    last: int


def _outline_sections(outline: str, lines: list[str], fingerprint: str) -> list[Section]:
    """核对整理版对应的原始文件，并校验每节的原文范围完整且互不重叠。"""
    if f"<!-- 原文件 SHA-256 {fingerprint} -->" not in outline:
        raise ValueError("整理版与原笔记不是同一版。请更新整理版，或按原笔记自身标题导入。")
    sections = []
    used: set[int] = set()
    heading = ""
    for line in outline.splitlines():
        if line.startswith("### "):
            heading = line[4:].strip(" *")
        if match := ORIGINAL_LINES.match(line):
            first, last = map(int, match.groups())
            if not heading or not 1 <= first <= last <= len(lines):
                raise ValueError("整理版含无效的原笔记行号。")
            positions = set(range(first, last + 1))
            if used.intersection(positions):
                raise ValueError("整理版有重复的原笔记范围。")
            used.update(positions)
            sections.append(Section(heading, first, last))
            heading = ""
    if not sections or any(line.strip() and number not in used for number, line in enumerate(lines, 1)):
        raise ValueError("整理版未能定位全部原笔记内容。")
    return sections


def _original_sections(lines: list[str]) -> list[Section]:
    """没有整理版时沿原笔记的小标题分节，保留标题前的原文。"""
    sections = []
    title, first = "训练笔记", 1
    for number, line in enumerate(lines, 1):
        if match := HEADING.match(line):
            if number > first:
                sections.append(Section(title, first, number - 1))
            title, first = match[1].strip(" *"), number
    sections.append(Section(title, first, len(lines)))
    return sections


def _line_pieces(line: str) -> list[str]:
    """给特别长的原文行分段，优先保留句界，分段后的定位仍是该原始行。"""
    pieces = []
    rest = line.strip()
    while len(rest) > TARGET_CHARS:
        sentence_end = max(rest.rfind(mark, 250, TARGET_CHARS) for mark in "。！？；")
        cut = sentence_end + 1 if sentence_end >= 0 else TARGET_CHARS
        pieces.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        pieces.append(rest)
    return pieces


def _chunk(section: Section, parts: list[tuple[int, str]], sequence: int) -> dict:
    """用正式行号定位片段。只看标题明示的项目，避免把正文的间歇距离当作比赛项目。"""
    first, last = parts[0][0], parts[-1][0]
    locator = f"原笔记第 {first} 行" if first == last else f"原笔记第 {first}–{last} 行"
    return {"heading": section.heading, "locator": f"{locator}（本节片段 {sequence}）",
            "content": "\n".join(text for _, text in parts).strip(),
            "applicable_events": target_events(section.heading),
            "evidence_status": "lead"}


def _section_chunks(section: Section, lines: list[str]) -> list[dict]:
    """按原文顺序拼接相邻段落，每块约 500 字以内，不把图片地址当作正文。"""
    chunks: list[dict] = []
    parts: list[tuple[int, str]] = []
    size = 0
    for number in range(section.first, section.last + 1):
        line = lines[number - 1]
        if HEADING.match(line) or IMAGE.match(line):
            continue
        if not line.strip() and parts and parts[-1][1]:
            parts.append((number, ""))
            size += 1
        for piece in _line_pieces(line):
            if parts and size + len(piece) + 1 > TARGET_CHARS:
                if not parts[-1][1]:
                    parts.pop()
                chunks.append(_chunk(section, parts, len(chunks) + 1))
                parts, size = [], 0
            parts.append((number, piece))
            size += len(piece) + 1
    if parts:
        if not parts[-1][1]:
            parts.pop()
        chunks.append(_chunk(section, parts, len(chunks) + 1))
    return chunks


def prepare_training_notes(path: Path, *, outline_path: Path | None = None,
                           sample_sections: int | None = None) -> dict:
    """读取 UTF-8 笔记，返回可导入的本地资料。试跑时可只取前若干节。"""
    if sample_sections is not None and sample_sections < 1:
        raise ValueError("试跑小节数须大于零。")
    data = path.read_bytes()
    lines = data.decode("utf-8-sig").splitlines()
    fingerprint = sha256(data).hexdigest()
    sections = (_outline_sections(outline_path.read_text(encoding="utf-8-sig"), lines, fingerprint)
                if outline_path else _original_sections(lines))
    groups = [chunks for section in sections if (chunks := _section_chunks(section, lines))]
    return {"source_key": "training-note", "title": "训练.md",
            "metadata": {"schema_version": 1, "allow_display": True, "allow_model": True,
                         "purposes": ["knowledge", "diagnosis", "plan", "review"],
                         "source_sha256": fingerprint, "source_file": str(path.resolve()),
                         "source_type": "personal_notes", "language": "zh-CN"},
            "chunks": [chunk for group in groups[:sample_sections] for chunk in group]}
