#!/usr/bin/env python3
"""
Zword GUI 抗更新中文汉化工具 (词典驱动 + 系统 CJK 字体自动回退)

用法:
  python tools/l10n_patch.py extract --gui-dir upstream/gui --out l10n/extracted.json
  python tools/l10n_patch.py apply   --gui-dir upstream/gui --dict l10n/zh_cn.json
  python tools/l10n_patch.py diff    --gui-dir upstream/gui --dict l10n/zh_cn.json --out l10n/untranslated.json
  python tools/l10n_patch.py verify  --dict l10n/zh_cn.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# 绝对不参与字符串替换的目录/文件（底层协议、路径、字体、QA 脚本等）
SKIP_PREFIXES = (
    "mcp/",
    "qa_script.rs",
    "crash.rs",
    "paths.rs",
    "theme/fonts.rs",
    "theme/lint.rs",
    "theme/text.rs",
)

# 禁止替换的调用/属性上下文（避免改坏 egui Id、serde 属性、文件引入等）
FORBIDDEN_CONTEXT_RE = re.compile(
    r"(?:"
    r"Id::(?:unique|new)\s*\(\s*$"
    r"|include_(?:bytes|str)!\s*\(\s*$"
    r"|env!\s*\(\s*$"
    r"|option_env!\s*\(\s*$"
    r"|cfg(?:_attr)?\s*\([^)]*$"
    r"|#\[\s*(?:serde|allow|deny|warn|doc|cfg|deprecated|must_use|derive)\b[^\]]*$"
    r"|extern\s+$"
    r"|Command::from_id"
    r"|\bmatch\s+\w+\s*\{[^}]*$"
    r")"
)

# 字体补丁标记（保证幂等）
CJK_FONT_MARKER = "// [ZWORD-ZH-CJK-FONTS]"

CJK_HELPER_FN = f"""{CJK_FONT_MARKER}
fn load_system_cjk_font() -> Option<Vec<u8>> {{
    #[cfg(target_os = "windows")]
    let candidates: &[&str] = &[
        r"C:\\Windows\\Fonts\\msyh.ttc",
        r"C:\\Windows\\Fonts\\msyh.ttf",
        r"C:\\Windows\\Fonts\\msyhl.ttc",
        r"C:\\Windows\\Fonts\\simhei.ttf",
        r"C:\\Windows\\Fonts\\simsun.ttc",
    ];
    #[cfg(target_os = "macos")]
    let candidates: &[&str] = &[
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
    ];
    #[cfg(all(unix, not(target_os = "macos")))]
    let candidates: &[&str] = &[
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansSC-Regular.otf",
    ];
    for path in candidates {{
        if let Ok(bytes) = std::fs::read(path) {{
            return Some(bytes);
        }}
    }}
    None
}}
"""

CJK_INJECT_BLOCK = """    let cjk_face = load_system_cjk_font().map(|bytes| {
        defs.font_data
            .insert("System-CJK".to_owned(), Arc::new(FontData::from_owned(bytes)));
        "System-CJK".to_owned()
    });
    let mut fallback_sans = defs
        .families
        .get(&FontFamily::Proportional)
        .cloned()
        .unwrap_or_default();
    let mut fallback_mono = defs
        .families
        .get(&FontFamily::Monospace)
        .cloned()
        .unwrap_or_default();
    if let Some(cjk) = cjk_face {
        fallback_sans.insert(0, cjk.clone());
        fallback_mono.insert(0, cjk);
    }"""

ORIG_FALLBACK_BLOCK = """    let fallback_sans = defs
        .families
        .get(&FontFamily::Proportional)
        .cloned()
        .unwrap_or_default();
    let fallback_mono = defs
        .families
        .get(&FontFamily::Monospace)
        .cloned()
        .unwrap_or_default();"""


@dataclass
class StringToken:
    start: int  # 引号 " 的起始偏移
    end: int    # 结束引号 " 后的偏移
    raw: str    # 原始源码片段（含引号）
    value: str  # 解码后的逻辑字符串内容


def find_cfg_test_offset(src: str) -> int:
    """返回文件末尾 #[cfg(test)] 模块的起始偏移，未找到则返回 len(src)。"""
    m = re.search(r"(?m)^#\[cfg\(test\)\]", src)
    return m.start() if m else len(src)


