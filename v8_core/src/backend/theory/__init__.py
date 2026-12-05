# -*- coding: utf-8 -*-
"""IRE-AGI V8.0 武光理论计算层：高级意识熵 2.0 数学框架"""
from backend.theory.consciousness import (
    CouplingConstants,
    GibbsPosterior,
    LawSpaceMeasure,
    MutualInformation,
    ComplexityFunctional,
    HyperConsciousnessEntropy,
    FieldConsciousnessEntropy,
)
from backend.theory.dynamics import (
    InformationFieldDynamics,
    LawLibraryEvolution,
    WaveFunctionCollapse,
)
from backend.theory.memory import load_memory, save_memory, get_memory_stats

__all__ = [
    "CouplingConstants", "GibbsPosterior", "LawSpaceMeasure",
    "MutualInformation", "ComplexityFunctional", "HyperConsciousnessEntropy",
    "FieldConsciousnessEntropy",
    "InformationFieldDynamics", "LawLibraryEvolution", "WaveFunctionCollapse",
    "load_memory", "save_memory", "get_memory_stats",
]
