from enum import Enum, auto


class Phase(Enum):
    READY = auto()
    CHOOSING = auto()
    CONFIRMING = auto()
