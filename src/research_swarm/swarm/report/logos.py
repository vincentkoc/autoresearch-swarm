"""Compact monochrome inline SVG LLM provider marks for Overprint views."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from html import escape

BRAND_LABELS: dict[str, str] = {
    "openai": "OpenAI",
    "mistral": "Mistral",
    "deepseek": "DeepSeek",
    "anthropic": "Anthropic",
    "gemini": "Gemini",
    "xai": "xAI",
    "ollama": "Ollama",
    "openrouter": "OpenRouter",
}

# Pure geometric 16x16 paths (zero <text>, zero external URLs, monochrome currentColor).
BRAND_SHAPES: dict[str, tuple[dict[str, str], ...]] = {
    "openai": (
        {
            "d": (
                "M8.0 5.6L12.8 8.4M10.1 6.8L10.1 12.3M10.1 9.2L5.3 12.0"
                "M8.0 10.4L3.2 7.6M5.9 9.2L5.9 3.7M5.9 6.8L10.7 4.0"
                "M12.8 8.4A2.85 2.85 0 0 1 10.1 12.3"
                "M10.1 12.3A2.85 2.85 0 0 1 5.3 12.0"
                "M5.3 12.0A2.85 2.85 0 0 1 3.2 7.6"
                "M3.2 7.6A2.85 2.85 0 0 1 5.9 3.7"
                "M5.9 3.7A2.85 2.85 0 0 1 10.7 4.0"
                "M10.7 4.0A2.85 2.85 0 0 1 12.8 8.4"
            ),
            "fill": "none",
            "stroke": "currentColor",
            "stroke-width": "1.35",
            "stroke-linecap": "round",
            "stroke-linejoin": "round",
        },
    ),
    "mistral": (
        {
            "d": (
                "M1.5 2H4.1V4.4H1.5ZM11.9 2H14.5V4.4H11.9Z"
                "M1.5 4.4H6.7V6.8H1.5ZM9.3 4.4H14.5V6.8H9.3Z"
                "M1.5 6.8H14.5V9.2H1.5Z"
                "M1.5 9.2H4.1V11.6H1.5ZM6.7 9.2H9.3V11.6H6.7ZM11.9 9.2H14.5V11.6H11.9Z"
                "M1.5 11.6H5.4V14H1.5ZM10.6 11.6H14.5V14H10.6Z"
            ),
            "fill": "currentColor",
        },
    ),
    "deepseek": (
        {
            "d": (
                "M1.2 4.6C2.6 4.4 3.7 5.3 4.1 6.6C4.7 4.7 6.8 3.6 9.3 3.7"
                "C12.4 3.8 14.8 6.1 14.8 9.0C14.8 11.6 12.6 13.1 9.6 13.1"
                "C6.7 13.1 4.5 11.9 3.6 9.6C2.7 10.2 1.8 10.3 1.0 9.8"
                "C1.9 9.1 2.4 8.3 2.6 7.5C2.2 6.5 1.7 5.5 1.2 4.6Z"
                "M10.4 7.7A0.95 0.95 0 1 0 12.3 7.7A0.95 0.95 0 1 0 10.4 7.7Z"
            ),
            "fill": "currentColor",
            "fill-rule": "evenodd",
        },
    ),
    "anthropic": (
        {
            "d": (
                "M5.4 2.4H7.5L10.8 13.6H8.7L8.0 11.1H4.7L4.0 13.6H1.9L5.4 2.4Z"
                "M5.2 9.4H7.5L6.4 5.4L5.2 9.4Z"
                "M9.4 2.4H11.5L14.4 13.6H12.3L9.4 2.4Z"
            ),
            "fill": "currentColor",
            "fill-rule": "evenodd",
        },
    ),
    "gemini": (
        {
            "d": (
                "M8 1.2C8.5 5.3 10.7 7.5 14.8 8C10.7 8.5 8.5 10.7 8 14.8"
                "C7.5 10.7 5.3 8.5 1.2 8C5.3 7.5 7.5 5.3 8 1.2Z"
            ),
            "fill": "currentColor",
        },
    ),
    "xai": (
        {
            "d": (
                "M2.3 5.2H4.7L8.0 9.6L6.8 11.2L2.3 5.2Z"
                "M11.4 2.0H13.8L5.0 14.0H2.6L11.4 2.0Z"
                "M11.6 6.8L13.8 3.9V14.0H11.6V6.8Z"
            ),
            "fill": "currentColor",
        },
    ),
    "ollama": (
        {
            "d": (
                "M4.7 1.8C5.6 1.8 6.2 2.7 6.3 4.5C6.8 4.3 7.4 4.2 8.0 4.2"
                "C8.6 4.2 9.2 4.3 9.7 4.5C9.8 2.7 10.4 1.8 11.3 1.8"
                "C12.2 1.8 12.7 2.9 12.6 5.1C13.2 6.0 13.6 7.3 13.6 8.8"
                "C13.6 11.8 11.2 14.2 8.0 14.2C4.8 14.2 2.4 11.8 2.4 8.8"
                "C2.4 7.3 2.8 6.0 3.4 5.1C3.3 2.9 3.8 1.8 4.7 1.8Z"
                "M4.9 8.2A0.85 0.85 0 1 0 6.6 8.2A0.85 0.85 0 1 0 4.9 8.2Z"
                "M9.4 8.2A0.85 0.85 0 1 0 11.1 8.2A0.85 0.85 0 1 0 9.4 8.2Z"
                "M6.8 10.6C7.3 11.3 8.7 11.3 9.2 10.6C8.7 11.8 7.3 11.8 6.8 10.6Z"
            ),
            "fill": "currentColor",
            "fill-rule": "evenodd",
        },
    ),
    "openrouter": (
        {
            "d": (
                "M1.8 8H5.2C6.8 8 7.6 4.2 10.2 4.2H13.6"
                "M5.2 8C6.8 8 7.6 11.8 10.2 11.8H13.6"
                "M11.4 2.1L13.8 4.2L11.4 6.3"
                "M11.4 9.7L13.8 11.8L11.4 13.9"
            ),
            "fill": "none",
            "stroke": "currentColor",
            "stroke-width": "1.6",
            "stroke-linecap": "round",
            "stroke-linejoin": "round",
        },
    ),
}

NON_LLM_OPERATORS: frozenset[str] = frozenset(
    {
        "seed",
        "params",
        "param-mutate",
        "param-random-mutate",
        "crossover",
        "optuna",
        "finite-factorial",
        "new-seed",
        "ensemble-add",
        "asha",
        "replicate",
    }
)

_HOST_ALIASES: dict[str, str] = {
    "openai": "openai",
    "codex-cli": "openai",
    "codex": "openai",
    "mistral": "mistral",
    "mistralai": "mistral",
    "deepseek": "deepseek",
    "anthropic": "anthropic",
    "claude-cli": "anthropic",
    "claude": "anthropic",
    "gemini": "gemini",
    "google": "gemini",
    "xai": "xai",
    "x-ai": "xai",
    "ollama": "ollama",
    "openrouter": "openrouter",
}

_DUP_SUFFIX = re.compile(r"#\d+$")
_TOKEN_SPLIT = re.compile(r"[/\:\s._-]+")
_XAI_HYPHEN = re.compile(r"(?:^|[/:\s._-])x-ai(?:$|[/:\s._-])")


def _match_host(raw: str) -> str | None:
    return _HOST_ALIASES.get(raw.strip().lower())


def _match_brand(raw: str) -> str | None:
    lower = raw.strip().lower()
    if not lower:
        return None
    if _XAI_HYPHEN.search(lower):
        return "xai"
    tokens = [tok for tok in _TOKEN_SPLIT.split(lower) if tok]
    for tok in tokens:
        if tok.startswith("deepseek"):
            return "deepseek"
        if tok == "anthropic" or tok.startswith("claude"):
            return "anthropic"
        if tok in {"mistral", "mistralai"} or tok.startswith(
            ("codestral", "devstral", "ministral", "mixtral", "pixtral", "magistral")
        ):
            return "mistral"
        if tok in {"openai", "chatgpt", "codex", "o1", "o3", "o4"} or tok.startswith("gpt"):
            return "openai"
        if tok == "google" or tok.startswith(("gemini", "gemma")):
            return "gemini"
        if tok == "xai" or tok.startswith("grok"):
            return "xai"
        if tok == "ollama":
            return "ollama"
        if tok == "openrouter":
            return "openrouter"
    return None


def resolve_llm_brands(operator: str) -> tuple[tuple[str, ...], str]:
    """Return (brand_keys, accessible_label) for an operator name, or ((), '')."""
    raw = operator.strip()
    if not raw:
        return (), ""
    base, has_at, spec = raw.partition("@")
    if base.strip().lower() in NON_LLM_OPERATORS:
        return (), ""
    target = spec.strip() if has_at else base.strip()
    target = _DUP_SUFFIX.sub("", target).strip()
    if not target:
        return (), ""

    host_part, has_colon, model_part = target.partition(":")
    if has_colon:
        host = _match_host(host_part)
        family = _match_brand(model_part)
        if family and host and family != host:
            return (family, host), f"{BRAND_LABELS[family]} via {BRAND_LABELS[host]}"
        chosen = family or host or _match_brand(target)
        return ((chosen,), BRAND_LABELS[chosen]) if chosen else ((), "")

    single = _match_host(target) or _match_brand(target)
    return ((single,), BRAND_LABELS[single]) if single else ((), "")


def _render_svg(brand: str, *, role: str | None = None) -> str:
    shapes = BRAND_SHAPES[brand]
    inner = "".join(
        "<path " + " ".join(f"{k}='{v}'" for k, v in attrs.items()) + "/>" for attrs in shapes
    )
    role_attr = f" data-role={role}" if role else ""
    return (
        f"<svg class=wb-llm-mark data-brand={brand}{role_attr} "
        "viewBox='0 0 16 16' width='13' height='13' aria-hidden='true' focusable='false'>"
        f"{inner}</svg>"
    )


def render_llm_marks_html(operator: str) -> str:
    """Render crisp inline SVG mark(s) for an LLM operator, or empty string for non-LLM."""
    brands, label = resolve_llm_brands(operator)
    if not brands:
        return ""
    return render_resolved_marks_html(brands, label)


def render_resolved_marks_html(brands: tuple[str, ...], label: str) -> str:
    """Render crisp inline SVG mark(s) for an already-resolved (brands, label) pair."""
    if not brands:
        return ""
    escaped = escape(label, quote=True)
    if len(brands) == 2:
        inner = (
            _render_svg(brands[0], role="family")
            + "<span class=wb-llm-via aria-hidden=true>/</span>"
            + _render_svg(brands[1], role="host")
        )
    else:
        inner = _render_svg(brands[0])
    brands_attr = ",".join(brands)
    return (
        f"<span class=wb-llm-marks data-llm='{brands_attr}' "
        f"role=img aria-label='{escaped}' title='{escaped}'>{inner}</span>"
    )


def render_llm_mark_slot_html(operator: str, *, reserve: bool = True) -> str:
    """Marks in one fixed-width slot, so text after one or two marks starts at the same x.

    A column of rows reserves the empty slot for a non-LLM operator too; a flowing legend
    passes ``reserve=False`` and prints nothing for one.
    """
    marks = render_llm_marks_html(operator)
    if not marks and not reserve:
        return ""
    return f"<span class=wb-mark-slot>{marks}</span>"


def collect_llm_summary(operators: Iterable[str]) -> list[tuple[tuple[str, ...], str]]:
    """Deduplicate resolved (brands, label) pairs across operators in stable order."""
    seen: set[tuple[str, ...]] = set()
    summary: list[tuple[tuple[str, ...], str]] = []
    for name in operators:
        brands, label = resolve_llm_brands(name)
        if brands and brands not in seen:
            seen.add(brands)
            summary.append((brands, label))
    return summary


def js_logo_helpers() -> str:
    """Return CSP-safe JS helpers that build the same inline SVG marks via createElementNS."""
    labels_json = json.dumps(BRAND_LABELS, separators=(",", ":"))
    shapes_json = json.dumps(BRAND_SHAPES, separators=(",", ":"))
    non_llm_json = json.dumps(sorted(NON_LLM_OPERATORS), separators=(",", ":"))
    hosts_json = json.dumps(_HOST_ALIASES, separators=(",", ":"))
    return (
        f"  const LLM_LABELS = {labels_json};\n"
        f"  const LLM_SHAPES = {shapes_json};\n"
        f"  const NON_LLM_OPS = new Set({non_llm_json});\n"
        f"  const LLM_HOSTS = {hosts_json};\n"
        "  const SVG_NS = 'http://www.w3.org/2000/svg';\n"
        "  function matchLlmBrand(raw) {\n"
        "    const lower = String(raw || '').trim().toLowerCase();\n"
        "    if (!lower) return null;\n"
        "    if (/(?:^|[/:\\s._-])x-ai(?:$|[/:\\s._-])/.test(lower)) return 'xai';\n"
        "    const tokens = lower.split(/[/:\\s._-]+/).filter(Boolean);\n"
        "    for (const tok of tokens) {\n"
        "      if (tok.startsWith('deepseek')) return 'deepseek';\n"
        "      if (tok === 'anthropic' || tok.startsWith('claude')) return 'anthropic';\n"
        "      if (tok === 'mistral' || tok === 'mistralai' || tok.startsWith('codestral') ||\n"
        "          tok.startsWith('devstral') || tok.startsWith('ministral') ||\n"
        "          tok.startsWith('mixtral') || tok.startsWith('pixtral') ||\n"
        "          tok.startsWith('magistral')) return 'mistral';\n"
        "      if (tok === 'openai' || tok === 'chatgpt' || tok === 'codex' ||\n"
        "          tok === 'o1' || tok === 'o3' || tok === 'o4' || tok.startsWith('gpt')) {\n"
        "        return 'openai';\n"
        "      }\n"
        "      if (tok === 'google' || tok.startsWith('gemini') || tok.startsWith('gemma')) {\n"
        "        return 'gemini';\n"
        "      }\n"
        "      if (tok === 'xai' || tok.startsWith('grok')) return 'xai';\n"
        "      if (tok === 'ollama') return 'ollama';\n"
        "      if (tok === 'openrouter') return 'openrouter';\n"
        "    }\n"
        "    return null;\n"
        "  }\n"
        "  function resolveLlmBrands(operator) {\n"
        "    const raw = String(operator || '').trim();\n"
        "    if (!raw) return null;\n"
        "    const at = raw.indexOf('@');\n"
        "    const base = (at >= 0 ? raw.slice(0, at) : raw).trim().toLowerCase();\n"
        "    if (NON_LLM_OPS.has(base)) return null;\n"
        "    const after = (at >= 0 ? raw.slice(at + 1) : raw).trim();\n"
        "    const target = after.replace(/#\\d+$/, '').trim();\n"
        "    if (!target) return null;\n"
        "    const colon = target.indexOf(':');\n"
        "    if (colon >= 0) {\n"
        "      const host = LLM_HOSTS[target.slice(0, colon).trim().toLowerCase()] || null;\n"
        "      const family = matchLlmBrand(target.slice(colon + 1));\n"
        "      if (family && host && family !== host) {\n"
        "        const via = LLM_LABELS[family] + ' via ' + LLM_LABELS[host];\n"
        "        return {brands: [family, host], label: via};\n"
        "      }\n"
        "      const chosen = family || host || matchLlmBrand(target);\n"
        "      return chosen ? {brands: [chosen], label: LLM_LABELS[chosen]} : null;\n"
        "    }\n"
        "    const single = LLM_HOSTS[target.toLowerCase()] || matchLlmBrand(target);\n"
        "    return single ? {brands: [single], label: LLM_LABELS[single]} : null;\n"
        "  }\n"
        "  function makeLlmSvg(brand, role) {\n"
        "    const svg = document.createElementNS(SVG_NS, 'svg');\n"
        "    svg.setAttribute('class', 'wb-llm-mark');\n"
        "    svg.setAttribute('data-brand', brand);\n"
        "    if (role) svg.setAttribute('data-role', role);\n"
        "    svg.setAttribute('viewBox', '0 0 16 16');\n"
        "    svg.setAttribute('width', '13');\n"
        "    svg.setAttribute('height', '13');\n"
        "    svg.setAttribute('aria-hidden', 'true');\n"
        "    svg.setAttribute('focusable', 'false');\n"
        "    for (const spec of LLM_SHAPES[brand] || []) {\n"
        "      const path = document.createElementNS(SVG_NS, 'path');\n"
        "      for (const [key, val] of Object.entries(spec)) path.setAttribute(key, val);\n"
        "      svg.append(path);\n"
        "    }\n"
        "    return svg;\n"
        "  }\n"
        "  function llmMarks(operator) {\n"
        "    const resolved = resolveLlmBrands(operator);\n"
        "    if (!resolved) return null;\n"
        "    const wrap = make('span', 'wb-llm-marks');\n"
        "    wrap.dataset.llm = resolved.brands.join(',');\n"
        "    wrap.setAttribute('role', 'img');\n"
        "    wrap.setAttribute('aria-label', resolved.label);\n"
        "    wrap.title = resolved.label;\n"
        "    if (resolved.brands.length === 2) {\n"
        "      wrap.append(makeLlmSvg(resolved.brands[0], 'family'));\n"
        "      const sep = make('span', 'wb-llm-via', '/');\n"
        "      sep.setAttribute('aria-hidden', 'true');\n"
        "      wrap.append(sep, makeLlmSvg(resolved.brands[1], 'host'));\n"
        "    } else {\n"
        "      wrap.append(makeLlmSvg(resolved.brands[0], ''));\n"
        "    }\n"
        "    return wrap;\n"
        "  }\n"
        "  // The same fixed-width slot as render_llm_mark_slot_html.\n"
        "  function llmMarkSlot(operator, reserve) {\n"
        "    const marks = llmMarks(operator);\n"
        "    if (!marks && !reserve) return null;\n"
        "    const slot = make('span', 'wb-mark-slot');\n"
        "    if (marks) slot.append(marks);\n"
        "    return slot;\n"
        "  }\n"
    )
