"""Gemensam bas för alla agenter: loggning, hjärtslag, felrapportering."""
from __future__ import annotations

import logging
import time
import traceback
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from .bus import OPS_ERROR, MessageBus
from .config import Config
from .storage import Storage


@dataclass
class Context:
    """Det som delas mellan agenterna."""
    config: Config
    store: Storage
    bus: MessageBus

    @property
    def demo(self) -> bool:
        return bool(self.config.get_path("general.demo_mode", False))

    @property
    def universe(self):
        if not hasattr(self, "_universe"):
            from data_sources.universe import Universe
            db = self.config.path("general.db_path")
            name = "universe_demo.json" if self.demo else "universe.json"
            self._universe = Universe(self.config, db.parent / name, demo=self.demo, store=self.store)
        return self._universe

    @property
    def reports_dir(self) -> Path:
        p = self.config.path("general.reports_dir")
        p.mkdir(parents=True, exist_ok=True)
        return p


@dataclass
class AgentResult:
    agent_id: str
    ok: bool
    summary: dict = field(default_factory=dict)
    error: str | None = None
    duration: float = 0.0


class BaseAgent(ABC):
    agent_id: str = "??"
    name: str = "Namnlös agent"
    role: str = ""

    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.cfg = ctx.config
        self.store = ctx.store
        self.bus = ctx.bus
        self.log = logging.getLogger(f"agent.{self.agent_id}")

    # Varje agent implementerar sitt jobb här
    @abstractmethod
    def step(self) -> dict:
        ...

    def run(self) -> AgentResult:
        t0 = time.time()
        self.log.info("Startar: %s", self.name)
        try:
            summary = self.step() or {}
            dur = time.time() - t0
            self.store.heartbeat(self.agent_id, "OK", ok=True, duration=dur)
            self.log.info("Klar på %.1fs", dur)
            return AgentResult(self.agent_id, True, summary, duration=dur)
        except Exception as e:  # noqa: BLE001 – agent 04 hanterar alla fel
            dur = time.time() - t0
            err = f"{type(e).__name__}: {e}"
            self.log.error("Fel: %s\n%s", err, traceback.format_exc())
            self.store.heartbeat(self.agent_id, "FEL", ok=False, error=err, duration=dur)
            self.bus.publish(self.agent_id, "04", OPS_ERROR,
                             {"agent": self.agent_id, "error": err,
                              "traceback": traceback.format_exc()[-2000:]}, severity="error")
            return AgentResult(self.agent_id, False, error=err, duration=dur)

    def send(self, recipient: str, topic: str, payload: dict, severity: str = "info") -> int:
        return self.bus.publish(self.agent_id, recipient, topic, payload, severity)
