"""Optional automatic model switching (off by default).

When ``[intelligence] auto_switch = true`` each new message is sorted into one of
three kinds - *simple*, *code* or *deep* - and sent to the matching tier:

=========  ==========================  ==================================
kind       tier (setting)              default
=========  ==========================  ==================================
simple     ``switch_simple_tier``      ``fast_tier``
code       ``switch_code_tier``        ``code_tier`` (else ``deep_tier``)
deep       ``switch_deep_tier``        ``deep_tier``
=========  ==========================  ==================================

The sorting is plain keyword/length rules - no model is asked - so it costs nothing
and is predictable. A tier that has no model chosen is skipped (the next best one is
used, and with none usable nothing changes).

Two safety rules keep it from being annoying:

* **Your choice wins.** If you pinned a tier in the Capability Tiers panel (or the
  request names one), nothing is switched.
* **No ping-pong.** Moving *up* to a heavier model is immediate, but moving back to
  the light one waits for ``switch_back_after`` simple messages in a row (default 3),
  because loading a big local model takes a while. Only one local model is in memory
  at a time, so each switch between two local models is a reload.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any

SIMPLE, CODE, DEEP = "simple", "code", "deep"

_CODE = re.compile(
    r"```|\b(def|class|function|import|return|const|var|struct|enum|lambda)\b|[{};]\s*$|"
    r"\b(traceback|stack ?trace|exception|compile|compiler|syntax|regex|sql|query|bug|debug|"
    r"refactor|unit test|python|javascript|typescript|rust|golang|java|c\+\+|c#|bash|powershell|"
    r"lua|html|css|script|api|json|yaml|dockerfile|git|function|algorithm|code)\b",
    re.I | re.M,
)
_DEEP = re.compile(
    r"\b(analy[sz]e|compare|contrast|evaluate|plan|strategy|design|architecture|trade-?offs?|"
    r"pros and cons|step by step|in depth|in detail|explain why|reason(?:ing)?|prove|derive|"
    r"research|investigate|essay|report|summari[sz]e|critique|review)\b",
    re.I,
)

#: Longer than this and the question is probably a heavy one.
LONG_PROMPT_CHARS = 900


def classify(prompt: str) -> str:
    """Sort a prompt into ``simple``, ``code`` or ``deep`` (cheap, deterministic)."""
    text = (prompt or "").strip()
    if not text:
        return SIMPLE
    code_hits = len(_CODE.findall(text))
    deep_hits = len(_DEEP.findall(text))
    if len(text) > LONG_PROMPT_CHARS or deep_hits >= 2:
        return CODE if code_hits >= 2 and deep_hits < 2 else DEEP
    if code_hits >= 1 and (len(text) > 80 or code_hits >= 2 or "```" in text):
        return CODE
    if deep_hits >= 1 and len(text) > 120:
        return DEEP
    return SIMPLE


@dataclass
class Decision:
    tier: str
    kind: str
    switched: bool
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"tier": self.tier, "kind": self.kind, "switched": self.switched, "reason": self.reason}


def tier_usable(tier: Any) -> bool:
    """Has this tier got a model to run? (An empty native tier would just answer from the fallback.)"""
    if tier is None:
        return False
    if getattr(tier, "model", ""):
        return True
    return bool((getattr(tier, "extra", None) or {}).get("model_path"))


class TierSwitcher:
    """Chooses a tier for each message when automatic switching is on."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self._lock = threading.Lock()
        #: session id -> {"tier": last tier used, "simple_streak": n}
        self._state: dict[str, dict[str, Any]] = {}

    # -- configuration ------------------------------------------------------ #
    @property
    def enabled(self) -> bool:
        return bool(getattr(self.config.intelligence, "auto_switch", False))

    def target(self, kind: str) -> str:
        """The first usable tier for a kind of message, or ``""`` when none is."""
        ic = self.config.intelligence
        tiers = ic.tiers
        if kind == DEEP:
            chain = [ic.switch_deep_tier, ic.default_tier]
        elif kind == CODE:
            chain = [ic.switch_code_tier, ic.switch_deep_tier, ic.default_tier]
        else:
            chain = [ic.switch_simple_tier, ic.default_tier]
        for alias in chain:
            if alias and tier_usable(tiers.get(alias)):
                return alias
        return ""

    # -- decision ----------------------------------------------------------- #
    def decide(self, prompt: str, session_id: str = "default") -> Decision | None:
        """Pick a tier for ``prompt``; ``None`` means "leave it as it is"."""
        if not self.enabled:
            return None
        ic = self.config.intelligence
        kind = classify(prompt)
        want = self.target(kind)
        if not want:
            return None
        with self._lock:
            state = self._state.setdefault(session_id, {"tier": ic.default_tier, "simple_streak": 0})
            current = state["tier"]
            reason = f"{kind} message"
            if kind == SIMPLE:
                state["simple_streak"] += 1
                heavier = current != want
                if heavier and state["simple_streak"] < max(1, int(ic.switch_back_after)):
                    # Stay on the heavier model for a few easy messages rather than reloading.
                    want = current
                    reason = f"simple message, staying on {current} (back after {ic.switch_back_after})"
            else:
                state["simple_streak"] = 0
            switched = want != current
            state["tier"] = want
        return Decision(tier=want, kind=kind, switched=switched, reason=reason)

    def reset(self, session_id: str | None = None) -> None:
        with self._lock:
            if session_id is None:
                self._state.clear()
            else:
                self._state.pop(session_id, None)

    def status(self) -> dict[str, Any]:
        ic = self.config.intelligence
        return {
            "enabled": self.enabled,
            "simple_tier": ic.switch_simple_tier,
            "code_tier": ic.switch_code_tier,
            "deep_tier": ic.switch_deep_tier,
            "back_after": ic.switch_back_after,
            "usable": {k: self.target(k) for k in (SIMPLE, CODE, DEEP)},
        }


def update_settings(config: Any, *, enabled: bool | None = None, simple_tier: str | None = None,
                    code_tier: str | None = None, deep_tier: str | None = None,
                    back_after: int | None = None, save: bool = True) -> dict[str, Any]:
    """Change the switching settings on a live config and (by default) write them to the TOML file."""
    ic = config.intelligence
    for name, value in (("switch_simple_tier", simple_tier), ("switch_code_tier", code_tier),
                        ("switch_deep_tier", deep_tier)):
        if value is None:
            continue
        value = str(value).strip()
        if value and value not in ic.tiers:
            return {"ok": False, "error": f"there is no tier called '{value}'"}
        setattr(ic, name, value)
    if back_after is not None:
        ic.switch_back_after = max(1, min(20, int(back_after)))
    if enabled is not None:
        ic.auto_switch = bool(enabled)
    if save:
        from ..core.config import save_config

        save_config(config)
    state = "on" if ic.auto_switch else "off"
    return {"ok": True, "enabled": ic.auto_switch,
            "message": f"automatic model switching is {state}"}