def decode_rust_string_body(body: str) -> Optional[str]:
    """将 Rust 普通字符串字面量主体解码为逻辑字符串（展开行尾续行）。"""
    out: List[str] = []
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            return None
        nxt = body[i + 1]
        if nxt == "\n" or (nxt == "\r" and i + 2 < n and body[i + 2] == "\n"):
            # Rust 字符串续行符：跳过反斜杠、换行和后续空白
            i += 3 if nxt == "\r" else 2
            while i < n and body[i] in " \t\r\n":
                i += 1
            continue
        if nxt == "n":
            out.append("\n")
            i += 2
        elif nxt == "r":
            out.append("\r")
            i += 2
        elif nxt == "t":
            out.append("\t")
            i += 2
        elif nxt == "\\":
            out.append("\\")
            i += 2
        elif nxt == '"':
            out.append('"')
            i += 2
        elif nxt == "'":
            out.append("'")
            i += 2
        elif nxt == "0":
            out.append("\0")
            i += 2
        elif nxt == "x" and i + 3 < n:
            try:
                out.append(chr(int(body[i + 2 : i + 4], 16)))
                i += 4
            except ValueError:
                return None
        elif nxt == "u" and i + 2 < n and body[i + 2] == "{":
            end_brace = body.find("}", i + 3)
            if end_brace == -1:
                return None
            try:
                out.append(chr(int(body[i + 3 : end_brace].replace("_", ""), 16)))
                i = end_brace + 1
            except ValueError:
                return None
        else:
            return None
    return "".join(out)


