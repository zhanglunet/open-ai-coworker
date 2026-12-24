#!/usr/bin/env python3
"""公开仓库脱敏检查：拦截不该进开源仓的内容。

规则（只用通用模式，不含任何真实人名/公司名名单）：
- 内部文档链接：企业文档域名下的 file/docx/wiki 等路径
  （开放平台 API 域名 open.feishu.cn / open.larksuite.com 放行）；
- 内网 IP：10.* / 172.16-31.* / 192.168.*；
- 疑似密钥字面量：secret/token/password/api_key 后跟长串引号字面量
  （键名带引号的 JSON / YAML / 字典写法同样拦截），
  以及常见令牌形态（ghp_、github_pat_、xoxb-、AKIA、私钥头）；
- 指向其他仓库的 GitHub URL（本仓自身链接放行）。

用法：python3 scripts/check_public_safe.py [根目录，默认当前目录]
命中打印 文件:行号 规则名（不回显命中内容，避免二次泄漏），退出码 1。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

TEXT_SUFFIXES = {
    ".py", ".md", ".json", ".yml", ".yaml", ".toml", ".txt",
    ".sh", ".cfg", ".ini", ".html", ".css", ".js",
}
TEXT_NAMES = {"LICENSE", ".gitignore", "Dockerfile"}
SKIP_DIRS = {".git", "__pycache__", ".coworker", ".venv", "node_modules"}

# 公开仓库链接放行名单（owner/repo）：本仓 + 已确认公开、
# 明确引用的技能包仓库。其余 github.com 仓库链接一律拦截，
# 防止误贴私有仓库地址；新增引用须先确认对方为公开仓再登记。
ALLOW_GITHUB_REPOS = {
    ("zhanglunet", "open-ai-coworker"),
    ("obra", "superpowers"),
    ("zhanglunet", "livepowers"),
    ("zhanglunet", "req-code-kb"),
    ("zhanglunet", "ontology-core"),
}

RULES: list[tuple[str, re.Pattern]] = [
    (
        "internal-doc-link",
        re.compile(
            r"(?:[a-z0-9-]+\.)?(?:feishu\.cn|larkoffice\.com|dingtalk\.com)"
            r"/(?:file|docx|docs|wiki|base|sheets|drive|minutes)/",
            re.IGNORECASE,
        ),
    ),
    (
        "private-ip",
        re.compile(
            r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
            r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
            r"|192\.168\.\d{1,3}\.\d{1,3})\b"
        ),
    ),
    (
        "secret-literal",
        re.compile(
            r"(?i)(?:app_secret|secret|token|password|api[_-]?key|passwd)"
            r"[\"']?\]?\s*[:=]\s*[\"'][A-Za-z0-9_\-]{16,}[\"']"
        ),
    ),
    (
        "token-shape",
        re.compile(
            r"(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
            r"|xox[bap]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"
            r"|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
        ),
    ),
]

GITHUB_REPO_URL = re.compile(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")


def scan_text(text: str) -> list[tuple[int, str]]:
    """返回 [(行号, 规则名)]。"""
    hits: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for rule_name, pattern in RULES:
            if pattern.search(line):
                hits.append((lineno, rule_name))
        for match in GITHUB_REPO_URL.finditer(line):
            owner, repo = match.group(1), match.group(2).removesuffix(".git")
            if (owner, repo) not in ALLOW_GITHUB_REPOS:
                hits.append((lineno, "github-repo-url"))
    return hits


def iter_text_files(root: Path):
    self_path = Path(__file__).resolve()
    for path in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if not path.is_file():
            continue
        if path.resolve() == self_path:
            continue  # 脚本自身含规则模式文本，不自检
        if path.suffix in TEXT_SUFFIXES or path.name in TEXT_NAMES:
            yield path


def scan(root: Path) -> list[tuple[Path, int, str]]:
    findings: list[tuple[Path, int, str]] = []
    for path in iter_text_files(root):
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, rule_name in scan_text(text):
            findings.append((path, lineno, rule_name))
    return findings


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    root = Path(argv[0]) if argv else Path.cwd()
    findings = scan(root)
    if findings:
        print(f"脱敏检查未通过：{len(findings)} 处命中（不回显内容）")
        for path, lineno, rule_name in findings:
            try:
                shown = path.relative_to(root)
            except ValueError:
                shown = path
            print(f"  {shown}:{lineno} [{rule_name}]")
        return 1
    print("脱敏检查通过：未发现内部链接/内网 IP/疑似密钥/外部仓库链接")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
