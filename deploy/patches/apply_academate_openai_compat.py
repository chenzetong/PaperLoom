"""Layer a checked, idempotent compatibility patch over the pinned AcadeMate image.

All anchors and Python syntax are validated before any file is written. Unexpected
upstream changes fail the image build instead of silently shipping a partial adapter.
"""
from __future__ import annotations

import argparse
from pathlib import Path

PROVIDERS = '{"glm", "deepseek", "openai", "openai_compatible"}'
FENCE_HELPER = '''def _unwrap_json_fence(value: str) -> str:
    content = value.strip()
    lines = content.splitlines()
    if len(lines) >= 3 and lines[0].strip().lower() in {"```", "```json"} and lines[-1].strip() == "```":
        return "\\n".join(lines[1:-1]).strip()
    return content


'''


def edits() -> dict[str, list[tuple[str, str]]]:
    rules = {
        "application/credentials.py": [
            ('metadata.provider.strip().lower() not in {"glm", "deepseek"}',
             f'metadata.provider.strip().lower() not in {PROVIDERS}'),
            ('or not (metadata.api_base or "").strip()',
             'or (metadata.provider.strip().lower() != "openai" and not (metadata.api_base or "").strip())'),
            ('api_base=(metadata.api_base or "").strip(),',
             'api_base=(metadata.api_base or "").strip() or "https://api.openai.com/v1",'),
            ('if not environment_configured:\n        return None',
             f'if (not environment_configured or environment_provider.strip().lower() not in {PROVIDERS}\n'
             '        or (environment_provider.strip().lower() != "openai" and not environment_api_base.strip())):\n'
             '        return None'),
            ('api_base=environment_api_base.strip(),',
             'api_base=environment_api_base.strip() or "https://api.openai.com/v1",'),
            ('GLM/DeepSeek Chat runtimes are selectable;', 'GLM/DeepSeek/OpenAI-compatible Chat runtimes are selectable;'),
        ],
        "infrastructure/llm/render_repair.py": [
            ('import urllib.request\n', 'import urllib.request\nfrom urllib.parse import urlsplit\n'),
            ('if normalized_provider == "openai":',
             'if normalized_provider == "openai" and (\n'
             '        not api_base.strip() or urlsplit(api_base.strip()).hostname == "api.openai.com"\n'
             '    ):'),
        ],
        "config.py": [
            ('    zhipuai_api_key: str = Field(default="", repr=False, exclude=True)\n',
             '    zhipuai_api_key: str = Field(default="", repr=False, exclude=True)\n'
             '    llm_api_key: str = Field(default="", repr=False, exclude=True)\n'
             '    openai_api_key: str = Field(default="", repr=False, exclude=True)\n'),
            ('return self.zhipuai_api_key if self.llm_provider.lower() == "glm" else ""',
             'return (self.zhipuai_api_key if self.llm_provider.strip().lower() == "glm"\n'
             '                else self.llm_api_key or self.openai_api_key)'),
            ('self.llm_provider.lower() == "glm"\n            and self.llm_api_base',
             f'self.llm_provider.strip().lower() in {PROVIDERS}\n'
             '            and (self.llm_api_base.strip() or self.llm_provider.strip().lower() == "openai")'),
        ],
    }
    for name in ("translation", "qa", "paper_map"):
        changes = [
            ('normalized in {"glm", "deepseek"}', f'normalized in {PROVIDERS}')
            if name == "translation" else
            ('normalized not in {"glm", "deepseek"}', f'normalized not in {PROVIDERS}'),
            ('normalized == "deepseek" and not api_base.strip()',
             'normalized in {"deepseek", "openai_compatible"} and not api_base.strip()'),
            ('base = self.api_base.strip().rstrip("/") or "https://open.bigmodel.cn/api/paas/v4"',
             'base = self.api_base.strip().rstrip("/") or (\n'
             '            "https://api.openai.com/v1" if self.provider == "openai"\n'
             '            else "https://open.bigmodel.cn/api/paas/v4"\n'
             '        )'),
        ]
        if name in {"translation", "qa"}:
            # Replace the payload entry in place; never transmit vendor extensions to a gateway.
            changes.append(('            "thinking": {"type": "disabled"},',
                            '            **({"thinking": {"type": "disabled"}}\n'
                            '               if self.provider in {"glm", "deepseek"} else {}),'))
            cls = "TranslationProviderError" if name == "translation" else "QAProviderError"
            anchor = f'class {cls}'
            changes.append((anchor, FENCE_HELPER + anchor))
            output = "output_text" if name == "translation" else "output"
            changes.append((f'json.loads({output})', f'json.loads(_unwrap_json_fence({output}))'))
        else:
            changes += [
                ('thinking_modes = (False,) if self.provider == "deepseek" else (True, False)',
                 'thinking_modes = (True, False) if self.provider == "glm" else (False,)'),
                ('                "thinking": {"type": "enabled" if thinking_enabled else "disabled"},',
                 '                **({"thinking": {"type": "enabled" if thinking_enabled else "disabled"}}\n'
                 '                   if self.provider in {"glm", "deepseek"} else {}),'),
            ]
        rules[f"infrastructure/llm/{name}.py"] = changes
    return rules


def apply(root: Path) -> int:
    pending = {}
    for relative, changes in edits().items():
        path = root / relative
        original = path.read_text(encoding="utf-8")
        content = original
        for before, after in changes:
            if content.count(after) == 1:
                continue
            if content.count(before) != 1:
                raise RuntimeError(f"Unsupported AcadeMate source: {relative}: expected one anchor {before!r}")
            content = content.replace(before, after, 1)
        compile(content, str(path), "exec")
        if content != original:
            pending[path] = content
    for path, content in pending.items():
        path.write_text(content, encoding="utf-8")
    return len(pending)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app_root", type=Path)
    args = parser.parse_args()
    print(f"AcadeMate compatibility patch: {apply(args.app_root)} files updated")