def encode_rust_string(value: str) -> str:
    """将逻辑字符串编码为合法的单行 Rust 字符串字面量（含两侧双引号）。"""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def scan_rust_strings(src: str, limit: int) -> List[StringToken]:
    """词法扫描 Rust 源码中的普通双引号字符串，自动跳过注释、原始字符串和字符字面量。"""
    tokens: List[StringToken] = []
    i = 0
    while i < limit:
        ch = src[i]

        # 单行注释
        if ch == "/" and i + 1 < limit and src[i + 1] == "/":
            nl = src.find("\n", i + 2, limit)
            i = limit if nl == -1 else nl + 1
            continue

        # 嵌套块注释 /* ... */
        if ch == "/" and i + 1 < limit and src[i + 1] == "*":
            depth = 1
            i += 2
            while i < limit and depth > 0:
                if src[i] == "/" and i + 1 < limit and src[i + 1] == "*":
                    depth += 1
                    i += 2
                elif src[i] == "*" and i + 1 < limit and src[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue

        # 字节字面量/原始字符串: b"...", br#"..."#, r#"..."#
        if ch in ("b", "r", "c"):
            prev_ok = i == 0 or not (src[i - 1].isalnum() or src[i - 1] == "_")
            if prev_ok:
                j = i
                if src[j] in ("b", "c") and j + 1 < limit and src[j + 1] == '"':
                    # b"..." or c"..." -> 跳过不替换
                    j += 2
                    while j < limit:
                        if src[j] == "\\":
                            j += 2
                        elif src[j] == '"':
                            j += 1
                            break
                        else:
                            j += 1
                    i = j
                    continue
                if src[j] in ("b", "c") and j + 1 < limit and src[j + 1] == "r":
                    j += 1
                if j < limit and src[j] == "r":
                    k = j + 1
                    hashes = 0
                    while k < limit and src[k] == "#":
                        hashes += 1
                        k += 1
                    if k < limit and src[k] == '"':
                        end_delim = '"' + ("#" * hashes)
                        end_pos = src.find(end_delim, k + 1, limit)
                        i = limit if end_pos == -1 else end_pos + len(end_delim)
                        continue

        # 字符字面量 'a' 或 '\n'（注意区分生命周期 'a）
        if ch == "'" and i + 1 < limit:
            if src[i + 1] == "\\":
                end_q = src.find("'", i + 2, min(limit, i + 12))
                if end_q != -1:
                    i = end_q + 1
                    continue
            elif i + 2 < limit and src[i + 2] == "'":
                i += 3
                continue

        # 普通字符串字面量 "..."
        if ch == '"':
            start = i
            j = i + 1
            while j < limit:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == '"':
                    j += 1
                    break
                j += 1
            raw = src[start:j]
            if len(raw) >= 2 and raw.endswith('"'):
                decoded = decode_rust_string_body(raw[1:-1])
                if decoded is not None:
                    tokens.append(StringToken(start=start, end=j, raw=raw, value=decoded))
            i = j
            continue

        i += 1
    return tokens


def extract_format_placeholders(text: str) -> List[str]:
    """提取 Rust format! 风格占位符，忽略转义的 {{ 和 }}。"""
    cleaned = text.replace("{{", "").replace("}}", "")
    return re.findall(r"\{[^{}]*\}", cleaned)


def placeholders_compatible(src: str, dst: str) -> bool:
    """校验译文中的 Rust 格式化占位符与原文完全匹配（位置参数数量一致、命名参数集合一致）。"""
    sp = extract_format_placeholders(src)
    dp = extract_format_placeholders(dst)
    if len(sp) != len(dp):
        return False
    # 命名参数可以调换顺序（适应中文语序），但集合必须一致；匿名位置参数按顺序检查
    s_named = sorted(p for p in sp if re.match(r"^\{[A-Za-z_][A-Za-z0-9_]*(?::.*)?\}$", p))
    d_named = sorted(p for p in dp if re.match(r"^\{[A-Za-z_][A-Za-z0-9_]*(?::.*)?\}$", p))
    s_pos = [p for p in sp if p not in s_named]
    d_pos = [p for p in dp if p not in d_named]
    return s_named == d_named and s_pos == d_pos


def is_candidate_ui_string(src: str, tok: StringToken) -> bool:
    """过滤明显非人类可读 UI 文案的字符串。"""
    s = tok.value
    if len(s) < 2:
        return False
    if not re.search(r"[A-Za-z]{2,}", s):
        return False
    if s.startswith(("http://", "https://", "zword://", "--", "panel:", "recent:", "attach:", "tab:", "group:", "color:", "export:")):
        return False
    # 纯 snake_case / kebab-case / 路径 / 扩展名
    if re.match(r"^[a-z0-9_./:-]+$", s):
        return False
    # 检查前文上下文（取前 120 字符）
    ctx_before = src[max(0, tok.start - 120) : tok.start]
    if FORBIDDEN_CONTEXT_RE.search(ctx_before):
        return False
    # 跳过 match 分支左值模式（如 "foo" => ...）
    after = src[tok.end : min(len(src), tok.end + 20)].lstrip()
    if after.startswith("=>") or after.startswith("| "):
        # 仅当前面不是 => 时才视为模式匹配左值
        line_start = src.rfind("\n", 0, tok.start) + 1
        prefix_in_line = src[line_start : tok.start].strip()
        if "=>" not in prefix_in_line:
            return False
    return True


def iter_ui_rs_files(gui_dir: Path) -> List[Tuple[Path, str]]:
    src_root = gui_dir / "src"
    files: List[Tuple[Path, str]] = []
    for root, _, filenames in os.walk(src_root):
        for fn in sorted(filenames):
            if not fn.endswith(".rs") or fn == "tests.rs":
                continue
            full = Path(root) / fn
            rel = full.relative_to(src_root).as_posix()
            if any(rel.startswith(p) for p in SKIP_PREFIXES):
                continue
            files.append((full, rel))
    files.sort(key=lambda x: x[1])
    return files


def patch_fonts(gui_dir: Path, dry_run: bool = False) -> str:
    fonts_rs = gui_dir / "src" / "theme" / "fonts.rs"
    if not fonts_rs.exists():
        raise FileNotFoundError(f"未找到字体文件: {fonts_rs}")
    content = fonts_rs.read_text(encoding="utf-8")
    if CJK_FONT_MARKER in content:
        return "already_patched"

    # 兼容 CRLF 和 LF
    eol = "\r\n" if "\r\n" in content else "\n"
    norm = content.replace("\r\n", "\n")

    if ORIG_FALLBACK_BLOCK not in norm:
        raise RuntimeError(
            "gui/src/theme/fonts.rs 结构已变化，未能定位 fallback_sans 锚点，请检查上游变更。"
        )
    anchor_fn = "pub fn definitions() -> FontDefinitions {"
    if anchor_fn not in norm:
        raise RuntimeError("gui/src/theme/fonts.rs 中未找到 definitions() 函数。")

    patched = norm.replace(ORIG_FALLBACK_BLOCK, CJK_INJECT_BLOCK, 1)
    # 将辅助函数追加在 #[cfg(test)] 之前（或文件末尾），不打断 definitions() 的文档注释
    test_pos = find_cfg_test_offset(patched)
    patched = patched[:test_pos] + "\n" + CJK_HELPER_FN + "\n" + patched[test_pos:]
    if eol == "\r\n":
        patched = patched.replace("\n", "\r\n")
    if not dry_run:
        fonts_rs.write_text(patched, encoding="utf-8")
    return "patched"


def cmd_extract(args: argparse.Namespace) -> int:
    gui_dir = Path(args.gui_dir)
    entries: Dict[str, List[str]] = {}
    for full, rel in iter_ui_rs_files(gui_dir):
        src = full.read_text(encoding="utf-8")
        limit = find_cfg_test_offset(src)
        for tok in scan_rust_strings(src, limit):
            if not is_candidate_ui_string(src, tok):
                continue
            entries.setdefault(tok.value, [])
            if rel not in entries[tok.value]:
                entries[tok.value].append(rel)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[extract] 扫描完成: 共提取 {len(entries)} 条唯一候选文案 -> {out_path}")
    return 0


def load_dict(path: Path) -> Dict[str, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("词典顶层必须是 JSON 对象")
    result: Dict[str, str] = {}
    for k, v in raw.items():
        if k.startswith("_"):
            continue  # 允许 _meta 注释字段
        if isinstance(v, str) and v.strip():
            result[k] = v
    return result


def cmd_verify(args: argparse.Namespace) -> int:
    d = load_dict(Path(args.dict))
    bad = []
    for k, v in d.items():
        if not placeholders_compatible(k, v):
            bad.append((k, v))
    if bad:
        print(f"[verify] 发现 {len(bad)} 条占位符不匹配的词条:", file=sys.stderr)
        for k, v in bad:
            print(f"  原文: {k!r}\n  译文: {v!r}", file=sys.stderr)
        return 1
    print(f"[verify] 校验通过: 共 {len(d)} 条有效译文，全部占位符匹配。")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    gui_dir = Path(args.gui_dir)
    trans = load_dict(Path(args.dict))

    # 先校验词典
    for k, v in trans.items():
        if not placeholders_compatible(k, v):
            print(f"[apply] 错误: 占位符不匹配:\n  原文: {k!r}\n  译文: {v!r}", file=sys.stderr)
            return 1

    font_status = patch_fonts(gui_dir, dry_run=args.dry_run)
    print(f"[apply] 字体补丁 (gui/src/theme/fonts.rs): {font_status}")

    files_modified = 0
    total_replacements = 0
    used_keys = set()

    for full, rel in iter_ui_rs_files(gui_dir):
        src = full.read_text(encoding="utf-8")
        limit = find_cfg_test_offset(src)
        tokens = scan_rust_strings(src, limit)
        edits: List[Tuple[int, int, str]] = []
        for tok in tokens:
            if not is_candidate_ui_string(src, tok):
                continue
            dst = trans.get(tok.value)
            if dst is None or dst == tok.value:
                continue
            used_keys.add(tok.value)
            edits.append((tok.start, tok.end, encode_rust_string(dst)))

        if edits:
            # 从后往前替换，避免偏移漂移
            new_src = src
            for start, end, repl in reversed(edits):
                new_src = new_src[:start] + repl + new_src[end:]
            if not args.dry_run:
                full.write_text(new_src, encoding="utf-8")
            files_modified += 1
            total_replacements += len(edits)

    unused = len(trans) - len(used_keys)
    mode = "(dry-run) " if args.dry_run else ""
    print(
        f"[apply] {mode}替换完成: 修改 {files_modified} 个文件，共替换 {total_replacements} 处，"
        f"命中词典 {len(used_keys)}/{len(trans)} 条（未命中 {unused} 条）。"
    )
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    gui_dir = Path(args.gui_dir)
    trans = load_dict(Path(args.dict))
    missing: Dict[str, List[str]] = {}
    for full, rel in iter_ui_rs_files(gui_dir):
        src = full.read_text(encoding="utf-8")
        limit = find_cfg_test_offset(src)
        for tok in scan_rust_strings(src, limit):
            if not is_candidate_ui_string(src, tok):
                continue
            if tok.value not in trans:
                missing.setdefault(tok.value, [])
                if rel not in missing[tok.value]:
                    missing[tok.value].append(rel)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(missing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"[diff] 未翻译候选词条: {len(missing)} 条 -> {out_path}")
    else:
        print(f"[diff] 未翻译候选词条: {len(missing)} 条")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Zword GUI 抗更新中文汉化工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ext = sub.add_parser("extract", help="提取上游 gui/src 中的候选 UI 文案")
    p_ext.add_argument("--gui-dir", required=True, help="upstream/gui 目录路径")
    p_ext.add_argument("--out", required=True, help="输出 JSON 路径")
    p_ext.set_defaults(func=cmd_extract)

    p_app = sub.add_parser("apply", help="应用字体补丁与中文词典替换")
    p_app.add_argument("--gui-dir", required=True, help="upstream/gui 目录路径")
    p_app.add_argument("--dict", required=True, help="中文词典 JSON 路径")
    p_app.add_argument("--dry-run", action="store_true", help="仅预演不写文件")
    p_app.set_defaults(func=cmd_apply)

    p_diff = sub.add_parser("diff", help="对比上游源码，导出新增未翻译词条")
    p_diff.add_argument("--gui-dir", required=True, help="upstream/gui 目录路径")
    p_diff.add_argument("--dict", required=True, help="中文词典 JSON 路径")
    p_diff.add_argument("--out", help="导出未翻译词条 JSON 路径")
    p_diff.set_defaults(func=cmd_diff)

    p_ver = sub.add_parser("verify", help="校验中文词典格式与格式化占位符")
    p_ver.add_argument("--dict", required=True, help="中文词典 JSON 路径")
    p_ver.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
