"""
Trading engine: agents propose, plain code decides.

    engine = Engine(broker, Store("trades.db"))
    engine.submit({...})   # judged by the risk gate, then ordered
    engine.tick()          # exits, expiry and loss halts
"""

from autohedge.engine.broker import Broker
from autohedge.engine.engine import Engine
from autohedge.engine.limits import RiskLimits
from autohedge.engine.models import Decision, Proposal, Quote
from autohedge.engine.sim import SimBroker
from autohedge.engine.store import Store

__all__ = [
    "Broker",
    "Decision",
    "Engine",
    "Proposal",
    "Quote",
    "RiskLimits",
    "SimBroker",
    "Store",
]
