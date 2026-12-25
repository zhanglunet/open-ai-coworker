# 脱敏、知识库与开发日志

- 需求 ID：`public-safe-kb`
- 当前状态：已实现

<!-- kb:manual:start -->
开源仓脱敏：无公司名/真实人名/私有仓链接，示例虚构；check_public_safe.py 通用模式拦截，CI 把关。本知识库由 build_kb.py 生成、CI --check 防过期；开发日志 docs/devlog/ 是时间线，不进 context.jsonl 需求清单。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `scripts/check_public_safe.py` — 公开仓库脱敏检查：拦截不该进开源仓的内容。
  - 函数 `scan_text(text)`
  - 函数 `iter_text_files(root)`
  - 函数 `scan_staged(root)`
  - 函数 `scan(root)`
  - 函数 `main(argv)`
- `scripts/build_kb.py` — 代码+需求知识库生成器（docs/kb/），纯标准库。
  - 函数 `scan_python(path)`
  - 函数 `scan_test_classes(path)`
  - 函数 `doc_title(path)`
  - 函数 `requirement_page(root, req, existing)`
  - 函数 `code_index_page(root)`
  - 函数 `index_page()`
  - 函数 `context_jsonl()`
  - 函数 `generate(root)`
  - 函数 `main(argv)`

### 需求文档（生成）

- [`docs/devlog/README.md`](../../docs/devlog/README.md) — 开发日志规范

### 对应测试（生成）

- `tests/test_public_safe.py`：`ScanTextTest`, `ScanDirTest`
- `tests/test_hardening.py`：`PermissionTest`, `MalformedTest`, `WebhookTest`, `LeakGuardTest`
- `tests/test_build_kb.py`：`BuildKbTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/devlog/README.md`
- `scripts/check_public_safe.py`
- `scripts/build_kb.py`
- `tests/test_public_safe.py`
- `tests/test_hardening.py`
- `tests/test_build_kb.py`
<!-- kb:generated:end -->
