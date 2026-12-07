"""Ядро колонки: оркестрация и машина состояний."""

__all__ = ["App", "net_up", "StatusResolver", "compute"]


def __getattr__(name: str):
    if name in ("App", "net_up"):
        from .app import App, net_up
        return {"App": App, "net_up": net_up}[name]
    if name in ("StatusResolver", "compute"):
        from .status import StatusResolver, compute
        return {"StatusResolver": StatusResolver, "compute": compute}[name]
    raise AttributeError(name)
