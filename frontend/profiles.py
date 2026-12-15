"""Request options and local session namespaces, independent of server launchers."""

PROFILES = {
    "glm": dict(
        app="GLM Code",
        short="GLM",
        cmd="glm",
        env="GLM",
        home="~/.local/state/telegram-ai-frontend/glm-code",
        mem="GLM.md",
        port=8010,
        server="GLM",
        logo="GLM CODE",
        model_desc="GLM-5.3-Flash",
        # Aurora palette, shared with the terminal UI: ice cyan -> indigo -> violet -> pink.
        palette=["#67e8f9", "#818cf8", "#c084fc", "#f472b6"],
        efforts=["low", "high", "max"],
        effort_default="high",
        effort_desc={"low": "fast answers", "high": "balanced", "max": "deepest reasoning (model default)"},
        sampling={"temperature": 1.0, "top_p": 0.95},
    ),
    "deepseek": dict(
        app="DeepSeek Code",
        short="DeepSeek",
        cmd="ds",
        env="DS",
        home="~/.local/state/telegram-ai-frontend/deepseek-code",
        mem="DEEPSEEK.md",
        port=8011,
        server="DeepSeek",
        spec="DSpark",
        logo="DEEPSEEK",
        model_desc="DeepSeek V4.1",
        # deep-sea palette: aqua -> DeepSeek blue -> indigo -> violet.
        palette=["#5eead4", "#38bdf8", "#4d6bfe", "#a78bfa"],
        efforts=["off", "low", "high", "xhigh", "max"],
        effort_default="high",
        effort_desc={
            "off": "no thinking, answer directly",
            "low": "budget 50 · fast",
            "high": "budget 75 · balanced (model default)",
            "xhigh": "extra-high budget",
            "max": "budget 100 · deepest reasoning",
        },
        sampling={"temperature": 1.0, "top_p": 1.0},
    ),
    "qwen": dict(
        app="Qwen Code",
        short="Qwen",
        cmd="qwen",
        env="QWEN",
        home="~/.local/state/telegram-ai-frontend/qwen-code",
        mem="AGENTS.md",
        port=8000,
        server="Qwen",
        logo="QWEN",
        model_desc="Qwen",
        palette=["#67e8f9", "#818cf8", "#a78bfa", "#f472b6"],
        efforts=["default", "off", "low", "high", "xhigh"],
        effort_default="default",
        effort_desc={
            "default": "server default",
            "off": "direct",
            "low": "quick",
            "high": "thorough",
            "xhigh": "extended",
        },
        sampling={},
    ),
    # Any other OpenAI-compatible server: no template kwargs, server-side sampling defaults.
    "generic": dict(
        app="Local Code",
        short="Model",
        cmd="code",
        env="CODE",
        home="~/.local/state/telegram-ai-frontend/local-code",
        mem="AGENTS.md",
        port=8000,
        server="its server",
        logo="CODE",
        model_desc="local model",
        palette=["#67e8f9", "#818cf8", "#c084fc", "#f472b6"],
        efforts=["default"],
        effort_default="default",
        effort_desc={"default": "server default"},
        sampling={},
    ),
}


def profile_for(model_id: str) -> str:
    for name in ("deepseek", "glm", "qwen"):
        if name in model_id.casefold():
            return name
    return "generic"


def template_kwargs(profile: str, effort: str, clear_thinking: bool) -> dict:
    if profile == "deepseek":
        # vLLM's deepseek_v41 tokenizer: thinking on/off + reasoning_effort low/high/xhigh/max (budget 1-100).
        return {"thinking": False} if effort == "off" else {"thinking": True, "reasoning_effort": effort}
    if profile == "qwen":
        return {} if effort == "default" else {"reasoning_effort": effort}
    if profile == "generic":
        return {}
    return {"reasoning_effort": effort, "clear_thinking": clear_thinking}
