from autohedge.env_loader import load_env

load_env()

__all__ = ["AutoHedge"]


def __getattr__(name: str):
    # Loaded on first use so that autohedge.engine works without the
    # agent framework (and its API keys) installed.
    if name == "AutoHedge":
        from autohedge.main import AutoHedge

        return AutoHedge
    raise AttributeError(
        f"module 'autohedge' has no attribute {name!r}"
    )
